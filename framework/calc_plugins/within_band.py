# -*- coding: utf-8 -*-
"""within_band — 区间判定（值是否落在 [low, high] 内）。

绑定示例：
    {"name": "within_band",
     "inputs": ["AI_CH0_CELL_TEMP", "CE_T_LO", "CE_T_HI"],
     "outputs": ["CE_CH0_TEMP_OK"],
     "target": "channel"}

语义：low ≤ value ≤ high（**含边界**，与阈值判定口径一致）⇒ 1.0，否则 0.0；
任一输入缺值/非数值 ⇒ None（不给假判定）。
"""
from __future__ import annotations

SPEC = {'name': 'within_band',
        'inputs': ['value', 'low', 'high'],
        'outputs': ['in_band'],
        'doc': '区间判定：low<=value<=high ⇒ 1，否则 0。缺值 ⇒ 无值。'}


def compute(inputs: dict) -> dict:
    v, lo, hi = (inputs.get('value'), inputs.get('low'), inputs.get('high'))
    for x in (v, lo, hi):
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return {'in_band': None}
    v, lo, hi = float(v), float(lo), float(hi)
    if lo > hi:
        return {'in_band': None}        # 限值倒置：配置错误，不给假判定
    return {'in_band': 1.0 if lo <= v <= hi else 0.0}
