# -*- coding: utf-8 -*-
"""纯标准库 Modbus TCP 驱动（零第三方依赖，兼容 MBAP 7 字节头）。

支持功能码：
- FC01 读线圈（单点与批量）
- FC02 读离散输入（单点与批量）
- FC03 读保持寄存器（单点与批量）
- FC04 读输入寄存器（单点与批量）
- FC05 写单线圈
- FC06 写单保持寄存器
"""
from __future__ import annotations

import socket
import struct
import threading
import time
from typing import Optional

from framework.driver_base import DriverBase, DriverError, DriverOffline, DriverTimeout


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise DriverOffline('Modbus TCP 对端断开连接')
        buf.extend(chunk)
    return bytes(buf)


class ModbusTCPTransport:
    """线程安全的 Modbus TCP 传输层，方法签名与 SerialTransport 对齐。"""

    def __init__(self, host: str, port: int = 502, timeout: float = 1.0, retries: int = 1):
        self.host = str(host)
        self.port = int(port)
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._tid = 0
        self._connect()

    def _connect(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            self._sock = sock
        except Exception as exc:
            self._sock = None
            raise DriverOffline(f'Modbus TCP 连接失败 ({self.host}:{self.port}): {exc}') from exc

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def release(self) -> None:
        self.close()

    def _next_tid(self) -> int:
        self._tid = (self._tid + 1) & 0xFFFF
        if self._tid == 0:
            self._tid = 1
        return self._tid

    def _request(self, unit_id: int, pdu: bytes) -> bytes:
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            with self._lock:
                if self._sock is None:
                    self._connect()
                tid = self._next_tid()
                mbap = struct.pack('>HHHB', tid, 0, len(pdu) + 1, int(unit_id) & 0xFF)
                try:
                    self._sock.sendall(mbap + pdu)
                    hdr = _recv_exact(self._sock, 7)
                    r_tid, r_proto, r_len, r_uid = struct.unpack('>HHHB', hdr)
                    if r_proto != 0 or r_len < 2:
                        raise DriverError(f'Modbus TCP 非法 MBAP 头: proto={r_proto}, len={r_len}')
                    resp_pdu = _recv_exact(self._sock, r_len - 1)
                    if r_tid != tid:
                        raise DriverError(f'Modbus TCP 事务号不匹配: 期望 {tid}, 收到 {r_tid}')
                    if resp_pdu[0] & 0x80:
                        exc_code = resp_pdu[1] if len(resp_pdu) > 1 else 0
                        raise DriverError(
                            f'Modbus TCP 异常响应: unit={r_uid} fc=0x{resp_pdu[0]:02X} code=0x{exc_code:02X}')
                    return resp_pdu
                except socket.timeout as exc:
                    # 超时后断开旧 socket，避免重试时读到迟到旧帧导致 TID 连锁错配（DSH P1-3）
                    self._close_locked()
                    last_exc = DriverTimeout(
                        f'Modbus TCP 超时 ({self.host}:{self.port} unit={unit_id})')
                except DriverOffline as exc:
                    self._close_locked()
                    last_exc = exc
                except DriverError:
                    raise
                except Exception as exc:
                    self._close_locked()
                    last_exc = DriverOffline(
                        f'Modbus TCP 通信失败 ({self.host}:{self.port}): {exc}')
            if attempt < self.retries:
                time.sleep(0.05)
        raise last_exc or DriverOffline('Modbus TCP 请求失败')

    def read_holding(self, slave: int, addr: int, count: int = 1) -> list[int]:
        pdu = struct.pack('>BHH', 3, int(addr), int(count))
        resp = self._request(slave, pdu)
        byte_count = resp[1]
        if len(resp) < 2 + byte_count or byte_count != count * 2:
            raise DriverError(f'FC03 长度异常: 期望 {count*2} 字节，收到 {byte_count}')
        return list(struct.unpack(f'>{count}H', resp[2:2 + byte_count]))

    def read_input(self, slave: int, addr: int, count: int = 1) -> list[int]:
        pdu = struct.pack('>BHH', 4, int(addr), int(count))
        resp = self._request(slave, pdu)
        byte_count = resp[1]
        if len(resp) < 2 + byte_count or byte_count != count * 2:
            raise DriverError(f'FC04 长度异常: 期望 {count*2} 字节，收到 {byte_count}')
        return list(struct.unpack(f'>{count}H', resp[2:2 + byte_count]))

    def read_coil_batch(self, slave: int, addr: int, count: int) -> list[bool]:
        pdu = struct.pack('>BHH', 1, int(addr), int(count))
        resp = self._request(slave, pdu)
        data = resp[2:2 + resp[1]]
        return [bool((data[i // 8] >> (i % 8)) & 1) for i in range(count)]

    def read_coil(self, slave: int, addr: int) -> bool:
        return self.read_coil_batch(slave, addr, 1)[0]

    def read_discrete_batch(self, slave: int, addr: int, count: int) -> list[bool]:
        pdu = struct.pack('>BHH', 2, int(addr), int(count))
        resp = self._request(slave, pdu)
        data = resp[2:2 + resp[1]]
        return [bool((data[i // 8] >> (i % 8)) & 1) for i in range(count)]

    def read_discrete(self, slave: int, addr: int) -> bool:
        return self.read_discrete_batch(slave, addr, 1)[0]

    def write_coil(self, slave: int, addr: int, value: bool) -> None:
        pdu = struct.pack('>BHH', 5, int(addr), 0xFF00 if value else 0x0000)
        self._request(slave, pdu)

    def write_single(self, slave: int, addr: int, value: int) -> None:
        pdu = struct.pack('>BHH', 6, int(addr), int(value) & 0xFFFF)
        self._request(slave, pdu)


class ModbusTCPDriver(DriverBase):
    """Modbus TCP 驱动，支持单点读写与宽度感知批量读。"""

    supports_batch_read = True

    def __init__(self):
        self._config: dict = {}
        self._transport: Optional[ModbusTCPTransport] = None
        self._online = False
        self._last_error = ''

    def init(self, config: dict) -> None:
        self._config = dict(config or {})
        self._last_error = ''
        injected = self._config.get('_transport')
        if injected is not None:
            self._transport = injected
        else:
            host = str(self._config.get('host') or '').strip()
            if not host:
                raise DriverError('Modbus TCP 缺少 host 配置')
            port = int(self._config.get('port', 502) or 502)
            timeout = float(self._config.get('timeout_s', 1.0) or 1.0)
            retries = int(self._config.get('retries', 1) or 0)
            self._transport = ModbusTCPTransport(
                host=host, port=port, timeout=timeout, retries=retries)
        self._online = True

    @staticmethod
    def _decode(ch, values):
        dec = getattr(ch, 'decode_registers', None)
        return dec(values) if callable(dec) else values[0]

    def read_raw(self, ch) -> float | bool:
        if not self._transport or not self._online:
            raise DriverOffline(f'ModbusTCP offline for {ch.name}')
        slave = int(getattr(ch, 'slave_addr', 1) or 1)
        addr = ch.register_int
        rtype = str(getattr(ch, 'register_type', 'holding') or 'holding').lower()
        func = int(getattr(ch, 'func_code', 3) or 3)
        width = max(1, int(getattr(ch, 'register_width', 1) or 1))
        try:
            if rtype == 'coil' or func == 1:
                return self._transport.read_coil(slave, addr)
            if rtype == 'discrete' or func == 2:
                return self._transport.read_discrete(slave, addr)
            if rtype == 'input' or func == 4:
                return self._decode(ch, self._transport.read_input(slave, addr, width))
            if rtype == 'holding' or func == 3:
                return self._decode(ch, self._transport.read_holding(slave, addr, width))
            raise DriverError(f'不支持的寄存器类型: {rtype!r}')
        except DriverOffline as exc:
            self._online = False
            self._last_error = str(exc)
            raise
        except DriverError as exc:
            self._last_error = str(exc)
            raise

    def read_batch(self, channels: list) -> dict:
        if not self._transport or not self._online:
            raise DriverOffline('ModbusTCP offline for batch read')
        out = {}
        buckets: dict = {}
        for ch in channels:
            key = (
                int(getattr(ch, 'slave_addr', 1) or 1),
                str(getattr(ch, 'register_type', 'holding') or 'holding').lower(),
                int(getattr(ch, 'func_code', 3) or 3),
            )
            buckets.setdefault(key, []).append(ch)
        for (slave, rtype, func), chs in buckets.items():
            usable = []
            for c in chs:
                try:
                    a = c.register_int
                except Exception:
                    out[c.name] = (None, None)
                    continue
                w = max(1, int(getattr(c, 'register_width', 1) or 1))
                usable.append((a, w, c))
            usable.sort(key=lambda t: t[0])
            is_digital = rtype in ('coil', 'discrete') or func in (1, 2)
            max_span = 2000 if is_digital else 125
            segs, cur = [], []
            for a, w, c in usable:
                if cur:
                    seg_start = cur[0][0]
                    next_end = max(max(x + y for x, y, _ in cur), a + w)
                    if a != cur[-1][0] + cur[-1][1] or (next_end - seg_start) > max_span:
                        segs.append(cur)
                        cur = []
                cur.append((a, w, c))
            if cur:
                segs.append(cur)
            for seg in segs:
                start = seg[0][0]
                span = max(a + w for a, w, _ in seg) - start
                try:
                    if rtype == 'coil' or func == 1:
                        vals = self._transport.read_coil_batch(slave, start, span)
                    elif rtype == 'discrete' or func == 2:
                        vals = self._transport.read_discrete_batch(slave, start, span)
                    elif rtype == 'input' or func == 4:
                        vals = self._transport.read_input(slave, start, span)
                    else:
                        vals = self._transport.read_holding(slave, start, span)
                except DriverOffline as exc:
                    self._online = False
                    self._last_error = str(exc)
                    for _, _, c in seg:
                        out[c.name] = (None, None)
                    raise
                except Exception as exc:
                    self._last_error = str(exc)
                    for _, _, c in seg:
                        out[c.name] = (None, None)
                else:
                    for a, w, c in seg:
                        chunk = vals[a - start: a - start + w]
                        if is_digital:
                            raw = bool(chunk[0]) if chunk else False
                            eng = (not raw) if getattr(c, 'inverse', False) else raw
                            out[c.name] = (raw, eng)
                        else:
                            raw = self._decode(c, chunk)
                            out[c.name] = (raw, c.raw_to_engineering(raw))
        return out

    def write_raw(self, ch, value: float | bool) -> None:
        if not self._transport or not self._online:
            raise DriverOffline(f'ModbusTCP offline for {ch.name}')
        slave = int(getattr(ch, 'slave_addr', 1) or 1)
        addr = ch.register_int
        rtype = str(getattr(ch, 'register_type', 'holding') or 'holding').lower()
        try:
            if rtype == 'coil':
                self._transport.write_coil(slave, addr, bool(value))
            elif rtype == 'holding':
                if str(getattr(ch, 'data_type', '') or '').lower() == 'float32' or int(getattr(ch, 'register_width', 1) or 1) > 1:
                    raise DriverError(
                        f'Channel {ch.name}: float32/多寄存器写入（FC16）尚未实现，拒绝静默截断为单寄存器')
                self._transport.write_single(slave, addr, int(value) & 0xFFFF)
            else:
                raise DriverError(f'ModbusTCP 通道 {ch.name} 不支持写入 ({rtype})')
        except DriverOffline as exc:
            self._online = False
            self._last_error = str(exc)
            raise
        except DriverError as exc:
            self._last_error = str(exc)
            raise

    def close(self) -> None:
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass
            self._transport = None
        self._online = False

    def is_online(self) -> bool:
        return self._online

    def degraded_reason(self) -> str:
        return '' if self._online else (self._last_error or 'Modbus TCP 未连接')
