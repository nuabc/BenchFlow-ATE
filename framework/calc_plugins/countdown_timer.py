# -*- coding: utf-8 -*-
"""countdown_timer — 倒计时（照 标准试验台 常用 Special Calc 插件 Countdown Timer）。

绑定示例：
    {"name": "countdown_timer",
     "inputs": ["CE_CHARGE_T_S"],
     "outputs": ["CE_CHARGE_LEFT"],
     "target": "channel"}

语义：输出 = max(0, `value` - `_duration`)。
- `value` = 倒计时起点（秒），通常绑一个常量/计算通道（本步要求的时长）；
- `_duration` = 运行上下文 TestDurationTime（本步/程序已运行秒数，引擎注入）；
- 到点输出 0（**不出现负数**——界面/报表里负剩余时间读起来像故障）。
★ 计时基准是引擎的运行上下文，不是墙钟：步重跑/暂停续跑时与工序节拍一致。
"""
from __future__ import annotations

SPEC = {'name': 'countdown_timer',
        'inputs': ['value'],
        'outputs': ['remaining'],
        'doc': '倒计时：max(0, value - 已运行秒数)。value=起点秒数。'}


def compute(inputs: dict) -> dict:
    v = inputs.get('value')
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return {'remaining': None}
    dur = inputs.get('_duration')
    if not isinstance(dur, (int, float)):
        return {'remaining': None}
    return {'remaining': max(0.0, float(v) - float(dur))}
