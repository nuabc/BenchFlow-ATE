# -*- coding: utf-8 -*-
"""ATS922 SpecialCalc 内置插件目录（WP8，照 标准试验台 SystemCalc 的插件式计算）。

标准试验台 侧的证据（1:1 对齐依据）：
- SystemCalc = 插件式计算：41 个 CSC 通用算法 VI（输出进**通道**）+ 25 个
  Special Calc VI（输出进**报表单元格**）+ 2 个 Graph VI；
- 运行时绑定 `ConfigSysCalcSetup.ini` 三字段：**VI Name / Inputs / Outputs**；
- 主引擎 VI 编译进 llb ⇒ 通用台架 等价物 = 框架内置计算引擎（`framework/calc.py`
  的 CalcEngine）+ 本目录的内置插件。

通用台架 等价机制：
- 每个插件是一个**纯函数** `compute(inputs: dict) -> dict` + 模块级声明
  `SPEC = {'name', 'inputs', 'outputs', 'doc'}`；
- 绑定表写在 profile 的 `calc_channels.json` 顶层 `plugins[]`（设备侧，R4），
  每条 = `{name, inputs, outputs, target}` —— 三字段照 ConfigSysCalcSetup.ini，
  外加**显式输出目标** `target: "channel" | "report_cell"`（CSC 进通道 /
  SpecialCalc 进报表单元格，双通路）；
- 引擎（`framework/calc.py`）负责把绑定表里的 inputs 从 values 里取值、
  组装 inputs dict、调用纯函数、把 outputs 按 target 写到 values（channel）
  或 `CalcEngine.report_cells`（report_cell）。

`inputs` dict 的契约（引擎 → 插件）：
- 声明的每个输入名 → 当前值（float；缺值/非数值 → None，插件自己决定给不给输出）；
- 上下文键（插件可用但**不能**写进绑定的 inputs 里）：
    `_now`        本拍时间戳（秒，float）
    `_dt`         距上一拍（秒，首拍 0.0）
    `_duration`   运行上下文 TestDurationTime（步/程序已运行秒数）
    `_prev_out`   本绑定上一拍的**首个**输出值（首拍 None；给需要保持状态的
                  纯函数用，如 hysteresis —— 状态由引擎按绑定保存，函数本身无状态）
    `_window_<输入名>`  该输入最近 `window_s` 秒的 (t, value) 样本列表
                        （引擎按绑定维护；给 minmax_over_time 用）

`compute` 返回 dict：键 = SPEC 声明的 outputs 名，值 = 数值；**算不出就给 None
（宁缺毋假 0）** —— 与公式引擎"缺引用不给值"同口径。

★★ 安全边界（本 WP 先锁内置，照 calc 宏"代换不回调"的同一纪律）★★
- 插件**只能**从本目录按下面的显式白名单加载；`name` 不在白名单 ⇒ 绑定
  加载期拒绝（fail-closed）。profile **不能**指定任意 .py 路径让框架执行 ——
  开那个口子等于把 calc 公式白名单的 7 种注入逃逸护栏全拆掉。
- 白名单是**显式清单**（`_BUILTIN_MODULES`），不是目录扫描：
  往目录里丢一个 .py 不会自动注册（防止"放进去就生效"）。
- 未来若要 profile 级插件（按设备目录加载），须另立评审（docs/15 WP8 遗留项）。
"""
from __future__ import annotations

import importlib

#: 内置插件白名单（**显式清单**，不是目录扫描）。
_BUILTIN_MODULES = (
    'average',            # 多输入算术平均
    'hysteresis',         # 回差（双限值）判定
    'countdown_timer',    # 倒计时
    'countup_timer',      # 正计时
    'minmax_over_time',   # 时间窗内极值
    'within_band',        # 区间判定
    'phase_imbalance',    # 三相不平衡度（%）
    'feedthrough',        # 直通（接线/占位）
)

_REGISTRY: dict | None = None


def _load() -> dict:
    """加载内置插件注册表（进程内一次性）。

    加载自检：每个模块必须声明 `SPEC`（name 与模块名一致）与 `compute` 纯函数，
    缺一个都算坏插件 ⇒ 直接抛错（内置插件是框架自带物，坏了就该在启动时炸，
    不是运行期静默不跑）。
    """
    global _REGISTRY
    if _REGISTRY is None:
        reg = {}
        for mod in _BUILTIN_MODULES:
            m = importlib.import_module(f'{__name__}.{mod}')
            spec = getattr(m, 'SPEC', None)
            fn = getattr(m, 'compute', None)
            if (not isinstance(spec, dict) or not callable(fn)
                    or spec.get('name') != mod
                    or not isinstance(spec.get('inputs'), list)
                    or not isinstance(spec.get('outputs'), list)):
                raise RuntimeError(f'内置插件 {mod} 声明不完整（SPEC/compute 缺失或名字不符）')
            reg[spec['name']] = {'spec': spec, 'fn': fn}
        _REGISTRY = reg
    return _REGISTRY


def builtin_names() -> list:
    """内置插件名（排序），用于坏绑定的报错提示与文档。"""
    return sorted(_load().keys())


def get(name: str):
    """按名取插件（`{'spec', 'fn'}`）；未知名返回 None（由调用方 fail-closed）。"""
    return _load().get(name)
