# -*- coding: utf-8 -*-
"""轻量级 SCPI 驱动（串口 / TCP 裸 Socket，零 NI-VISA 重依赖）。

设计目标：
- 面向常见平价台式万用表、程控电源、电子负载（OWON / 普源 / 优利德 / 艾德克斯等）；
- 复用 pyserial（串口）与标准库 socket（TCP 5025 等端口），商用打包免装几百 MB VISA 运行库；
- 协议寻址写在通道的 `protocol_addr` 字段：
    · 纯读通道（AI/DI）：如 `MEAS?` 或 `MEAS:VOLT:DC?`
    · 纯写通道（AO/DO）：如 `VOLT {value:.3f}` 或 `OUTP {on_off}`
    · 双向通道：用 `|` 分隔 `读命令|写命令`，如 `VOLT?|VOLT {value:.3f}`
- 支持在 `init(config)` 中传入 `_transport`（单元测试 / 仿真注入）。
"""
from __future__ import annotations

import re
import socket
import threading
import time
from typing import Optional

from framework.driver_base import DriverBase, DriverError, DriverOffline, DriverTimeout

_NUM_RE = re.compile(r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?')


def _decode_eol(eol: str) -> bytes:
    if not eol:
        return b'\n'
    text = str(eol).replace('\\r', '\r').replace('\\n', '\n')
    return text.encode('ascii', errors='ignore') or b'\n'


class SCPISerialTransport:
    """基于 pyserial 的行协议 SCPI 传输层。"""

    def __init__(self, port: str, baudrate: int = 115200, bytesize: int = 8,
                 parity: str = 'N', stopbits: int = 1, timeout: float = 1.0,
                 eol: str = '\n', write_delay_s: float = 0.02):
        import serial  # 延迟导入，保证无 pyserial 环境下模块仍可加载
        self.port = str(port)
        self.baudrate = int(baudrate)
        self.timeout = float(timeout)
        self.eol = _decode_eol(eol)
        self.write_delay_s = max(0.0, float(write_delay_s))
        self._lock = threading.Lock()
        try:
            self._serial = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=int(bytesize),
                parity=str(parity).upper(),
                stopbits=int(stopbits),
                timeout=self.timeout,
                write_timeout=self.timeout,
            )
        except Exception as exc:
            raise DriverOffline(f'SCPI 串口打开失败 ({self.port}): {exc}') from exc

    def write(self, cmd: str) -> None:
        payload = cmd.strip().encode('ascii', errors='ignore') + self.eol
        with self._lock:
            if not self._serial or not self._serial.is_open:
                raise DriverOffline(f'SCPI 串口已关闭: {self.port}')
            try:
                self._serial.write(payload)
                self._serial.flush()
                if self.write_delay_s > 0:
                    time.sleep(self.write_delay_s)
            except Exception as exc:
                raise DriverError(f'SCPI 串口写失败 ({self.port}): {exc}') from exc

    def query(self, cmd: str) -> str:
        payload = cmd.strip().encode('ascii', errors='ignore') + self.eol
        with self._lock:
            if not self._serial or not self._serial.is_open:
                raise DriverOffline(f'SCPI 串口已关闭: {self.port}')
            try:
                try:
                    self._serial.reset_input_buffer()
                except Exception:
                    pass
                self._serial.write(payload)
                self._serial.flush()
                raw = self._serial.read_until(self.eol)
            except Exception as exc:
                raise DriverError(f'SCPI 串口通信异常 ({self.port}): {exc}') from exc
        if not raw:
            raise DriverTimeout(f'SCPI 串口查询超时 ({self.port}): {cmd}')
        return raw.decode('ascii', errors='replace').strip()

    def close(self) -> None:
        with self._lock:
            if self._serial and self._serial.is_open:
                try:
                    self._serial.close()
                except Exception:
                    pass
            self._serial = None


