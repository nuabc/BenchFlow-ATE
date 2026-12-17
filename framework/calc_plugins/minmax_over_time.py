# -*- coding: utf-8 -*-
"""minmax_over_time — 时间窗内极值（照 标准试验台 常用插件 MinMaxValue over Time）。

绑定示例：
    {"name": "minmax_over_time",
     "inputs": ["AI_CH0_CELL_VOLT", "CE_WIN_S"],
     "outputs": ["CE_CH0_V_MAX", "CE_CH0_V_MIN"],
     "target": "channel",
     "window_s": 60}

语义：
- 输入 1 = 被观察的通道；输入 2 = 窗口长度（秒），绑定为常量/计算通道；
  输入 2 缺值/非数值 ⇒ 引擎回退到绑定上的 `window_s` 字段（缺省 60 秒）；
- 输出 = 窗口内样本的 max / min（**两个**输出，按序对应 outputs）；
- 窗口内没有样本 ⇒ 两个都 None（不给假 0）。
★ 样本由引擎按绑定维护（`_window_value` 键），插件本身是纯函数。
"""
from __future__ import annotations

SPEC = {'name': 'minmax_over_time',
        'inputs': ['value', 'window_s'],
        'outputs': ['vmax', 'vmin'],
        'doc': '时间窗内极值：outputs=[max, min]。窗口内无样本 ⇒ 无值。'}


def compute(inputs: dict) -> dict:
    samples = inputs.get('_window_value')
    if not samples:
        return {'vmax': None, 'vmin': None}
    vals = [v for _t, v in samples if not isinstance(v, bool) and isinstance(v, (int, float))]
    if not vals:
        return {'vmax': None, 'vmin': None}
    return {'vmax': float(max(vals)), 'vmin': float(min(vals))}
