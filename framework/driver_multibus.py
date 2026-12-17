# -*- coding: utf-8 -*-
"""设备接入 2.0 — Multi-Bus 混合驱动路由器 + 硬件发现与免重启在线点测。

核心能力：
1. MultiBusDriver(DriverBase)：
   - 从 `profiles/<name>/devices.json`（或 config['devices_config']）加载多条物理总线与设备绑定；
   - 同台架可混挂 Modbus RTU + Modbus TCP + SCPI（串口/网口）+ OPC-UA + 局部仿真；
   - 支持单设备级 `mode: "simulated"`（现场缺某台仪表时其余设备仍可跑真机）；
   - `read_batch()` 按子驱动分桶并行容错：单总线掉线不影响其他总线读数。
2. 硬件发现与在线点测（供 P12 向导调用，不依赖重启服务）：
   - `list_serial_ports()`：枚举本机 COM 口及硬件描述；
   - `scan_modbus_rtu()`：快速扫描 RS-485 在线从站（含异常响应识别在线）；
   - `probe_device_channel()`：短生命周期受控连接，支持试读与带自动复位保护的脉冲试写。
"""
from __future__ import annotations

import io
import json
import os
import time
from types import SimpleNamespace
from typing import Optional

from framework.driver_base import (
    DriverBase,
    DriverError,
    DriverOffline,
    ModbusRTUDriver,
    OPCUADriver,
    SimulatedDriver,
)
from framework.driver_modbus_tcp import ModbusTCPDriver
from framework.driver_scpi import SCPIDriver


def _build_sub_driver(protocol: str, bus_cfg: dict, shared_sim: SimulatedDriver,
                      channels: list, cmm_limits: dict) -> DriverBase:
    proto = str(protocol or 'simulated').lower()
    if proto in ('simulated', 'sim'):
        return shared_sim
    cfg = dict(bus_cfg or {})
    cfg.setdefault('channels', channels)
    cfg.setdefault('cmm_limits', cmm_limits)
    if proto == 'modbus_rtu':
        drv = ModbusRTUDriver()
        drv.init(cfg)
        return drv
    if proto == 'modbus_tcp':
        drv = ModbusTCPDriver()
        drv.init(cfg)
        return drv
    if proto in ('scpi_serial', 'scpi_tcp', 'scpi'):
        drv = SCPIDriver()
        drv.init(cfg)
        return drv
    if proto == 'opcua':
        drv = OPCUADriver()
        drv.init(cfg)
        return drv
    raise DriverError(f'MultiBus 不支持的总线协议: {protocol!r}')


