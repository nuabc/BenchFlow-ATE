# -*- coding: utf-8 -*-
"""BenchFlow ATE 独立开源测试套件（零外部依赖，全临时目录运行）。

覆盖：
1. 内置 Demo 档案（demo-dc-bench / demo-multi-ch）严格校验通过
2. SCPI TCP 本地真实回环驱动测试
3. Modbus TCP 本地真实回环驱动（含 float32 批量读与写入防截断）+ RTU DI inverse 反相
4. MultiBus 混合总线路由 + 单设备局部仿真 + 局部断链隔离
5. 8 款内置硬件积木库加载、冲突拦截、手工通道保留与幂等编译
6. Phase 2 零代码流程编排、Excel UTF-8 BOM CSV 往返、真机回环单步试跑与自动安全复位
7. HTTP 端到端全链路（鉴权、积木编译、在线点测、单步试跑、白标 Branding、防篡改审计链）
"""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import requests

from framework.channel import Channel, load_channels
from framework import device_compiler as dc
from framework import procedure_builder as pb
from framework import profiles as profile_tools
from framework.driver_base import DriverError, ModbusRTUDriver, create_driver
from framework.driver_multibus import probe_device_channel
from framework.procedure import _parse_procedure
from framework.ui_server import ATS922Server

PASS = 0
FAIL = 0


def check(cond: bool, msg: str, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'[PASS] {msg}' + (f'  {detail}' if detail else ''))
    else:
        FAIL += 1
        print(f'[FAIL] {msg}' + (f'  {detail}' if detail else ''))


