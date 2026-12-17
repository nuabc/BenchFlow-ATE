# -*- coding: utf-8 -*-
"""profile 侧 DUT 物理模型的驱动 hook（R4 通用机制）。

约定：
  profiles/<profile>/sim_model.py 存在且定义带 ``claimed()/on_write()/
  read_engineering()`` 的模型类 ⇒ `maybe_wrap` 把 simulated 驱动包成
  `SimModelAdapter`：
    · 模型**认领**的通道（AI/DI 读值）⇒ 读值走模型（物理状态机），
      按通道 scale/offset 反算回原始码值，驱动接口契约不变；
    · 写命令（AO/DO）⇒ 先透传原驱动（echo 回读等基类行为不变），
      再把**工程值**注入 ``model.on_write``（命令感知）；
    · 未认领通道 ⇒ 一律透传原驱动。
  不存在 ⇒ 原样返回，行为零变化。

★ 本 hook 只在 executor 被 `--sim-auto-ack` 门控调用（ExecConfig.sim_auto_ack）——
  无该开关时框架路径与既有行为逐字节一致（dev 零变化）。
★ 模型类按"接口发现"加载（找同时具备三个方法的类），不按类名 ——
  profile 侧想怎么命名都行。
"""
from __future__ import annotations

import importlib.util
import os


def _find_model_class(mod):
    for obj in vars(mod).values():
        if (isinstance(obj, type)
                and all(hasattr(obj, m) for m in
                        ('claimed', 'on_write', 'read_engineering'))):
            return obj
    return None


def maybe_wrap(driver, profile_dir: str):
    """profile_dir 下有 sim_model.py ⇒ 包装驱动；否则原样返回。"""
    if not profile_dir:
        return driver
    path = os.path.join(profile_dir, 'sim_model.py')
    if not os.path.isfile(path):
        return driver
    spec = importlib.util.spec_from_file_location(
        f'_sim_model_{os.path.basename(os.path.dirname(os.path.abspath(path)))}',
        path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cls = _find_model_class(mod)
    if cls is None:
        return driver
    model = cls()
    return SimModelAdapter(driver, model)


class SimModelAdapter:
    """组合式驱动包装：认领通道走模型，其余透传（接口与 DriverBase 对齐）。"""

    def __init__(self, inner, model):
        self._inner = inner
        self.sim_model = model
        self._claimed = set(model.claimed())
        #: 透传给上层的状态属性（与 SimulatedDriver 同名同语义）
        self.supports_batch_read = getattr(inner, 'supports_batch_read', False)

    # ---- 显式实现的驱动接口 ----
    def init(self, config: dict) -> None:
        self._inner.init(config)
        self.sim_model.init(config)

    def read_raw(self, ch):
        if getattr(ch, 'name', '') in self._claimed:
            eng = self.sim_model.read_engineering(ch)
            if eng is None:
                return self._inner.read_raw(ch)
            if ch.is_digital:
                return bool(eng)
            scale = getattr(ch, 'scale', None) or 1.0
            offset = getattr(ch, 'offset', 0.0) or 0.0
            return (eng - offset) / scale
        return self._inner.read_raw(ch)

    def read(self, ch):
        raw = self.read_raw(ch)
        if raw is None:
            return None
        if ch.is_digital:
            return bool(raw)
        return ch.raw_to_engineering(raw)

    def read_with_raw(self, ch):
        raw = self.read_raw(ch)
        if raw is None:
            return None, None
        return raw, (bool(raw) if ch.is_digital else ch.raw_to_engineering(raw))

    def read_batch(self, channels: list) -> dict:
        out = {}
        for ch in channels:
            try:
                out[ch.name] = self.read_with_raw(ch)
            except Exception:                     # noqa: BLE001 与基类口径一致
                out[ch.name] = (None, None)
        return out

    def write_raw(self, ch, value):
        self._inner.write_raw(ch, value)          # echo 回读等基类行为保留
        if ch.is_digital:
            eng = bool(value)
        else:
            scale = getattr(ch, 'scale', None) or 1.0
            offset = getattr(ch, 'offset', 0.0) or 0.0
            eng = value * scale + offset
        self.sim_model.on_write(ch, eng, ch.is_digital)

    def write(self, ch, value):
        if ch.is_digital:
            raw = 1 if value else 0
        else:
            raw = ch.engineering_to_raw(float(value))
        self.write_raw(ch, raw)

    def close(self) -> None:
        self._inner.close()

    def is_online(self) -> bool:
        return self._inner.is_online()

    def degraded_reason(self) -> str:
        return self._inner.degraded_reason()

    # ---- 运维/注入接口透传 ----
    def set_value(self, channel_name, value):
        return self._inner.set_value(channel_name, value)

    def set_offline(self):
        return self._inner.set_offline()

    def set_online(self):
        return self._inner.set_online()

    def inject_fault(self, channel_name, error):
        return self._inner.inject_fault(channel_name, error)

    def clear_fault(self, channel_name):
        return self._inner.clear_fault(channel_name)
