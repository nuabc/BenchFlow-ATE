# -*- coding: utf-8 -*-
"""ATS922 计算引擎 — 公式外置 + 白名单 + 自定义函数

照 标准试验台 的 CalcChannels.calc 设计：
- 公式写在配置里（calc_channels.json），不写进代码
- 函数白名单（只能用列出的）
- 自定义函数暴露"运行上下文"（本步已运行多久、已稳定多久）
- 支持跨通道引用、累积量（积分）、时间窗口
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import time
from collections import deque
from typing import Optional

# --- 数学函数白名单（照 标准试验台 的 CalcChannelFunctions.ini） ---
MATH_FUNCS = {
    'abs': abs, 'sqrt': math.sqrt, 'ln': math.log, 'log': math.log10,
    'ceil': math.ceil, 'floor': math.floor, 'min': min, 'max': max,
    'sin': math.sin, 'cos': math.cos, 'tan': math.tan,
    'round': round, 'pow': pow,
}
CONSTANTS = {'pi': math.pi, 'e': math.e}

#: 自定义函数（跨层接口，照 标准试验台 的 Custom 白名单）
#:   SystemCalc / ParamNominal / Output / TestDurationTime / TestStabilityTime / Now
CUSTOM_FUNCS = ('TestDurationTime', 'TestStabilityTime', 'StepTime', 'DurationTime',
                'Now', 'Output', 'ParamNominal', 'PrevValue', 'Integral', 'Delta')

#: 白名单总集（用于加载时校验公式合法性）
#: ★★ 第 29 轮（C2：消除 R4 违反）：**设备自定义函数的扩展点 —— 宏**。
#:   ★ 原状：`_translate()` 里逐个 `_replace_custom(...)` 硬编码，函数清单 `CUSTOM_FUNCS`
#:     也写死在本模块 ⇒ **设备特有的派生量必须改 framework/** —— 直接违反 R4
#:     （"设备差异全部走 profiles\ 配置，不为单设备修改通用 framework"）。
#:   ★ 修法：允许档案用 `calc_funcs.json` 声明**宏**：
#:       {"MACRO_NAME": {"params": ["x"], "expr": "max($x * 2, 0)"}}
#:     宏在**代入参数后复用现有白名单管线**求值 ⇒ 设备不必改框架代码。
#:   ★ 为什么是"宏"而不是"可插拔 Python 回调"：回调等于让配置文件**执行代码**。
#:     本模块对公式注入做过 7 种逃逸实测，开这个口子等于把那些护栏全拆掉。
#:     宏只做**代换 + 复用白名单**：能力够用，攻击面为零。
#:   ★ 参数写法是 `$名字`（带 `$` 前缀）—— 避免与通道名混淆。
#:   ★ 还开着的边界：需要**新的运行上下文**（框架目前没暴露的量）仍要动框架 ——
#:     那不是 R4 违反，那是"新增框架能力"。
MACRO_MAX_PASSES = 6

ALLOWED_NAMES = set(MATH_FUNCS) | set(CONSTANTS) | set(CUSTOM_FUNCS)
#: ★ 函数名匹配不区分大小写。
#:   原因：profile 里的公式写的是 `INTEGRAL(...)`（照 标准试验台 全大写习惯），
#:   而 Python 侧函数名是 `Integral` —— 只做大小写敏感匹配的话，
#:   公式会被当成"引用了不存在的通道"，静默算不出值（P7 显示"无计算通道数据"）。
ALLOWED_UPPER = {n.upper() for n in ALLOWED_NAMES}
ALLOWED_OPS = set('+-*/()^,. \t0123456789')

_TOKEN_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


class CalcError(Exception):
    pass


def _load_plugin_bindings(raw, sub) -> tuple:
    """解析 `calc_channels.json` 顶层的 `plugins[]` 绑定表（WP8）。

    每条绑定 = `{name, inputs, outputs, target}`（三字段照 标准试验台 的
    ConfigSysCalcSetup.ini：VI Name/Inputs/Outputs；`target` 是本框架加显式
    输出目标：`"channel"` = CSC 进计算通道 / `"report_cell"` = SpecialCalc 进
    报表单元格，缺省 `"channel"`）。另可选：`window_s`（minmax 窗口回退值）、
    `unit`、`description`、`enabled`（false = 保留声明不装载，同 channels）。

    ★ **fail-closed（照 procedure_yaml 风格）**：任何一条不过 ⇒ 一次性列出
      全部问题、由调用方拒绝加载 —— 不静默跳过坏绑定（插件是新的计算通路，
      配置错了静默不跑 = 报表里少个数还查不到原因）。

    :param sub: `{n}` 占位替换函数（与 channels 同一套每通道替换）。
    :returns: (bindings, problems) —— problems 非空时 bindings 不可用。
    """
    from framework import calc_plugins
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ['plugins 必须是数组（每条 {name, inputs, outputs, target}）']
    out, problems, seen_outputs = [], [], set()
    for i, item in enumerate(raw):
        tag = f'plugins[{i}]'
        if not isinstance(item, dict):
            problems.append(f'{tag}: 必须是对象')
            continue
        if item.get('enabled', True) is False:
            continue
        name = str(item.get('name') or '').strip()
        if not name:
            problems.append(f'{tag}: 缺 name')
            continue
        reg = calc_plugins.get(name)
        if reg is None:
            # ★ 只认内置白名单；profile 不允许指定 .py 路径（防任意代码执行）。
            problems.append(
                f'{tag}: 未知插件 {name!r}（只允许内置白名单：'
                f'{", ".join(calc_plugins.builtin_names())}；不支持 profile 级 .py）')
            continue
        spec = reg['spec']
        ins = item.get('inputs')
        outs = item.get('outputs')
        target = str(item.get('target') or 'channel').strip().lower()
        entry_bad = []
        if (not isinstance(ins, list) or not ins
                or not all(isinstance(x, str) and x.strip() for x in ins)):
            entry_bad.append('inputs 必须是非空字符串数组')
        if (not isinstance(outs, list) or not outs
                or not all(isinstance(x, str) and x.strip() for x in outs)):
            entry_bad.append('outputs 必须是非空字符串数组')
        if target not in ('channel', 'report_cell'):
            entry_bad.append(f'target 必须是 "channel" 或 "report_cell"（现 {target!r}）')
        if entry_bad:
            problems.extend(f'{tag}({name}): {b}' for b in entry_bad)
            continue
        ins = [sub(str(x).strip()) for x in ins]
        outs = [sub(str(x).strip()) for x in outs]
        if len(ins) != len(spec['inputs']):
            problems.append(f'{tag}({name}): inputs 要 {len(spec["inputs"])} 个'
                            f'（占位 {spec["inputs"]}），给了 {len(ins)} 个')
            continue
        if len(outs) != len(spec['outputs']):
            problems.append(f'{tag}({name}): outputs 要 {len(spec["outputs"])} 个'
                            f'（占位 {spec["outputs"]}），给了 {len(outs)} 个')
            continue
        dup = [o for o in outs if o in seen_outputs]
        if dup:
            problems.append(f'{tag}({name}): 输出 {dup} 与其他绑定重复（一个名字两个来源 ⇒ 值不可信）')
            continue
        seen_outputs.update(outs)
        out.append({'name': name, 'inputs': ins, 'outputs': outs, 'target': target,
                    'spec': spec, 'fn': reg['fn'],
                    'window_s': float(item.get('window_s', 60) or 60),
                    'unit': str(item.get('unit', '')),
                    'description': str(item.get('description', ''))})
    return out, problems


class CalcChannel:
    """一个计算通道的声明（照 标准试验台 的 CalcChannels 条目）"""

    def __init__(self, name, formula, unit='', precision=2,
                 low_range=0.0, high_range=0.0, description=''):
        self.name = name
        self.formula = formula
        self.unit = unit
        self.precision = precision
        self.low_range = low_range
        self.high_range = high_range
        self.description = description

    def referenced_channels(self) -> set:
        """从公式里抽出引用的通道名（排除函数与常量，函数名不区分大小写）"""
        out = set()
        for m in _TOKEN_RE.finditer(self.formula):
            t = m.group(0)
            if t.upper() in ALLOWED_UPPER:
                continue
            out.add(t)
        return out

    def validate(self, known_names=None) -> list:
        """返回问题列表（空 = 合法）

        三条规则（"公式即数据、白名单即边界"）：
          ① **调用位置**的标识符（`foo(` 形状）必须在函数白名单内。
             通道名是**数据**不是**函数**，永远不该出现在被调用位置 ——
             这一条是防 `os.system(...)` / `malicious_import()` 这类注入的关键，
             光校验"名字形状合法"是拦不住的。
          ② 其余标识符是**通道引用**，形状合法即可；若给了 known_names，
             还要求它真实存在（用于查拼写错误 / 悬空引用）。
          ③ 括号配平 + 字符集限定。

        known_names: 已知通道名全集（外部通道 + 其他计算通道），可选。
        """
        problems = []
        f = self.formula
        for m in _TOKEN_RE.finditer(f):
            t = m.group(0)
            if re.match(r'\s*\(', f[m.end():]):
                # 调用位置（函数名不区分大小写；含空格如 `foo (` 也按调用拦截）
                if t.upper() not in ALLOWED_UPPER:
                    problems.append(f'非法函数调用: {t}()（不在白名单）')
                continue
            if t.upper() in ALLOWED_UPPER:
                continue
            # 通道引用位置
            if known_names is not None and t not in known_names:
                problems.append(f'未定义通道: {t}')
        # 括号配平
        if f.count('(') != f.count(')'):
            problems.append('括号不配平')
        # 字符集
        for ch in f:
            if ch in ALLOWED_OPS or ch in ALLOWED_NAMES:
                continue
            if re.match(r'[A-Za-z0-9_]', ch):
                continue
            problems.append(f'非法字符: {ch!r}')
            break
        return problems


class CalcEngine:
    """计算引擎：加载配置 → 按依赖顺序求值。

    用法：
        eng = CalcEngine.from_file('profiles/.../calc_channels.json')
        vals = eng.evaluate(values, ctx={'duration': 12.0, 'stability': 3.0})
    """

    def __init__(self, channels: list[CalcChannel]):
        self.channels = channels
        self._order = self._topo_sort()
        self._integral_acc: dict[str, float] = {}      # 积分累加器
        self._prev: dict[str, float] = {}              # 上一拍的值
        self._last_t: Optional[float] = None
        self._history: dict[str, deque] = {}
        #: ★★ C2：档案声明的**宏**（设备自定义函数）—— `{小写名: {name, params, expr}}`
        self.macros: dict[str, dict] = {}
        # ---------- ★★ WP8：SpecialCalc 插件（内置目录 + 档案绑定表，双通路） ----------
        self.plugins: list[dict] = []          # 绑定表（from_file 装载）
        self._plugin_prev: dict[int, float] = {}        # 按绑定序号的上一拍输出（hysteresis 用）
        self._plugin_window: dict[tuple, deque] = {}    # (绑定序号, 输入名) → (t, v) 样本
        self._report_cells: dict[str, float] = {}       # target=report_cell 的输出（报表单元格通路）
        self.plugin_errors: list[dict] = []             # 运行期出错留痕（不静默）

    # ---------- 加载 ----------
    @classmethod
    def from_file(cls, path: str, n: Optional[int] = None,
                  funcs_path: str = None) -> 'CalcEngine':
        """加载计算通道配置。

        n = 通道号。配置里的 `{n}` 会替换成它（照 标准试验台 的 `CE_{n}_xxx` 写法）。
        ★ 必须是"每通道一个引擎"：一个 Executor 管一个通道，calc 通道也是通道级的
          （CE_CH0_CAPACITY_MAH 只属于 CH0）。不传 n 时 `{n}` 原样保留，
          数学上算不出来（值为 None），但至少 load 不报错。
        """
        with io.open(path, encoding='utf-8') as f:
            data = json.load(f)
        sub = (lambda s: s.replace('{n}', str(n))) if n is not None else (lambda s: s)
        chs = []
        for item in data.get('channels', []):
            # ★ 显式停用（`enabled: false`）的计算通道**保留声明但不参与计算**。
            #   为什么需要这个开关（真实缺口）：温升公式引用 `AI_CH{n}_AMBIENT_TEMP`，
            #   而该通道在本设备通道表里没有可证实的寄存器映射 ⇒ 这条计算通道
            #   **永远算不出值**（引擎对缺失引用是静默跳过的）。删掉它等于把
            #   "现场日后闭环再启用"的意图也删了；留在启用状态则永远空转，
            #   还会让档案校验一直报"悬空引用"。停用是第三条路：声明留着、不空转。
            if item.get('enabled', True) is False:
                continue
            ch = CalcChannel(
                name=sub(item['name']),
                formula=sub(item.get('formula', '')),
                unit=item.get('unit', ''),
                precision=int(item.get('precision', 2)),
                low_range=float(item.get('low_range', 0) or 0),
                high_range=float(item.get('high_range', 0) or 0),
                description=sub(item.get('description', '')),
            )
            chs.append(ch)
        eng = cls(chs)
        # ★★ C2：档案声明的宏（可选文件）。读不到/格式不对 ⇒ 不加载（但要说出来）
        if funcs_path and os.path.isfile(str(funcs_path)):
            try:
                with io.open(funcs_path, encoding='utf-8') as f:
                    eng.load_macros(json.load(f) or {})
            except Exception as e:                            # noqa: BLE001
                import sys as _sys
                print(f'[警告] calc_funcs.json 加载失败（宏未启用）：{funcs_path} -> {e}',
                      file=_sys.stderr)
        eng.validate_macros()
        # ★★ WP8：插件绑定表（`plugins[]`）。坏绑定 **fail-closed**（照
        #   procedure_yaml 风格：一次性列出全部问题、拒绝加载，不静默降级）——
        #   抛 CalcError，执行器构造/档案校验处可见 ⇒ 不会带着半套插件跑。
        plugins, pproblems = _load_plugin_bindings(data.get('plugins'), sub)
        if pproblems:
            raise CalcError('plugins 绑定失败（fail-closed，共 %d 项）：\n  - %s'
                            % (len(pproblems), '\n  - '.join(pproblems)))
        eng.plugins = plugins
        return eng

    # ---------- 拓扑排序（照 标准试验台 的依赖深度只有 2 层） ----------
    def _topo_sort(self) -> list[CalcChannel]:
        by_name = {c.name: c for c in self.channels}
        order, done = [], set()
        # 先放不依赖其他计算通道的
        remaining = list(self.channels)
        for _ in range(len(remaining) + 1):
            progress = False
            for c in list(remaining):
                deps = {d for d in c.referenced_channels() if d in by_name}
                if deps <= done:
                    order.append(c)
                    done.add(c.name)
                    remaining.remove(c)
                    progress = True
            if not remaining or not progress:
                break
        # 剩下的（有环或自引用）按原序追加，运行时会报错
        order.extend(remaining)
        return order

    # ---------- 宏（C2：设备自定义函数，档案可声明） ----------
    def load_macros(self, data: dict):
        """从 `calc_funcs.json` 的载荷里装载宏。

        接受两种形状（宽进）：
          {"NAME": "expr 用 $x"}                        —— 参数从 expr 里的 `$名` 自动推断
          {"NAME": {"params": ["x"], "expr": "...$x..."}}
        ★ `macros: {...}` 外层包裹也认。
        """
        raw = data.get('macros') if isinstance(data, dict) and 'macros' in data else data
        if not isinstance(raw, dict):
            return
        for name, spec in raw.items():
            nm = str(name or '').strip()
            if not nm:
                continue
            if isinstance(spec, str):
                expr, params = spec, []
            elif isinstance(spec, dict):
                expr = str(spec.get('expr') or '')
                params = [str(x) for x in (spec.get('params') or [])]
            else:
                continue
            if not params:
                params = sorted(set(re.findall(r'\$(\w+)', expr)))
            self.macros[nm.lower()] = {'name': nm, 'params': params, 'expr': expr}

    def validate_macros(self) -> list:
        """校验宏：只许用白名单内的名字 + 不许自引用/环。返回问题清单（空=通过）。"""
        bad = []
        bad_names = set()
        names = set(self.macros)
        for low, m in list(self.macros.items()):
            toks = _TOKEN_RE.findall(m['expr'])
            allowed = set(ALLOWED_UPPER) | {p.upper() for p in m['params']} | {n.upper() for n in names}
            for t in toks:
                if t.upper() not in allowed:
                    bad.append(f"宏 {m['name']} 引用了白名单外的名字 {t}")
                    bad_names.add(m['name'])
            # 自引用/环：展开一次看名字是否还在
            if m['name'].lower() in {n.lower() for n in names}:
                if m['name'].lower() in m['expr'].lower():
                    bad.append(f"宏 {m['name']} 自引用（会无限展开）")
                    bad_names.add(m['name'])
        if bad:
            # 有问题的宏**不装载**，避免运行期才炸
            # ★ 2026-11-10 Gemini 体检：按**精确宏名**删 —— 原先用"宏名是坏消息
            #   子串"匹配，宏 V 会因坏宏 V2 的消息里含 "V" 被**误杀**。
            for low, m in list(self.macros.items()):
                if m['name'] in bad_names:
                    del self.macros[low]
        return bad

    def _expand_macros(self, expr: str) -> str:
        """把宏调用**代换**成它的表达式（代入实参）。★ 有上限，防环/防爆。"""
        if not self.macros:
            return expr
        for _ in range(MACRO_MAX_PASSES):
            hit = False
            for low, m in list(self.macros.items()):
                pat = re.compile(re.escape(m['name']) + r'\s*\(', re.IGNORECASE)
                mm = pat.search(expr)
                if not mm:
                    continue
                i, j = mm.start(), mm.end() - 1
                depth, k = 0, j
                while k < len(expr):
                    if expr[k] == '(':
                        depth += 1
                    elif expr[k] == ')':
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                if depth != 0:
                    continue
                args = [a.strip() for a in self._split_args(expr[j + 1:k])]
                body = m['expr']
                for idx, pname in enumerate(m['params']):
                    body = re.sub(r'\$' + re.escape(pname) + r'\b',
                                  '(' + (args[idx] if idx < len(args) else '0') + ')', body)
                expr = expr[:i] + '(' + body + ')' + expr[k + 1:]
                hit = True
            if not hit:
                break
        return expr

    # ---------- 求值 ----------
    def evaluate(self, values: dict, ctx: dict = None) -> dict:
        """values = {通道名: 数值}（就地更新，加入计算通道的结果）"""
        ctx = ctx or {}
        now = ctx.get('now', time.time())
        dt = 0.0 if self._last_t is None else max(0.0, now - self._last_t)
        self._last_t = now
        out = {}
        for ch in self._order:
            try:
                v = self._eval_one(ch, values, ctx, dt)
            except Exception:
                v = None
            if v is not None:
                values[ch.name] = v
                out[ch.name] = v
                self._prev[ch.name] = v
                self._history.setdefault(ch.name, deque(maxlen=7200)).append((now, v))
        # ★★ WP8：插件（SpecialCalc）在**公式通道之后**跑 ⇒ 插件可以消费公式
        #   通道的本拍结果；channel 目标的输出写回 values（下一拍公式可引用），
        #   report_cell 目标只进 `report_cells`（报表单元格通路，不混进采集值）。
        for _i, pb in enumerate(self.plugins):
            self._run_plugin(_i, pb, values, ctx, now, dt, out)
        return out

    def _run_plugin(self, idx: int, pb: dict, values: dict, ctx: dict,
                    now: float, dt: float, out: dict):
        """跑一条插件绑定：组装 inputs → 调纯函数 → 按 target 写输出。

        ★ 运行期出错（插件函数抛异常/返回形状不对）⇒ **本拍不给值 + 留痕**
          （`plugin_errors`），不炸掉整个引擎 —— 与公式引擎"缺引用不给值"
          同口径；配置期的错（坏绑定）则在 from_file 就 fail-closed，两码事。
        """
        # ★ 按**位置**把绑定的通道名映射到插件声明的占位名（SPEC['inputs']）：
        #   插件代码只认自己的占位名（'value'/'a','b'…），绑到哪个物理通道
        #   是档案的事（R4：设备差异在 profile）。
        ins = {}
        for bound_name, ph in zip(pb['inputs'], pb['spec']['inputs']):
            v = values.get(bound_name)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                ins[ph] = None
            else:
                ins[ph] = float(v)
        ins['_now'] = now
        ins['_dt'] = dt
        ins['_duration'] = float(ctx.get('duration', 0.0) or 0.0)
        ins['_prev_out'] = self._plugin_prev.get(idx)
        # 时间窗样本（minmax_over_time 用）：按 (绑定, 占位名) 维护，窗口长度
        # 优先取声明的 `window_s` 输入值，回退绑定的 window_s 字段。
        win_s = ins.get('window_s')
        if isinstance(win_s, bool) or not isinstance(win_s, (int, float)):
            win_s = pb.get('window_s', 60.0)
        win_s = max(1.0, float(win_s))
        for bound_name, ph in zip(pb['inputs'], pb['spec']['inputs']):
            key = (idx, ph)
            dq = self._plugin_window.setdefault(key, deque(maxlen=7200))
            if ins.get(ph) is not None:
                dq.append((now, float(ins[ph])))
            while dq and (now - dq[0][0]) > win_s:
                dq.popleft()
            ins['_window_' + ph] = list(dq)
        try:
            res = pb['fn'](ins)
        except Exception as exc:                                 # noqa: BLE001
            self.plugin_errors.append({'name': pb['name'], 'error': str(exc)[:120]})
            return
        if not isinstance(res, dict):
            self.plugin_errors.append(
                {'name': pb['name'], 'error': '插件返回值不是 dict'})
            return
        got_first = None
        for spec_out, bound_out in zip(pb['spec']['outputs'], pb['outputs']):
            v = res.get(spec_out)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                v = None
            else:
                v = float(v)
            if got_first is None:
                got_first = v
            if v is None:
                continue                              # 宁缺毋假 0
            if pb['target'] == 'channel':
                values[bound_out] = v
                out[bound_out] = v
            else:                                      # report_cell
                self._report_cells[bound_out] = v
        self._plugin_prev[idx] = got_first

    def _eval_one(self, ch: CalcChannel, values: dict, ctx: dict, dt: float):
        expr = self._translate(ch, values, ctx, dt)
        scope = dict(MATH_FUNCS)
        scope.update(CONSTANTS)
        try:
            # 只允许白名单内的名字进入 scope —— 未定义名字会抛 NameError
            return float(eval(expr, {'__builtins__': {}}, scope))
        except NameError:
            return None
        except ZeroDivisionError:
            return None

    def _translate(self, ch: CalcChannel, values: dict, ctx: dict, dt: float) -> str:
        """把自定义函数翻译成可求值的表达式。"""
        # ★★ C2：**先展开档案声明的宏**（设备不必改框架代码）
        expr = self._expand_macros(ch.formula)
        # ★★ 2026-10-08 修（Gemini 全项目扫描 + 回代码验真）：把 `^` 规范化成 Python 的 `**`。
        #   ★ 缺陷：`ALLOWED_OPS` **允许 `^`**（第 41 行），但 Python 里 `^` 是**按位异或**，
        #     不是乘方 ⇒ 工程/Excel 习惯写的 `a^2` 到这里会：
        #       · 浮点数：`TypeError`（float 不支持异或）—— 而 `_eval_one` 的兜底是
        #         `except Exception: return None` ⇒ **静默算不出值**，P7 只显示"无计算通道数据"；
        #       · 整数：**按位异或出一个物理上毫无意义的数** —— 这更危险，
        #         因为它**看起来是个正常数字**（同"地址算错但界面正常"那一类）。
        #   ★ 为什么在 `_translate` 里做（而不是在 `validate` 里禁掉 `^`）：
        #     `^` 是工程写法的**常规表达**（Excel/多数上位机都用它表示乘方），
        #     禁掉会把**能写的公式判成非法**；翻译成 `**` 才既符合直觉又算得对。
        #   ★ 只在"两侧是数值/表达式"时替换：`^` 在公式里没有别的合法含义
        #     （白名单里也没有位运算符的用途），故**全局替换**是安全的。
        expr = expr.replace('^', '**')

        # --- 自定义函数（逐个替换，参数用括号平衡抓取） ---
        expr = self._replace_custom(expr, 'Integral', lambda args: self._do_integral(ch, args, values, dt))
        expr = self._replace_custom(expr, 'PrevValue', lambda args: self._do_prev(args, values))
        expr = self._replace_custom(expr, 'Delta', lambda args: self._do_delta(args, values))
        expr = self._replace_custom(expr, 'Output', lambda args: self._do_value(args, values))
        expr = self._replace_custom(expr, 'ParamNominal', lambda args: self._do_param_nominal(args, ctx))

        # --- 运行上下文（照 标准试验台 的 TestDurationTime / TestStabilityTime） ---
        expr = expr.replace('TestDurationTime', str(float(ctx.get('duration', 0.0))))
        expr = expr.replace('TestStabilityTime', str(float(ctx.get('stability', 0.0))))
        expr = expr.replace('StepTime', str(float(ctx.get('step_time', 0.0))))
        expr = expr.replace('Now', str(float(ctx.get('now', time.time()))))

        # --- 通道名替换为值（按词边界替换，避免子串污染；跳过 None/非数值如 *_WRITE_ERR） ---
        for name in sorted(values.keys(), key=len, reverse=True):
            if name not in expr:
                continue
            v = values[name]
            if v is None:
                continue
            if isinstance(v, bool):
                fv = 1.0 if v else 0.0
            elif isinstance(v, (int, float)):
                fv = float(v)
            else:
                continue
            expr = re.sub(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])',
                          f'({fv})', expr)
        return expr

    def _replace_custom(self, expr: str, fname: str, fn) -> str:
        """把 `fn(` 形式的调用替换为求值结果。支持嵌套。

        ★ 函数名**不区分大小写**：profile 里写的是 `INTEGRAL(...)`，
          Python 侧是 `Integral` —— 只按原样 `find` 会一个都匹配不到，
          结果异常被吞掉、公式静默算不出值。
        """
        pat = re.compile(re.escape(fname) + r'\s*\(', re.IGNORECASE)
        while True:
            m = pat.search(expr)
            if not m:
                return expr
            i = m.start()
            j = m.end() - 1                 # j 指向 '('
            depth, k = 0, j
            while k < len(expr):
                if expr[k] == '(':
                    depth += 1
                elif expr[k] == ')':
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            if depth != 0:
                return expr
            inner = expr[j + 1:k]
            args = [a.strip() for a in self._split_args(inner)]
            try:
                val = fn(args)
            except Exception:
                val = None
            expr = expr[:i] + (str(val) if val is not None else '0.0') + expr[k + 1:]

    @staticmethod
    def _split_args(s: str) -> list:
        out, depth, cur = [], 0, ''
        for c in s:
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
            if c == ',' and depth == 0:
                out.append(cur); cur = ''
            else:
                cur += c
        if cur.strip():
            out.append(cur)
        return out

    def _eval_arg_expr(self, expr: str, values: dict):
        """把自定义函数的参数当**表达式**求值（可以是通道名，也可以是子表达式）。

        ★ 为什么不能只按通道名查表：`Integral(AI_CH0_CELL_VOLT * AI_CH0_DISCHARGE_CURR, ...)`
          （功率对时间积分 = 能量）这种写法参数是一整个乘积式子，
          `values.get('AI_CH0_CELL_VOLT * AI_CH0_DISCHARGE_CURR')` 永远取不到 → 恒为 0。
        """
        e = expr
        for name in sorted(values.keys(), key=len, reverse=True):
            if name not in e:
                continue
            v = values[name]
            if v is None:
                continue
            if isinstance(v, bool):
                fv = 1.0 if v else 0.0
            elif isinstance(v, (int, float)):
                fv = float(v)
            else:
                continue
            e = re.sub(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])',
                       f'({fv})', e)
        scope = dict(MATH_FUNCS)
        scope.update(CONSTANTS)
        try:
            return float(eval(e, {'__builtins__': {}}, scope))
        except Exception:
            return None

    def _do_integral(self, ch, args, values, dt):
        """Integral(表达式[, DurationTime]) → 梯形法累积。第二个参数（时间来源）忽略。"""
        if not args:
            return 0.0
        cur = self._eval_arg_expr(args[0], values)
        if cur is None:
            return 0.0
        prev = self._prev.get('__int_prev_' + ch.name, cur)
        self._integral_acc[ch.name] = (self._integral_acc.get(ch.name, 0.0)
                                       + (cur + prev) / 2.0 * dt)
        self._prev['__int_prev_' + ch.name] = cur
        return self._integral_acc[ch.name]

    def _do_prev(self, args, values):
        if not args:
            return 0.0
        return self._prev.get(args[0], values.get(args[0], 0.0)) or 0.0

    def _do_delta(self, args, values):
        if not args:
            return 0.0
        cur = values.get(args[0], 0.0) or 0.0
        prev = self._prev.get(args[0], cur) or 0.0
        return float(cur) - float(prev)

    def _do_value(self, args, values):
        if not args:
            return 0.0
        return float(values.get(args[0], 0.0) or 0.0)

    def _do_param_nominal(self, args, ctx):
        """标准试验台 Loop-3 参数注入：读取当前测试点声明的标称值（按别名/链接号/通道名查找）。"""
        if not args:
            return None
        key = args[0].strip().strip('"\'')
        nom_map = (ctx or {}).get('param_nominals') or {}
        val = nom_map.get(key)
        if val is None:
            return None
        return float(val)

    def reset_accumulators(self, only: list = None):
        """复位积分器与跨轮状态（照 标准试验台 的 MinMaxReset 机制）

        ★ 2026-12-06 修：全复位（only=None）时一并清 `_prev`/`_last_t`/`_report_cells`/`_history`，
          防止跨轮静置数小时后首拍 dt 巨大导致 Integral() 瞬间积出假安时，以及上一轮 report_cells 串入本轮。
        """
        if only is None:
            self._integral_acc.clear()
            self._prev.clear()
            self._last_t = None
            self._report_cells.clear()
            self._history.clear()
        else:
            for n in only:
                self._integral_acc.pop(n, None)
                self._prev.pop('__int_prev_' + n, None)
        # ★ WP8：插件的保持状态（上一拍输出/时间窗样本）一并复位 ——
        #   新一轮测试从干净状态开始，与积分器同纪律。
        self._plugin_prev.clear()
        self._plugin_window.clear()

    @property
    def channel_names(self) -> list:
        return [c.name for c in self.channels]

    @property
    def report_cells(self) -> dict:
        """★ WP8 报表单元格通路：`target="report_cell"` 的插件输出（最新值）。

        报告层从这里取（`Reporter.generate_test_report(report_cells=...)`
        的注入点；模板渲染段属 UI/模板阶段，见 docs/15 WP8 记录）。
        """
        return dict(self._report_cells)

    def validate_all(self, channel_names=None) -> dict:
        """全量校验；channel_names 传外部通道名可额外查未定义引用。

        计算通道之间可以互相引用（链式），所以 known 要把自己人也放进去。
        """
        known = set(channel_names or []) | set(self.channel_names)
        # ★ WP8：`target=channel` 的插件输出也可被公式引用（下一拍生效）⇒
        #   进 known，否则"公式引用插件输出"会被误判悬空。
        known |= {o for pb in self.plugins
                  for o in pb['outputs'] if pb['target'] == 'channel'}
        out = {}
        for c in self.channels:
            p = c.validate(known)
            if p:
                out[c.name] = p
        # ★ WP8：插件绑定的输入引用也要查 —— 引擎对缺失引用是**静默跳过**的，
        #   不主动查就只剩"报表里少个数"，永远查不到原因（与公式通道同纪律）。
        if channel_names is not None:
            for pb in self.plugins:
                missing = [x for x in pb['inputs'] if x not in known]
                if missing:
                    out[f'plugin:{pb["name"]}→{pb["outputs"][-1]}'] = [
                        f'未定义通道: {m}' for m in missing]
        return out
