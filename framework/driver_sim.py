# -*- coding: utf-8 -*-
"""ATS922 模拟驱动 —— **再导出层**（stub，请勿在此实现功能）

★ 本文件一度是 5 字节空壳（实测），但工程里仍可能存在 `framework.driver_sim` 的引用路径。
  空壳的危害：`import framework.driver_sim` **会成功**、却拿不到任何东西 ——
  这是最难查的一类"静默失效"（导入不报错，用的时候才 `AttributeError`）。
  这里改为**再导出**，让旧路径保持可用且行为一致。

★ 真正的实现只有一个地方：`framework/driver_base.py` 的 `SimulatedDriver`
  （与 `ModbusRTUDriver` 同文件、同接口）。
  **不要在这里另写一份模拟器** —— 两份实现必然漂移；
  而模拟器是"没有硬件时唯一的验证手段"，它一旦与真实驱动行为不一致，
  所有基于它的测试都会给出**假的信心**。
"""
from __future__ import annotations

from framework.driver_base import (          # noqa: F401
    SimulatedDriver as SimulatedDriver,
    DriverBase as DriverBase,
    DriverError as DriverError,
    DriverTimeout as DriverTimeout,
    DriverOffline as DriverOffline,
    create_driver as create_driver,
)

__all__ = ['SimulatedDriver', 'DriverBase', 'DriverError', 'DriverTimeout',
           'DriverOffline', 'create_driver']