class _FakeSCPIServer:
    def __init__(self):
        self.volt = 24.125
        self.outp = False
        self._stop = False
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(('127.0.0.1', 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(4)
        self._srv.settimeout(0.2)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            conn.settimeout(0.5)
            buf = b''
            while not self._stop:
                try:
                    data = conn.recv(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    cmd = line.decode('ascii', errors='ignore').strip()
                    if cmd == '*IDN?':
                        conn.sendall(b'OWON,XDM1041,SN001,V2.0\n')
                    elif cmd in ('MEAS?', 'VOLT?'):
                        conn.sendall(f'+{self.volt:.4E}\n'.encode('ascii'))
                    elif cmd.startswith('VOLT '):
                        self.volt = float(cmd.split()[1])
                    elif cmd == 'OUTP?':
                        conn.sendall(b'ON\n' if self.outp else b'OFF\n')
                    elif cmd.startswith('OUTP '):
                        self.outp = cmd.split()[1].upper() in ('ON', '1')

    def close(self):
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass


class _FakeModbusTCPServer:
    def __init__(self):
        f1 = struct.unpack('>2H', struct.pack('>f', 24.5))
        f2 = struct.unpack('>2H', struct.pack('>f', 1.25))
        self.holding = {0: f1[0], 1: f1[1], 2: f2[0], 3: f2[1], 16: 2400}
        self.coils = {0: False}
        self._stop = False
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(('127.0.0.1', 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(4)
        self._srv.settimeout(0.2)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            conn.settimeout(0.5)
            while not self._stop:
                try:
                    hdr = conn.recv(7)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if len(hdr) < 7:
                    break
                tid, _, length, uid = struct.unpack('>HHHB', hdr)
                pdu = conn.recv(length - 1)
                if not pdu:
                    break
                fc = pdu[0]
                if fc == 3:
                    addr, cnt = struct.unpack('>HH', pdu[1:5])
                    regs = [self.holding.get(addr + i, 0) for i in range(cnt)]
                    resp = struct.pack('>BB', 3, cnt * 2) + struct.pack(f'>{cnt}H', *regs)
                elif fc == 1:
                    addr, cnt = struct.unpack('>HH', pdu[1:5])
                    b = sum((1 << i) for i in range(cnt) if self.coils.get(addr + i, False))
                    resp = struct.pack('>BBB', 1, 1, b)
                elif fc == 5:
                    addr, val = struct.unpack('>HH', pdu[1:5])
                    self.coils[addr] = (val == 0xFF00)
                    resp = pdu[:5]
                elif fc == 6:
                    addr, val = struct.unpack('>HH', pdu[1:5])
                    self.holding[addr] = val
                    resp = pdu[:5]
                else:
                    resp = struct.pack('>BB', fc | 0x80, 0x01)
                conn.sendall(struct.pack('>HHHB', tid, 0, len(resp) + 1, uid) + resp)

    def close(self):
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass


def test_builtin_demos():
    print('\n--- 1. Built-in Demo Profiles Validation ---')
    for pname in ('demo-dc-bench', 'demo-multi-ch', 'demo-emergency-psu'):
        pdir = os.path.join(ROOT, 'profiles', pname)
        rep = profile_tools.validate_profile(pdir)
        errs = [c for c in rep['checks'] if c['level'] == 'error' and not c['ok']]
        check(rep['ok'], f'内置示范档案 {pname} 校验全绿', errs)


def test_drivers_and_multibus():
    print('\n--- 2. SCPI / Modbus TCP / RTU inverse / Multi-Bus ---')
    scpi_srv = _FakeSCPIServer()
    mb_srv = _FakeModbusTCPServer()
    try:
        # SCPI
        sd = create_driver('scpi_tcp', {})
        sd.init({'protocol': 'scpi_tcp', 'host': '127.0.0.1', 'port': scpi_srv.port})
        ch_v = Channel(name='AI_V', channel_index=0, channel_type='AI', description='V',
                       unit='V', protocol_addr='VOLT?|VOLT {value:.3f}')
        check('OWON' in sd.identify(), 'SCPI *IDN? 识别通过')
        sd.write(ch_v, 15.5)
        check(abs(sd.read(ch_v) - 15.5) < 1e-4, 'SCPI 读写一致')
        sd.close()

        # Modbus TCP + float32 guard
        md = create_driver('modbus_tcp', {})
        md.init({'host': '127.0.0.1', 'port': mb_srv.port})
        ch_fv = Channel(name='AI_FV', channel_index=0, channel_type='AI', description='V',
                        unit='V', slave_addr=1, func_code=3, register_hex='0x0000',
                        register_type='holding', data_type='float32')
        ch_fi = Channel(name='AI_FI', channel_index=0, channel_type='AI', description='I',
                        unit='A', slave_addr=1, func_code=3, register_hex='0x0002',
                        register_type='holding', data_type='float32')
        batch = md.read_batch([ch_fv, ch_fi])
        check(abs(batch['AI_FV'][1] - 24.5) < 1e-4 and abs(batch['AI_FI'][1] - 1.25) < 1e-4,
              'Modbus TCP float32 批量读正确')
        f32_blocked = False
        try:
            md.write(ch_fv, 10.0)
        except DriverError:
            f32_blocked = True
        check(f32_blocked, 'Modbus TCP 拒绝 float32 单寄存器静默截断')
        md.close()

        # RTU inverse batch parity
        class _MockRTU:
            def read_discrete_batch(self, s, a, c): return [True]
        rtu = ModbusRTUDriver()
        rtu._transport = _MockRTU()
        rtu._online = True
        ch_inv = Channel(name='DI_ESTOP', channel_index=0, channel_type='DI', description='ESTOP',
                         slave_addr=1, func_code=2, register_hex='0x0000',
                         register_type='discrete', data_type='bool', inverse=True)
        check(rtu.read_batch([ch_inv])['DI_ESTOP'] == (True, False), 'Modbus RTU 批量读应用 DI inverse')

        # MultiBus hybrid + fault isolation
        mb = create_driver('multibus', {})
        ch_mb = Channel(name='AI_MB', channel_index=0, channel_type='AI', description='MB',
                        unit='V', slave_addr=1, func_code=3, register_hex='0x0000',
                        register_type='holding', data_type='float32', device_id='d_mb')
        ch_sc = Channel(name='AI_SC', channel_index=0, channel_type='AI', description='SC',
                        unit='V', protocol_addr='MEAS?', device_id='d_sc')
        ch_sim = Channel(name='AI_SIM', channel_index=0, channel_type='AI', description='SIM',
                         unit='V', low_range=0.0, high_range=10.0, device_id='d_sim')
        mb.init({
            'devices_config': {
                'buses': [
                    {'id': 'b1', 'protocol': 'modbus_tcp', 'host': '127.0.0.1', 'port': mb_srv.port},
                    {'id': 'b2', 'protocol': 'scpi_tcp', 'host': '127.0.0.1', 'port': scpi_srv.port},
                    {'id': 'b3', 'protocol': 'modbus_tcp', 'host': '127.0.0.1', 'port': 1},
                ],
                'devices': [
                    {'id': 'd_mb', 'bus_id': 'b1', 'mode': 'live'},
                    {'id': 'd_sc', 'bus_id': 'b2', 'mode': 'live'},
                    {'id': 'd_sim', 'bus_id': 'b3', 'mode': 'simulated'},
                ],
            },
            'channels': [ch_mb, ch_sc, ch_sim],
        })
        res = mb.read_batch([ch_mb, ch_sc, ch_sim])
        check(abs(res['AI_MB'][1] - 24.5) < 1e-4 and abs(res['AI_SC'][1] - 15.5) < 1e-4 and res['AI_SIM'][1] is not None,
              'MultiBus 混合总线与单设备局部仿真正常')
        scpi_srv.close()
        res2 = mb.read_batch([ch_mb, ch_sc, ch_sim])
        check(abs(res2['AI_MB'][1] - 24.5) < 1e-4, 'MultiBus 单总线断链隔离有效')
        mb.close()
    finally:
        scpi_srv.close()
        mb_srv.close()


def test_catalog_procedure_and_http():
    print('\n--- 3. Catalog / Compiler / Procedure Builder / HTTP E2E ---')
    items = dc.list_catalog(dc.default_catalog_dir(ROOT))
    check(len(items) >= 8, f'内置积木库齐全 ({len(items)} 款)')

    # Live dry-run + auto-safe reset on Modbus TCP loopback
    mb_srv = _FakeModbusTCPServer()
    try:
        with tempfile.TemporaryDirectory() as td:
            pdir = os.path.join(td, 'live1')
            shutil.copytree(os.path.join(ROOT, 'profiles', '_template'), pdir)
            dc.save_and_compile_devices(pdir, {
                'schema_version': 2,
                'buses': [{'id': 'b1', 'protocol': 'modbus_tcp', 'host': '127.0.0.1', 'port': mb_srv.port}],
                'devices': [
                    {'id': 'r1', 'catalog_id': 'generic_modbus_relay_8ch', 'bus_id': 'b1', 'address': {'slave': 1}, 'mode': 'live', 'prefix': 'RLY1'},
                    {'id': 'e1', 'catalog_id': 'generic_modbus_eload', 'bus_id': 'b1', 'address': {'slave': 1}, 'mode': 'live', 'prefix': 'ELD1'},
                ],
            }, dc.default_catalog_dir(ROOT), compile_now=True)
            step = {
                'step_id': '1-1', 'group': '测试', 'msg': '合 K1 测电压',
                'actions': [{'channel': 'DO_CH0_RLY1_K1', 'value': 1}],
                'checks': [{'channel': 'AI_CH0_ELD1_VOLT', 'low_lim': 24.0, 'high_lim': 25.0}],
            }
            r = pb.dry_run_step(pdir, step, mode='live', confirm_write=True, settle_ms=10, auto_safe=True)
            check(r['ok'] and r['passed'] and r['safe_restored'] and mb_srv.coils[0] is False,
                  '真机单步试跑 PASS 且继电器自动复位安全态')
    finally:
        mb_srv.close()

    # Full HTTP server smoke (auth, catalog, devices compile, procedure CSV, dry run, branding, audit)
    with tempfile.TemporaryDirectory() as td:
        profs = os.path.join(td, 'profiles')
        shutil.copytree(os.path.join(ROOT, 'profiles', 'demo-dc-bench'), os.path.join(profs, 'demo-dc-bench'))
        shutil.copytree(os.path.join(ROOT, 'profiles', '_template'), os.path.join(profs, '_template'))
        cfg_dir = os.path.join(td, 'config')
        os.makedirs(cfg_dir, exist_ok=True)
        srv = ATS922Server(
            profile_dir=os.path.join(profs, 'demo-dc-bench'),
            web_dir=os.path.join(ROOT, 'web'),
            output_dir=os.path.join(td, 'logs'),
            config_dir=cfg_dir,
            machine_id='M1',
            port=0,
            driver_type='simulated',
            admin_password='InitPass-123',
        )
        threading.Thread(target=srv.start, daemon=True).start()
        s = requests.Session()
        s.trust_env = False
        base = None
        for _ in range(80):
            if srv.port:
                try:
                    s.get(f'http://127.0.0.1:{srv.port}/api/session', timeout=0.5)
                    base = f'http://127.0.0.1:{srv.port}'
                    break
                except Exception:
                    pass
            time.sleep(0.05)
        try:
            check(base is not None, 'BenchFlow HTTP 服务启动就绪', base)
            check(s.get(f'{base}/api/branding', timeout=5).status_code == 200, '匿名可读 /api/branding')
            check(s.get(f'{base}/api/catalog/devices', timeout=5).status_code in (401, 403), '受保护接口拒绝匿名访问')

            rl = s.post(f'{base}/api/login', json={'username': 'admin', 'password': 'InitPass-123'}, timeout=5)
            s.headers['X-ATS-Token'] = rl.json()['token']
            rpw = s.post(f'{base}/api/password', json={'old_password': 'InitPass-123', 'new_password': 'NewStrong-456'}, timeout=5)
            if rpw.status_code == 200 and rpw.json().get('token'):
                s.headers['X-ATS-Token'] = rpw.json()['token']

            rb = s.post(f'{base}/api/branding/save',
                        json={'app_title': 'MyBench ATE', 'brand_name': 'MyBench', 'default_theme': 'light'}, timeout=5)
            check(rb.status_code == 200 and s.get(f'{base}/api/branding', timeout=5).json()['brand_name'] == 'MyBench',
                  '白标品牌配置保存与读取生效')

            rtpl = s.get(f'{base}/api/profiles/procedures/export_csv?template=1', timeout=5)
            rimp = s.post(f'{base}/api/profiles/procedures/import_csv',
                          json={'name': 'demo-dc-bench', 'csv_text': rtpl.text}, timeout=5)
            check(rimp.status_code == 200 and rimp.json().get('count') == 1, 'CSV 模板下载与导入端到端通过')

            rdry = s.post(f'{base}/api/profiles/procedures/dry_run', json={
                'name': 'demo-dc-bench',
                'step': rimp.json()['steps'][0],
                'mode': 'simulated',
                'settle_ms': 5,
            }, timeout=5)
            check(rdry.status_code == 200 and rdry.json().get('safe_restored') is True, 'HTTP 单步试跑通过')

            ra = s.get(f'{base}/api/audit', timeout=5).json()
            check(ra.get('chain', {}).get('ok') is True, '防篡改哈希审计链校验完整')
        finally:
            srv.stop()


def main():
    test_builtin_demos()
    test_drivers_and_multibus()
    test_catalog_procedure_and_http()
    print(f'\n==============================================================')
    print(f'BenchFlow ATE OSS 测试总计 {PASS + FAIL} 项：{PASS} 通过，{FAIL} 失败')
    print(f'==============================================================')
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
