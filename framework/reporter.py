# -*- coding: utf-8 -*-
"""ATS922 报告生成器 —— **再导出层**（stub，请勿在此实现功能）

★ 本文件一度是 5 字节空壳（实测）。与 `driver_sim.py` 同样处理：改为再导出，
  免得旧引用路径"导入成功但什么都取不到"。

★ 真正的实现只有一个地方：`framework/recorder.py` 的 `Reporter`
  （Jinja2 HTML → 浏览器打印成 PDF，不走 Office COM）。
  记录器与报告器放同一文件是有意的：两者共用同一份"列结构"知识，
  分开写必然出现"记录 CSV 加了一列、报告模板没跟上"。
"""
from __future__ import annotations

from framework.recorder import (              # noqa: F401
    Reporter as Reporter,
    Recorder as Recorder,
)

__all__ = ['Reporter', 'Recorder']