class MultiBusDriver(DriverBase):
    """按 ch.device_id 路由到多条物理总线的统一驱动（100% 兼容 DriverBase）。"""

    supports_batch_read = True

    def __init__(self):
        self._config: dict = {}
        self._devices_cfg: dict = {}
        self._bus_drivers: dict[str, DriverBase] = {}
        self._bus_errors: dict[str, str] = {}
        self._device_drivers: dict[str, DriverBase] = {}
        self._sim_driver: Optional[SimulatedDriver] = None
        self._fallback_driver: Optional[DriverBase] = None
        self._online = False

    def init(self, config: dict) -> None:
        self._config = dict(config or {})
        self._bus_drivers = {}
        self._bus_errors = {}
        self._device_drivers = {}

        dcfg = self._config.get('devices_config')
        if dcfg is None:
            pdir = str(self._config.get('profile_dir') or '')
            dpath = os.path.join(pdir, 'devices.json') if pdir else ''
            if dpath and os.path.isfile(dpath):
                with io.open(dpath, encoding='utf-8') as f:
                    dcfg = json.load(f)
            else:
                dcfg = {'buses': [], 'devices': []}
        if not isinstance(dcfg, dict):
            raise DriverError('devices.json 根节点必须是 JSON 对象')
        self._devices_cfg = dcfg

        channels = list(self._config.get('channels') or [])
        cmm_limits = dict(self._config.get('cmm_limits') or {})

        # 共享局部仿真驱动（供 mode=="simulated" 的设备使用）
        self._sim_driver = SimulatedDriver()
        self._sim_driver.init({'channels': channels, 'cmm_limits': cmm_limits})

        buses_by_id: dict[str, dict] = {}
        for b in (dcfg.get('buses') or []):
            if isinstance(b, dict) and b.get('id'):
                buses_by_id[str(b['id'])] = dict(b)

        # 统计哪些 bus 实际有 live 设备（纯 simulated 设备的总线不必强开串口）
        active_live_buses = set()
        for dev in (dcfg.get('devices') or []):
            if not isinstance(dev, dict) or not dev.get('id'):
                continue
            mode = str(dev.get('mode', 'live') or 'live').lower()
            if mode != 'simulated' and dev.get('bus_id'):
                active_live_buses.add(str(dev['bus_id']))

        injected_buses = self._config.get('_bus_drivers') or {}
        for bid, bcfg in buses_by_id.items():
            if bid in injected_buses:
                self._bus_drivers[bid] = injected_buses[bid]
                continue
            if bid not in active_live_buses:
                continue
            try:
                self._bus_drivers[bid] = _build_sub_driver(
                    bcfg.get('protocol', 'modbus_rtu'), bcfg, self._sim_driver,
                    channels, cmm_limits)
            except Exception as exc:
                self._bus_errors[bid] = str(exc)

        for dev in (dcfg.get('devices') or []):
            if not isinstance(dev, dict) or not dev.get('id'):
                continue
            did = str(dev['id'])
            mode = str(dev.get('mode', 'live') or 'live').lower()
            if mode == 'simulated':
                self._device_drivers[did] = self._sim_driver
                continue
            bid = str(dev.get('bus_id') or '')
            if bid in self._bus_drivers:
                self._device_drivers[did] = self._bus_drivers[bid]
            elif bid in self._bus_errors:
                # 保留缺失标记，读写时给出明确总线错误信息
                continue
            else:
                self._bus_errors[bid or did] = f'设备 {did} 引用的总线 {bid!r} 不存在'

        # 兜底驱动（供未写 device_id 的旧通道使用）
        if self._bus_drivers:
            self._fallback_driver = next(iter(self._bus_drivers.values()))
        else:
            self._fallback_driver = self._sim_driver

        self._online = bool(self._bus_drivers) or (self._sim_driver is not None and not self._bus_errors)

    def _driver_for(self, ch) -> DriverBase:
        did = str(getattr(ch, 'device_id', '') or '').strip()
        if did:
            drv = self._device_drivers.get(did)
            if drv is not None:
                return drv
            # 找出对应总线错误原因
            for dev in (self._devices_cfg.get('devices') or []):
                if isinstance(dev, dict) and str(dev.get('id', '')) == did:
                    bid = str(dev.get('bus_id') or '')
                    err = self._bus_errors.get(bid) or self._bus_errors.get(did) or '总线未初始化'
                    raise DriverOffline(f'设备 {did} (总线 {bid}) 离线：{err}')
            raise DriverError(f'通道 {ch.name} 引用了未知设备 ID: {did!r}')
        if self._fallback_driver is None:
            raise DriverOffline(f'MultiBus 无可用驱动: {ch.name}')
        return self._fallback_driver

    def read_raw(self, ch) -> float | bool:
        return self._driver_for(ch).read_raw(ch)

    def write_raw(self, ch, value: float | bool) -> None:
        self._driver_for(ch).write_raw(ch, value)

    def read_batch(self, channels: list) -> dict:
        out: dict = {}
        buckets: dict[int, tuple[DriverBase, list]] = {}
        for ch in channels:
            try:
                drv = self._driver_for(ch)
            except DriverError:
                out[ch.name] = (None, None)
                continue
            key = id(drv)
            if key not in buckets:
                buckets[key] = (drv, [])
            buckets[key][1].append(ch)
        for drv, chs in buckets.values():
            try:
                part = drv.read_batch(chs)
                out.update(part)
            except Exception:
                # 局部总线故障隔离：只置空该总线下的通道，不拖垮其他总线
                for c in chs:
                    out[c.name] = (None, None)
        return out

    def bus_status(self) -> dict:
        st = {}
        for bid, drv in self._bus_drivers.items():
            st[bid] = {
                'online': bool(drv.is_online()),
                'reason': drv.degraded_reason() if hasattr(drv, 'degraded_reason') else '',
            }
        for bid, err in self._bus_errors.items():
            st[bid] = {'online': False, 'reason': err}
        return st

    def is_online(self) -> bool:
        if self._bus_drivers:
            return any(d.is_online() for d in self._bus_drivers.values())
        return bool(self._online)

    def degraded_reason(self) -> str:
        reasons = []
        for bid, err in self._bus_errors.items():
            reasons.append(f'{bid}: {err}')
        for bid, drv in self._bus_drivers.items():
            if not drv.is_online():
                r = drv.degraded_reason() if hasattr(drv, 'degraded_reason') else '离线'
                reasons.append(f'{bid}: {r}')
        return '；'.join(reasons)

    def close(self) -> None:
        seen = set()
        for drv in list(self._bus_drivers.values()) + ([self._sim_driver] if self._sim_driver else []):
            if drv is not None and id(drv) not in seen:
                seen.add(id(drv))
                try:
                    drv.close()
                except Exception:
                    pass
        self._bus_drivers = {}
        self._device_drivers = {}
        self._fallback_driver = None
        self._online = False


