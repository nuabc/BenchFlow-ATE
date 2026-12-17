# -*- coding: utf-8 -*-
"""average — 多输入算术平均（照 标准试验台 常用 CSC 插件 Average）。

绑定示例（calc_channels.json 的 plugins[]）：
    {"name": "average",
     "inputs": ["AI_CH0_CELL_VOLT", "AI_CH0_CHARGE_CURR"],
     "outputs": ["CE_CH0_AVG2"],
     "target": "channel"}

语义：对绑定的输入取算术平均；缺值（None）的输入**不计入**分母；
全部缺值 ⇒ 输出 None（不给假 0）。
"""
from __future__ import annotations

SPEC = {'name': 'average',
        'inputs': ['a', 'b'],
        'outputs': ['avg'],
        'doc': '多输入算术平均（本插件绑定 2 个输入）。缺值不计入；全缺 ⇒ 无值。'}


def compute(inputs: dict) -> dict:
    vals = []
    for k in SPEC['inputs']:
        v = inputs.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        vals.append(float(v))
    if not vals:
        return {'avg': None}
    return {'avg': sum(vals) / len(vals)}
