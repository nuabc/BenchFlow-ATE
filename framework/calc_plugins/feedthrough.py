# -*- coding: utf-8 -*-
"""feedthrough — 直通（输入原样输出）。

用途：
- 把采集/计算通道的值**按输出名复制一份**进目标通路（channel 或 report_cell），
  等价 标准试验台 里"把某个量接到报表单元格/另一通道名"的接线动作；
- 作为其它插件/公式的占位输入（绑定表里需要一个"存在但什么都不算"的节点时）。

语义：输出 = 输入（缺值 ⇒ None，不造 0）。
"""
from __future__ import annotations

SPEC = {'name': 'feedthrough',
        'inputs': ['value'],
        'outputs': ['value'],
        'doc': '直通：输出=输入。缺值 ⇒ 无值（不造 0）。'}


def compute(inputs: dict) -> dict:
    v = inputs.get('value')
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return {'value': None}
    return {'value': float(v)}