# ─────────────────── 硬件发现与免重启在线点测（P12 向导后端） ───────────────────

def list_serial_ports() -> list[dict]:
    """枚举本机串口列表（无 pyserial 时安全返回空列表）。"""
    try:
        from serial.tools import list_ports
    except Exception:
        return []
    out = []
    for p in list_ports.comports():
        out.append({
            'port': str(p.device),
            'description': str(getattr(p, 'description', '') or ''),
            'hwid': str(getattr(p, 'hwid', '') or ''),
            'manufacturer': str(getattr(p, 'manufacturer', '') or ''),
        })
    out.sort(key=lambda x: x['port'])
    return out


def scan_modbus_rtu(port: str, baudrate: int = 9600, parity: str = 'N',
                    start_slave: int = 1, end_slave: int = 16,
                    timeout_s: float = 0.15) -> dict:
    """快速扫描指定串口上在线的 Modbus RTU 从站。

    技巧：只要收到合法 CRC 的正常帧 **或** Modbus 异常帧（如 0x02 非法地址），
    均证明该站号上确实挂着响应设备，避免因 0x0000 寄存器不存在而漏扫。
    """
    from framework.driver_modbus_impl import SerialTransport

    s0 = max(1, min(247, int(start_slave)))
    s1 = max(s0, min(247, int(end_slave)))
    if s1 - s0 > 64:
        raise ValueError('单次扫描站号跨度最多 64 个（防止串口阻塞过久）')
    t0 = time.monotonic()
    # 若该串口已有共享 SerialTransport 单例（如空闲监视态），记录原 timeout/retries 并在扫完恢复（DSH P1-9）
    _key = (str(port).upper(), int(baudrate), 8, str(parity).upper(), 1)
    with SerialTransport._instances_lock:
        _existing = SerialTransport._instances.get(_key)
        _saved_timeout = _existing.timeout if _existing is not None else None
        _saved_retries = _existing.retries if _existing is not None else None

    tr = SerialTransport(
        port=str(port),
        baudrate=int(baudrate),
        parity=str(parity).upper(),
        timeout=max(0.05, min(2.0, float(timeout_s))),
        retries=0,
    )
    tr.acquire()
    found = []
    try:
        for slave in range(s0, s1 + 1):
            hit = None
            for fn_name, fn in (('FC03', lambda s=slave: tr.read_holding(s, 0, 1)),
                                ('FC04', lambda s=slave: tr.read_input(s, 0, 1)),
                                ('FC01', lambda s=slave: tr.read_coil(s, 0))):
                try:
                    val = fn()
                    hit = {'slave': slave, 'probe': fn_name, 'sample': val, 'note': '正常响应'}
                    break
                except DriverTimeout:
                    continue
                except DriverError as exc:
                    msg = str(exc)
                    # Modbus 异常码响应说明从站实际在线且校验 CRC 通过
                    if 'exception' in msg.lower() or '异常' in msg:
                        hit = {'slave': slave, 'probe': fn_name, 'sample': None,
                               'note': f'在线（从站返回异常帧：{msg[:60]}）'}
                        break
            if hit:
                found.append(hit)
    finally:
        if _saved_timeout is not None:
            tr.timeout = _saved_timeout
            tr.retries = _saved_retries
            try:
                if tr._serial and tr._serial.is_open:
                    tr._serial.timeout = _saved_timeout
                    tr._serial.write_timeout = _saved_timeout
            except Exception:
                pass
        tr.release()
    return {
        'port': str(port),
        'baudrate': int(baudrate),
        'range': [s0, s1],
        'found': found,
        'elapsed_ms': int((time.monotonic() - t0) * 1000),
    }


