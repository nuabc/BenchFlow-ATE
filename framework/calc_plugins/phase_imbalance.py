# -*- coding: utf-8 -*-
"""phase_imbalance — 三相不平衡度（%）。

绑定示例：
    {"name": "phase_imbalance",
     "inputs": ["AI_CH0_I_U", "AI_CH0_I_V", "AI_CH0_I_W"],
     "outputs": ["CE_IMB_PCT"],
     "target": "channel"}

语义：(max − min) / max × 100（三相电流的常用不平衡度定义；
max ≤ 0 ⇒ 0.0，三相全零/无电流谈不上不平衡）。
任一相缺值/非数值 ⇒ None（缺相时不给"平衡"的假结论 —— 缺相等效于
不平衡，但那是**数据缺失**，由调用方按 None 处理）。
★ 通道名 u/v/w 只是插件侧占位，绑定到哪个物理相由 profile 决定（R4）。
"""
from __future__ import annotations

SPEC = {'name': 'phase_imbalance',
        'inputs': ['u', 'v', 'w'],
        'outputs': ['imbalance_pct'],
        'doc': '三相不平衡度% = (max-min)/max*100。缺任一相 ⇒ 无值。'}


def compute(inputs: dict) -> dict:
    vals = []
    for k in SPEC['inputs']:
        x = inputs.get(k)
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return {'imbalance_pct': None}
        vals.append(float(x))
    hi = max(vals)
    if hi <= 0:
        return {'imbalance_pct': 0.0}
    return {'imbalance_pct': (hi - min(vals)) / hi * 100.0}
