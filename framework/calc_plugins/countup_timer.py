# -*- coding: utf-8 -*-
"""countup_timer — 正计时（照 标准试验台 常用 Special Calc 插件 Count Up Timer）。

绑定示例：
    {"name": "countup_timer",
     "inputs": ["CE_T0_OFFSET"],
     "outputs": ["CE_ELAPSED"],
     "target": "channel"}

语义：输出 = max(0, `_duration` - `value`)。
- `value` = 起点偏移（秒），绑 0（或常量通道 0）即"从本步/程序开始正计时"；
  绑一个正数 t0 即"从 t0 秒之后开始计"（对应 标准试验台 里给定时器设起点的用法）；
- `_duration` = 运行上下文 TestDurationTime（引擎注入）。
★ 与 countdown_timer 共享同一计时基准（运行上下文，不是墙钟）。
"""
from __future__ import annotations

SPEC = {'name': 'countup_timer',
        'inputs': ['value'],
        'outputs': ['elapsed'],
        'doc': '正计时：max(0, 已运行秒数 - value)。value=起点偏移秒数（0=从开始计）。'}


def compute(inputs: dict) -> dict:
    v = inputs.get('value')
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        v = 0.0
    dur = inputs.get('_duration')
    if not isinstance(dur, (int, float)):
        return {'elapsed': None}
    return {'elapsed': max(0.0, float(dur) - float(v))}