def _make_probe_channel(ch_cfg: dict, dev_cfg: dict):
    """用简单配置构造供驱动读写的临时通道对象。"""
    from framework.channel import Channel

    slave = ch_cfg.get('slave_addr')
    if slave is None:
        slave = (dev_cfg.get('address') or {}).get('slave', 1)
    return Channel(
        name=str(ch_cfg.get('name') or 'PROBE_CH'),
        channel_index=int(ch_cfg.get('channel_index', 0) or 0),
        channel_type=str(ch_cfg.get('type') or ch_cfg.get('channel_type') or 'AI').upper(),
        description=str(ch_cfg.get('description') or ''),
        unit=str(ch_cfg.get('unit') or ''),
        low_range=float(ch_cfg.get('low_range', 0.0) or 0.0),
        high_range=float(ch_cfg.get('high_range', 100.0) or 100.0),
        slave_addr=int(slave or 0),
        func_code=int(ch_cfg.get('func_code', 3) or 3),
        register_hex=str(ch_cfg.get('register_hex') or '0x0000'),
        register_type=str(ch_cfg.get('register_type') or 'holding'),
        data_type=str(ch_cfg.get('data_type') or 'uint16'),
        scale=float(ch_cfg.get('scale', 1.0) or 1.0),
        offset=float(ch_cfg.get('offset', 0.0) or 0.0),
        inverse=bool(ch_cfg.get('inverse', False)),
        safe_state=(float(ch_cfg['safe_state']) if ch_cfg.get('safe_state') is not None else None),
        protocol_addr=str(ch_cfg.get('protocol_addr') or ''),
        device_id=str(dev_cfg.get('id') or 'probe_dev'),
    )


