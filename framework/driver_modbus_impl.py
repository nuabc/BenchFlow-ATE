# -*- coding: utf-8 -*-
"""Minimal Modbus RTU transport over pyserial.

The transport owns one serial port and performs one request at a time. Device
register mapping remains profile data; this module only implements RTU frames.
"""
from __future__ import annotations

import threading
import time
import weakref

import serial

from framework.driver_base import DriverError, DriverTimeout


class SerialTransport:
    _instances = weakref.WeakValueDictionary()
    _instances_lock = threading.Lock()

    def __new__(cls, port: str, baudrate: int = 9600, bytesize: int = 8,
                parity: str = 'N', stopbits: int = 1, timeout: float = 1.0,
                retries: int = 1):
        key = (str(port).upper(), int(baudrate), int(bytesize),
               str(parity).upper(), int(stopbits))
        with cls._instances_lock:
            current = cls._instances.get(key)
            if current is not None:
                current.timeout = min(current.timeout, float(timeout))
                current.retries = max(current.retries, max(0, int(retries)))
                return current
            instance = super().__new__(cls)
            instance._instance_key = key
            cls._instances[key] = instance
            return instance

    def __init__(self, port: str, baudrate: int = 9600, bytesize: int = 8,
                 parity: str = 'N', stopbits: int = 1, timeout: float = 1.0,
                 retries: int = 1):
        if getattr(self, '_initialized', False):
            return
        self.port = port
        self._baudrate = int(baudrate)
        self._bytesize = int(bytesize)
        self._parity = str(parity).upper()
        self._stopbits = int(stopbits)
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self._lock = threading.Lock()
        self._last_reopen_at = 0.0
        try:
            self._serial = serial.Serial(
                port=port, baudrate=self._baudrate, bytesize=self._bytesize,
                parity=self._parity, stopbits=self._stopbits,
                timeout=self.timeout, write_timeout=self.timeout)
        except Exception:
            with self._instances_lock:
                self._instances.pop(self._instance_key, None)
            raise
        self._ref_count = 0
        self._initialized = True

    def force_reopen(self, cooldown_s: float = 0.5) -> bool:
        """强制关闭并重开底层串口（解决多通道共享 SerialTransport 时单通道 release 关不掉卡死 COM 口的问题）。

        带冷却窗防多通道同时重连风暴。成功返回 True，冷却期内返回 True（视作刚重开过）。
        """
        with self._lock:
            now = time.monotonic()
            if self._serial and self._serial.is_open and (now - self._last_reopen_at) < cooldown_s:
                return True
            try:
                if self._serial and self._serial.is_open:
                    self._serial.close()
            except Exception:
                pass
            self._serial = serial.Serial(
                port=self.port, baudrate=self._baudrate, bytesize=self._bytesize,
                parity=self._parity, stopbits=self._stopbits,
                timeout=self.timeout, write_timeout=self.timeout)
            self._last_reopen_at = time.monotonic()
            self._initialized = True
            return True

    def acquire(self):
        with self._instances_lock:
            if not self._initialized or not self._serial.is_open:
                raise DriverError(f'Modbus serial port {self.port} is closed')
            self._ref_count += 1
        return self

    def release(self):
        with self._instances_lock:
            if self._ref_count <= 0:
                return
            self._ref_count -= 1
            if self._ref_count > 0:
                return
            if self._serial and self._serial.is_open:
                self._serial.close()
            self._instances.pop(self._instance_key, None)
            self._initialized = False

    @staticmethod
    def crc16(data: bytes) -> int:
        crc = 0xFFFF
        for byte in data:
            crc ^= byte
            for _ in range(8):
                crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
        return crc

    @classmethod
    def _frame(cls, payload: bytes) -> bytes:
        crc = cls.crc16(payload)
        return payload + bytes((crc & 0xFF, crc >> 8))

    @classmethod
    def _check_crc(cls, frame: bytes) -> bytes:
        if len(frame) < 4:
            raise DriverError('Modbus RTU response is too short')
        expected = cls.crc16(frame[:-2])
        actual = frame[-2] | (frame[-1] << 8)
        if actual != expected:
            raise DriverError('Modbus RTU CRC mismatch')
        return frame[:-2]

    def _read_exact(self, size: int) -> bytes:
        deadline = time.monotonic() + self.timeout
        chunks = bytearray()
        while len(chunks) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DriverTimeout(f'Modbus RTU timeout on {self.port}')
            self._serial.timeout = remaining
            part = self._serial.read(size - len(chunks))
            if part:
                chunks.extend(part)
        return bytes(chunks)

    def _request(self, slave: int, function: int, data: bytes,
                 response_length=None) -> bytes:
        if not 1 <= int(slave) <= 247:
            raise DriverError(f'Invalid Modbus slave address: {slave}')
        request = self._frame(bytes((int(slave), int(function))) + data)
        last_error = None
        with self._lock:
            for attempt in range(self.retries + 1):
                try:
                    self._serial.timeout = self.timeout
                    self._serial.reset_input_buffer()
                    self._serial.write(request)
                    self._serial.flush()
                    header = self._read_exact(2)
                    if header[0] != int(slave):
                        raise DriverError(f'Modbus slave mismatch: {header[0]}')
                    if header[1] == (int(function) | 0x80):
                        frame = self._check_crc(header + self._read_exact(3))
                        raise DriverError(f'Modbus exception code {frame[2]}')
                    if header[1] != int(function):
                        raise DriverError(f'Modbus function mismatch: {header[1]}')
                    if response_length is not None:
                        rest = self._read_exact(response_length - 2)
                    else:
                        count = self._read_exact(1)[0]
                        rest = bytes((count,)) + self._read_exact(count + 2)
                    return self._check_crc(header + rest)
                except DriverError as exc:
                    last_error = exc
                    if isinstance(exc, DriverTimeout) and attempt < self.retries:
                        continue
                    raise
                except serial.SerialException as exc:
                    raise DriverError(f'Modbus serial error on {self.port}: {exc}') from exc
        raise last_error or DriverTimeout(f'Modbus RTU timeout on {self.port}')

    def _read_bits(self, slave: int, function: int, address: int, count: int = 1):
        if not 1 <= count <= 2000:
            raise DriverError(f'Invalid bit count: {count}')
        response = self._request(slave, function,
                                 int(address).to_bytes(2, 'big') + int(count).to_bytes(2, 'big'))
        if response[2] * 8 < count:
            raise DriverError('Modbus bit response has insufficient data')
        return [bool(response[3 + i // 8] & (1 << (i % 8))) for i in range(count)]

    def _read_registers(self, slave: int, function: int, address: int, count: int = 1):
        if not 1 <= count <= 125:
            raise DriverError(f'Invalid register count: {count}')
        response = self._request(slave, function,
                                 int(address).to_bytes(2, 'big') + int(count).to_bytes(2, 'big'))
        if response[2] != count * 2:
            raise DriverError('Modbus register response length mismatch')
        return [int.from_bytes(response[i:i + 2], 'big')
                for i in range(3, 3 + count * 2, 2)]

    def read_coil(self, slave: int, address: int) -> bool:
        return self._read_bits(slave, 1, address)[0]

    def read_discrete(self, slave: int, address: int) -> bool:
        return self._read_bits(slave, 2, address)[0]

    # ★★ 2026-10-08 新增：**位批量读**（需求方裁定 B3：把 `polls` 接上）。
    #   ★ 为什么需要：`_read_bits` 本来就支持 `count`（FC01/FC02 一帧读多位），
    #     但外面只暴露了"读 1 位" ⇒ 一组线圈/离散量只能逐条读（每条约一帧）。
    #   ★ 与寄存器批量读（`read_holding(count)`）配套，让"一帧读一组"对
    #     **四种地址空间**都成立。
    def read_coil_batch(self, slave: int, address: int, count: int = 1):
        return self._read_bits(slave, 1, address, count)

    def read_discrete_batch(self, slave: int, address: int, count: int = 1):
        return self._read_bits(slave, 2, address, count)

    def read_holding(self, slave: int, address: int, count: int = 1):
        return self._read_registers(slave, 3, address, count)

    def read_input(self, slave: int, address: int, count: int = 1):
        return self._read_registers(slave, 4, address, count)

    def write_coil(self, slave: int, address: int, value: bool):
        encoded = 0xFF00 if value else 0x0000
        data = int(address).to_bytes(2, 'big') + encoded.to_bytes(2, 'big')
        response = self._request(slave, 5, data, response_length=8)
        if response[2:6] != data:
            raise DriverError('Modbus write-coil echo mismatch')

    def write_single(self, slave: int, address: int, value: int):
        data = (int(address).to_bytes(2, 'big')
                + (int(value) & 0xFFFF).to_bytes(2, 'big'))
        response = self._request(slave, 6, data, response_length=8)
        if response[2:6] != data:
            raise DriverError('Modbus write-register echo mismatch')

    def close(self):
        with self._instances_lock:
            if self._ref_count > 0:
                self._ref_count -= 1
            if self._ref_count > 0:
                return
            if self._serial and self._serial.is_open:
                self._serial.close()
            self._instances.pop(self._instance_key, None)
            self._initialized = False
