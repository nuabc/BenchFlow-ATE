# -*- coding: utf-8 -*-
"""hysteresis — 回差（双限值）判定，防阈值附近抖动误判。

绑定示例：
    {"name": "hysteresis",
     "inputs": ["AI_CH0_CELL_VOLT", "CE_HI", "CE_LO"],
     "outputs": ["CE_CH0_VH_OK"],
     "target": "channel"}

语义（通用台架 自定义，标准试验台 侧对应"回差判定"类 VI）：
- `value >= high` ⇒ 输出 1；
- `value <  low`  ⇒ 输出 0；
- 两者之间 ⇒ **保持上一拍状态**（回差带内不翻跳）。
- 首拍（`_prev_out` 为 None）：按当前值直接判（>=high ⇒ 1，否则 0）。
- `high < low`（限值倒置）⇒ 输出 None（不给假判定，配置错误应被看见）。
★ 纯函数：保持状态由引擎按绑定保存的 `_prev_out` 提供，函数本身无状态。
"""
from __future__ import annotations

SPEC = {'name': 'hysteresis',
        'inputs': ['value', 'high', 'low'],
        'outputs': ['state'],
        'doc': '回差判定：>=high ⇒ 1；<low ⇒ 0；带内保持上一拍。限值倒置 ⇒ 无值。'}


def compute(inputs: dict) -> dict:
    v, h, l = (inputs.get('value'), inputs.get('high'), inputs.get('low'))
    for x in (v, h, l):
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return {'state': None}
    v, h, l = float(v), float(h), float(l)
    if h < l:
        return {'state': None}
    prev = inputs.get('_prev_out')
    if v >= h:
        return {'state': 1.0}
    if v < l:
        return {'state': 0.0}
    if prev is None:
        return {'state': 0.0}
    return {'state': float(prev)}