def probe_device_channel(bus_cfg: dict, dev_cfg: dict, ch_cfg: dict,
                         action: str = 'read', value=None,
                         pulse_ms: int = 0, confirm_write: bool = False) -> dict:
    """免重启短生命周期在线点测（试读 / 试写 / *IDN? 识别）。

    安全规则：
    - action='write' 必须显式 confirm_write=True；
    - DO 脉冲试写（pulse_ms > 0）会在 max 5000ms 内自动恢复 safe_state（默认 False）。
    """
    act = str(action or 'read').lower()
    if act not in ('read', 'write', 'identify'):
        raise ValueError(f'不支持的点测动作: {act!r}（支持 read / write / identify）')
    if act == 'write' and not confirm_write:
        raise ValueError('在线试写必须明确 confirm_write=true（安全防呆拦截）')

    t0 = time.monotonic()
    mode = str((dev_cfg or {}).get('mode', 'live') or 'live').lower()
    proto = str((bus_cfg or {}).get('protocol', 'modbus_rtu') or 'modbus_rtu').lower()
    ch = _make_probe_channel(ch_cfg or {}, dev_cfg or {})
    if act == 'write' and pulse_ms and int(pulse_ms) > 0 and not ch.is_digital:
        raise ValueError('脉冲自动复位试写仅支持数字量/继电器(DO)通道；模拟量通道请确认安全后将脉冲设为 0')

    # 仿真模式：无真机时也能完整体验点测流与回归测试
    if mode == 'simulated' or proto in ('simulated', 'sim'):
        sim = SimulatedDriver()
        sim.init({'channels': [ch]})
        try:
            if act == 'identify':
                return {
                    'ok': True, 'mode': 'simulated', 'action': act,
                    'idn': f"SIMULATED,{dev_cfg.get('catalog_id', 'GENERIC')},{dev_cfg.get('id', 'dev')},1.0",
                    'latency_ms': int((time.monotonic() - t0) * 1000),
                }
            if act == 'write':
                sim.write(ch, value)
                restored = False
                if pulse_ms and int(pulse_ms) > 0 and ch.is_digital:
                    time.sleep(min(int(pulse_ms), 200) / 1000.0)
                    safe_v = bool(ch.safe_state) if ch.safe_state is not None else False
                    sim.write(ch, safe_v)
                    restored = True
                return {
                    'ok': True, 'mode': 'simulated', 'action': act,
                    'written': value, 'pulse_restored': restored,
                    'latency_ms': int((time.monotonic() - t0) * 1000),
                }
            raw, eng = sim.read_with_raw(ch)
            return {
                'ok': True, 'mode': 'simulated', 'action': act,
                'raw': raw, 'value': eng, 'unit': ch.unit,
                'latency_ms': int((time.monotonic() - t0) * 1000),
            }
        finally:
            sim.close()

    # 真实总线短连接点测
    drv_cfg = dict(bus_cfg or {})
    drv_cfg.setdefault('retries', 0)
    drv_cfg.setdefault('timeout_s', 0.8)
    sim_dummy = SimulatedDriver()
    drv = _build_sub_driver(proto, drv_cfg, sim_dummy, [ch], {})
    try:
        if act == 'identify':
            if isinstance(drv, SCPIDriver):
                idn = drv.identify()
                return {
                    'ok': True, 'mode': 'live', 'action': act, 'idn': idn,
                    'latency_ms': int((time.monotonic() - t0) * 1000),
                }
            # Modbus 等无 *IDN? 的设备退回试读探测点
            raw, eng = drv.read_with_raw(ch)
            return {
                'ok': True, 'mode': 'live', 'action': act,
                'idn': f'{proto} slave={ch.slave_addr} 在线',
                'raw': raw, 'value': eng, 'unit': ch.unit,
                'latency_ms': int((time.monotonic() - t0) * 1000),
            }
        if act == 'write':
            drv.write(ch, value)
            restored = False
            if pulse_ms and int(pulse_ms) > 0 and ch.is_digital:
                time.sleep(min(int(pulse_ms), 5000) / 1000.0)
                safe_v = bool(ch.safe_state) if ch.safe_state is not None else False
                try:
                    drv.write(ch, safe_v)
                    restored = True
                except Exception as re_exc:
                    return {
                        'ok': False, 'mode': 'live', 'action': act,
                        'written': value, 'pulse_restored': False, 'restore_failed': True,
                        'error': f'安全复位失败（输出可能停留在写入态，请立即人工检查）：{re_exc}',
                        'latency_ms': int((time.monotonic() - t0) * 1000),
                    }
            return {
                'ok': True, 'mode': 'live', 'action': act,
                'written': value, 'pulse_restored': restored, 'restore_failed': False,
                'latency_ms': int((time.monotonic() - t0) * 1000),
            }
        raw, eng = drv.read_with_raw(ch)
        return {
            'ok': True, 'mode': 'live', 'action': act,
            'raw': raw, 'value': eng, 'unit': ch.unit,
            'latency_ms': int((time.monotonic() - t0) * 1000),
        }
    except Exception as exc:
        return {
            'ok': False, 'mode': 'live', 'action': act,
            'error': str(exc),
            'latency_ms': int((time.monotonic() - t0) * 1000),
        }
    finally:
        drv.close()