class SCPITCPTransport:
    """基于标准库 TCP Socket 的 SCPI 传输层（兼容 LXI Raw Socket 5025 等）。"""

    def __init__(self, host: str, port: int = 5025, timeout: float = 1.0,
                 eol: str = '\n', write_delay_s: float = 0.01):
        self.host = str(host)
        self.port = int(port)
        self.timeout = float(timeout)
        self.eol = _decode_eol(eol)
        self.write_delay_s = max(0.0, float(write_delay_s))
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._connect()

    def _connect(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            self._sock = sock
        except Exception as exc:
            self._sock = None
            raise DriverOffline(f'SCPI TCP 连接失败 ({self.host}:{self.port}): {exc}') from exc

    def write(self, cmd: str) -> None:
        payload = cmd.strip().encode('ascii', errors='ignore') + self.eol
        with self._lock:
            if self._sock is None:
                self._connect()
            try:
                self._sock.sendall(payload)
                if self.write_delay_s > 0:
                    time.sleep(self.write_delay_s)
            except socket.timeout as exc:
                self._close_locked()
                raise DriverTimeout(f'SCPI TCP 写超时 ({self.host}:{self.port}): {cmd}') from exc
            except Exception as exc:
                self._close_locked()
                raise DriverOffline(f'SCPI TCP 写失败 ({self.host}:{self.port}): {exc}') from exc

    def query(self, cmd: str) -> str:
        payload = cmd.strip().encode('ascii', errors='ignore') + self.eol
        with self._lock:
            if self._sock is None:
                self._connect()
            try:
                self._sock.sendall(payload)
                buf = bytearray()
                while True:
                    chunk = self._sock.recv(1024)
                    if not chunk:
                        self._close_locked()
                        raise DriverOffline(f'SCPI TCP 对端关闭连接 ({self.host}:{self.port})')
                    buf.extend(chunk)
                    if self.eol in buf or len(buf) >= 65536:
                        break
                line = bytes(buf).split(self.eol, 1)[0]
                return line.decode('ascii', errors='replace').strip()
            except socket.timeout as exc:
                # 关闭连接清理残留半截响应，防止下一拍读到上一条命令尾巴（DSH P1-1）
                self._close_locked()
                raise DriverTimeout(f'SCPI TCP 查询超时 ({self.host}:{self.port}): {cmd}') from exc
            except DriverError:
                raise
            except Exception as exc:
                self._close_locked()
                raise DriverOffline(f'SCPI TCP 通信失败 ({self.host}:{self.port}): {exc}') from exc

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


def parse_scpi_value(resp: str, is_digital: bool = False, regex: str = '') -> float | bool:
    """把 SCPI 文本响应解析为 float 或 bool。"""
    text = str(resp or '').strip()
    if not text:
        raise DriverError('SCPI 响应为空')
    if is_digital:
        up = text.upper()
        if up in ('1', 'ON', 'TRUE', 'HIGH'):
            return True
        if up in ('0', 'OFF', 'FALSE', 'LOW'):
            return False
    pattern = re.compile(regex) if regex else _NUM_RE
    m = pattern.search(text)
    if not m:
        raise DriverError(f'SCPI 响应无法解析为数值: {text!r}')
    token = m.group(1) if m.lastindex else m.group(0)
    val = float(token)
    return bool(val) if is_digital else val


def split_protocol_addr(addr: str) -> tuple[str, str]:
    """解析 `read_cmd|write_cmd`；单段时按是否含 `?` 或 `{` 判断读写语义。"""
    raw = str(addr or '').strip()
    if not raw:
        return '', ''
    if '|' in raw:
        left, right = raw.split('|', 1)
        return left.strip(), right.strip()
    if '?' in raw and '{' not in raw:
        return raw, ''
    if '{' in raw:
        return '', raw
    return raw, raw


class SCPIDriver(DriverBase):
    """通用 SCPI 仪表驱动（兼容串口 / TCP / 测试注入传输层）。"""

    def __init__(self):
        self._config: dict = {}
        self._transport = None
        self._online = False
        self._last_error = ''
        self._idn = ''

    def init(self, config: dict) -> None:
        self._config = dict(config or {})
        self._last_error = ''
        injected = self._config.get('_transport')
        if injected is not None:
            self._transport = injected
        else:
            proto = str(self._config.get('protocol', 'scpi_serial') or 'scpi_serial').lower()
            timeout = float(self._config.get('timeout_s', 1.0) or 1.0)
            eol = str(self._config.get('eol', '\n') or '\n')
            delay = float(self._config.get('write_delay_s', 0.02) or 0.0)
            if proto in ('scpi_tcp', 'tcp'):
                host = str(self._config.get('host') or '').strip()
                if not host:
                    raise DriverError('SCPI TCP 缺少 host 配置')
                port = int(self._config.get('port', 5025) or 5025)
                self._transport = SCPITCPTransport(
                    host=host, port=port, timeout=timeout, eol=eol, write_delay_s=delay)
            elif proto in ('scpi_serial', 'serial', 'scpi'):
                port = str(self._config.get('port') or '').strip()
                if not port:
                    raise DriverError('SCPI 串口缺少 port 配置')
                self._transport = SCPISerialTransport(
                    port=port,
                    baudrate=int(self._config.get('baudrate', 115200) or 115200),
                    bytesize=int(self._config.get('bytesize', 8) or 8),
                    parity=str(self._config.get('parity', 'N') or 'N'),
                    stopbits=int(self._config.get('stopbits', 1) or 1),
                    timeout=timeout,
                    eol=eol,
                    write_delay_s=delay,
                )
            else:
                raise DriverError(f'不支持的 SCPI 传输协议: {proto!r}')
        self._online = True
        try:
            for cmd in (self._config.get('init_cmds') or []):
                c = str(cmd or '').strip()
                if c:
                    self._transport.write(c)
        except Exception:
            self.close()
            raise

    def identify(self) -> str:
        if not self._transport or not self._online:
            raise DriverOffline('SCPIDriver: offline')
        self._idn = self._transport.query('*IDN?')
        return self._idn

    def query(self, cmd: str) -> str:
        if not self._transport or not self._online:
            raise DriverOffline('SCPIDriver: offline')
        return self._transport.query(cmd)

    def send(self, cmd: str) -> None:
        if not self._transport or not self._online:
            raise DriverOffline('SCPIDriver: offline')
        self._transport.write(cmd)

    def read_raw(self, ch) -> float | bool:
        if not self._transport:
            raise DriverOffline(f'SCPIDriver offline for {getattr(ch, "name", ch)}')
        paddr = str(getattr(ch, 'protocol_addr', '') or '').strip()
        read_cmd, _ = split_protocol_addr(paddr)
        if not read_cmd:
            raise DriverError(f'SCPI 通道 {ch.name} 缺少读命令（协议寻址列为空）')
        try:
            resp = self._transport.query(read_cmd)
            regex = str(self._config.get('parse_regex') or '')
            val = parse_scpi_value(resp, is_digital=bool(getattr(ch, 'is_digital', False)),
                                   regex=regex)
            self._online = True
            self._last_error = ''
            return val
        except DriverOffline as exc:
            self._online = False
            self._last_error = str(exc)
            raise
        except DriverError as exc:
            self._last_error = str(exc)
            raise

    def write_raw(self, ch, value: float | bool) -> None:
        if not self._transport:
            raise DriverOffline(f'SCPIDriver offline for {getattr(ch, "name", ch)}')
        paddr = str(getattr(ch, 'protocol_addr', '') or '').strip()
        _, write_tpl = split_protocol_addr(paddr)
        if not write_tpl:
            raise DriverError(f'SCPI 通道 {ch.name} 不支持写入（协议寻址无写模板）')
        on_off = 'ON' if bool(value) else 'OFF'
        num_flag = 1 if bool(value) else 0
        try:
            cmd = write_tpl.format(value=value, on_off=on_off, flag=num_flag)
        except Exception as exc:
            raise DriverError(f'SCPI 写命令模板格式化失败 ({write_tpl!r}): {exc}') from exc
        try:
            self._transport.write(cmd)
            self._online = True
            self._last_error = ''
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
        return '' if self._online else (self._last_error or 'SCPI 未连接')
