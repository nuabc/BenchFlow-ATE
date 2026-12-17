# -*- coding: utf-8 -*-
"""ATS922 判定引擎 — 三级阈值覆盖 + 判稳

照 标准试验台 的设计：
- 阈值三级覆盖：全局默认 → 通道级容差 → 工序步骤级限值
- 判稳：窗口内极差（照 标准试验台 的 5 秒 max−min 机制），不是标准差
- 判定结果三态：PASS / FAIL / 不可判定（数据无效时不假装 PASS）
"""
from __future__ import annotations

import io
import json
import math
import time
from collections import deque
from typing import Optional

from framework.channel import tolerance_ok
from framework.safety import THRESHOLD_SECTIONS

VERDICT_PASS = 'PASS'
VERDICT_FAIL = 'FAIL'
VERDICT_UNKNOWN = 'UNKNOWN'     # ★ 照 通用台架 的"无效语义"：数据不可信时不能当 PASS
VERDICT_SKIP = 'SKIP'

#: 数据陈旧上限（秒）—— 配置里漏写 `max_age_s` 时的兜底值
#: ★ 为什么必须有兜底：闸门检的是"数据可不可信"，不是"合不合格"。
#:   如果配置缺键就让整个闸门静默失效（fail-open），那"读到的是几秒前的旧值"
#:   这类问题会被一路判成 PASS —— 一个会自己关掉的检查不算检查。
DEFAULT_MAX_AGE_S = 2.0


class StabilityTracker:
    """稳定性追踪：窗口内极差（照 标准试验台 的 5 秒 max−min 机制）

    ★★ 2026-10-08（第十八轮补，照 标准试验台 原始数据）：
      标准试验台 的"稳定"是**两段式**，本类原先只实现了第一段：

      ① **稳定判据（容差）**：监视 **5 秒窗口**内的 `max − min`（极差），
         与**容差**比较 —— 容差来自 `SystemConfig.ini [Cal]` 的**按物理量类型**默认
         （`AIStabilityDef=0.002` / `TCStabilityDef=0.25` / `VIStabilityDef=1` /
          `CIStabilityDef=0.5`）。★ 用极差而不是标准差 —— 实现简单、对突跳敏感。
         ⇒ 本类 `range_of()` + `update_stability(tol=...)`。
      ② **稳定持续时间**：`TestPoint.TestPointStab` 是**"要求已稳定多少秒"**，
         不是容差。原始数据实测（13 个程序 2937 个测试点）取值只有
         `{1,2,3,5,10,15,30,60,120}` —— **全是整数秒**，
         而容差是小数（0.002/0.25/1/0.5）⇒ 两者量纲不同，不可混用。
         ⇒ 本类 `update_stability()` 返回"已连续稳定秒数"。
      ★ 原实现把 `stability_s`（秒）当容差用（`极差 > stability_s`）⇒
        `stability_s=30` 对一个极差 0.03 V 的电压**恒成立** ⇒
        "已稳定 30 秒"这条要求**从来没生效过**，抓取会在稳定判据刚成立时立刻触发。
    """

    def __init__(self, window_s: float = 5.0):
        self.window_s = window_s
        self._buf: dict[str, deque] = {}
        #: 每个量"连续稳定的起点时刻"（不稳定时被清掉）。
        #  ★ 单独存而不从窗口里推：窗口只有 5 秒，**推不出"稳定 30 秒"** ——
        #    这正是上面 ② 必须单独记一份状态的原因。
        self._stable_since: dict[str, float] = {}

    def push(self, key: str, value: float, now: Optional[float] = None):
        now = now if now is not None else time.monotonic()
        d = self._buf.setdefault(key, deque(maxlen=10000))
        d.append((now, float(value)))
        # 裁掉窗口外的
        while d and now - d[0][0] > self.window_s:
            d.popleft()

    def range_of(self, key: str) -> Optional[float]:
        """窗口内极差（max − min）"""
        d = self._buf.get(key)
        if not d or len(d) < 2:
            return None
        vals = [v for _, v in d]
        return max(vals) - min(vals)

    def mean_of(self, key: str) -> Optional[float]:
        d = self._buf.get(key)
        if not d:
            return None
        vals = [v for _, v in d]
        return sum(vals) / len(vals)

    def is_stable(self, key: str, criteria: float) -> bool:
        r = self.range_of(key)
        if r is None:
            return False
        return r <= criteria

    def update_stability(self, key: str, tol: float,
                         now: Optional[float] = None) -> Optional[float]:
        """★★ 维护并返回「该量**已连续稳定**多少秒」（照 标准试验台 的两段式）。

        参数 `tol` = **稳定判据（容差）**，不是秒数（见类注释 ①②）。
        返回 `None` = 当前不稳（或窗口不足 2 点，还没法判）。

        ★ 为什么必须**每拍都调**（而不是查询时才算）：`_stable_since` 是状态，
          要靠逐拍观察来维护 —— 中间漏一拍就可能把"曾经断过"漏掉。
        ★ 返回值是**保守下界**：确认"稳定"需要窗口填满（5 秒），
          所以最多**少报** `window_s` 秒。保守方向是"多等一会儿"，
          **不会**导致提前抓取 —— 这正是我们要的方向。
        """
        now = now if now is not None else time.monotonic()
        r = self.range_of(key)
        if r is None or r > tol:
            self._stable_since.pop(key, None)
            return None
        t0 = self._stable_since.get(key)
        if t0 is None:
            t0 = now
            self._stable_since[key] = t0
        return now - t0

    def stable_since(self, key: str) -> Optional[float]:
        """该量连续稳定的起点时刻（未稳定/未观察过 = None）。只读。"""
        return self._stable_since.get(key)

    def clear(self, key: str = None):
        if key:
            self._buf.pop(key, None)
            self._stable_since.pop(key, None)
        else:
            self._buf.clear()
            self._stable_since.clear()

    def clear_prefix(self, prefix: str) -> int:
        """清掉所有以 `prefix` 开头的 key，返回清掉的条数。

        ★ 为什么需要"按前缀清"（2026-10-08 实测抓到的真实缺陷）：
          抓取值取的是**稳定窗口的平均**，而窗口是**按通道名连续压入**的
          （`cap_<通道名>`）—— 它**不认测试点**。
          于是换步之后，新步的"实测值"里**混着上一步的数据**：
          live 8080 实测（`std-charge` 工序）：
            SETUP 步开局头两拍电流还是 **0.0**（继电器刚合、电流未起来），
            4.5 s 后推进到 CHARGE 步、自动抓取 ⇒ 抓取均值 **0.3998**，
            而当时实时值是 **0.5005** —— 偏低 **20%**，界面与报告都看不出异常。
          ⇒ 换步时必须把窗口清掉，"这一步的实测值"才真的是**这一步**的。
        ★ `_stable_since` 必须一并清：窗口清了而稳定起点还在，
          新步第一次判稳会**直接继承上一步的稳定时长** ⇒ 一进新步就算"已稳定很久"，
          把 ② 那条"要稳定够 N 秒"整个架空。
        """
        gone = [k for k in list(self._buf) if k.startswith(prefix)]
        for k in gone:
            self._buf.pop(k, None)
        for k in [k for k in list(self._stable_since) if k.startswith(prefix)]:
            self._stable_since.pop(k, None)
        return len(gone)


class Thresholds:
    """三级阈值（照 标准试验台 的判定覆盖链）

    优先级（从内到外）：
      ① 步骤级（工序 JSON 里 params[].low_lim/high_lim）—— 最高
      ② 通道级（channels.csv 的 tol_type + tol_value）
      ③ 全局默认（thresholds.json 的 global_defaults）
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg or {}
        self.global_defaults = self.cfg.get('global_defaults', {})
        self.gate = self.cfg.get('gate_thresholds', {})
        self.cmm = self.cfg.get('cmm_limits', {})
        #: 通道级覆盖（`thresholds.json` 的 `channel_overrides`：{通道名: {…}}）。
        #  ★★ 2026-10-08（**当时**）：这份配置**此前无人读取**（实测全工程 0 引用）——
        #    于是"通道级容差"存在**两个来源**：`channels.csv` 的 tol 列（真的在用）
        #    与这里的 `channel_overrides`（死的）。同一个概念两处配置、一处是死的，
        #    是"声明≠实现"的典型：谁按文档去改 `channel_overrides` 都不会有任何效果，
        #    而且**不会有任何报错**。
        #    ⇒ 接上它，并定下**明确的优先级**（见 `resolve_limits`）：
        #      `channel_overrides` 里**显式写了的**覆盖 `channels.csv` 的列值 ——
        #      理由：档案里的阈值文件是**判定口径**的权威（它离"判定"最近），
        #      而 channels.csv 的 tol 列是**通道定义**的一部分（P4，偏"计量属性"）。
        #      两者冲突时以判定口径为准，并保留 `source` 让人看得出用的是哪一份。
        #  ★★★ 2026-10-08（第十九轮）**注释更正（docs/09 的 F5）**：
        #    **以上描述的是"修之前"的状态，现在它已经接上了**（见 `resolve_limits`）。
        #    原措辞（"此前无人读取"/"完全无人读取"）留着会**误导读者以为这功能没做** ——
        #    而本工程最忌讳的正是"文档说没做、其实做了"（同 F4 的反面）。
        #    保留"当时"两字是为了留痕，不是现状。
        self.channel_overrides = self.cfg.get('channel_overrides') or {}
        self.config_error: Optional[str] = None

    @classmethod
    def from_file(cls, path: str) -> 'Thresholds':
        try:
            with io.open(path, encoding='utf-8') as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                raise ValueError('阈值根节点必须是对象')
            if not any(s in cfg for s in THRESHOLD_SECTIONS):
                raise ValueError('阈值文件没有任何限值段（' +
                                 '/'.join(THRESHOLD_SECTIONS) + '）')
            return cls(cfg)
        except Exception as exc:                      # noqa: BLE001
            # ★ fail-closed：读不到/读不懂阈值不能静默用代码默认值顶替，
            #   否则"文件被写坏"会表现为"判定照常通过"。
            out = cls({})
            out.config_error = f'阈值加载失败: {exc}'
            return out

    # ---------- 数据可信性闸门（照 通用台架 的 gate，先于判定） ----------
    def gate_check(self, meas: dict, now: float, last_ts: Optional[float]) -> list:
        """返回问题列表（空 = 数据可信）。这些是"数据可不可信"，不是"合不合格"。"""
        problems = []
        # 没有时间戳 ⇒ 视为无限陈旧（fail-closed，不是 fail-open）
        age = (now - last_ts) if last_ts is not None else 1e9
        max_age = self.gate.get('max_age_s', DEFAULT_MAX_AGE_S)
        if max_age and max_age > 0 and age > max_age:
            problems.append(f'STALE: 数据陈旧 {age:.1f}s > {max_age}s')
        v = meas.get('voltage')
        if v is not None:
            if self.gate.get('v_max_v') is not None and v > self.gate['v_max_v']:
                problems.append(f'V_OVER: {v:.2f}V > {self.gate.get("v_max_v")}V（超量程，拒收）')
            if self.gate.get('v_min_v') is not None and v < self.gate['v_min_v']:
                problems.append(f'V_UNDER: {v:.2f}V < {self.gate.get("v_min_v")}V')
        return problems

    # ---------- 限值解析（三级覆盖） ----------
    #: 全局默认里按"物理量关键词 → 容差"的映射。
    #  ★ 为什么按关键词而不是按通道名：全局默认的语义就是"**这一类量**的默认容差"，
    #    它要能覆盖档案里所有同名物理量（包括将来新增的），
    #    所以判据必须是**物理量的类别**，不是具体通道。
    #  ★ 关键词与 `channels.csv` 的命名契约同源（`AI_CH{n}_<大写标识>`），
    #    匹配的是"标识里出现这个词"（如 `CELL_VOLT` 含 `VOLT`）。
    _GLOBAL_TOL_KEYS = (
        ('VOLT', 'voltage_tol'),      # 电压类
        ('CURR', 'current_tol'),      # 电流类
        ('TEMP', 'temp_tol'),         # 温度类
    )

    def _global_tol_for(self, channel_name: str):
        """按通道名从全局默认里取容差配置。返回 (tol_type, tol_value) 或 (None, None)。"""
        g = self.global_defaults or {}
        if not g:
            return None, None
        up = str(channel_name or '').upper()
        for kw, key in self._GLOBAL_TOL_KEYS:
            if kw in up:
                spec = g.get(key)
                # 支持两种写法：数字（默认按 EGU）或 {tol_type, tol_value}
                if isinstance(spec, dict):
                    return (spec.get('tol_type') or 'EGU'), spec.get('tol_value')
                if spec is not None:
                    return 'EGU', spec
                return None, None
        return None, None

    def resolve_limits(self, channel_name: str, step_param: dict = None,
                       channel=None) -> dict:
        """返回 {low, high, tol_type, tol_value, source}

        ★★ 2026-10-08 补齐**三级覆盖的第三级**（全局默认）与**通道级覆盖**。
          修前实测：第三级**恒返回全 None**（`source='global'` 但没有任何值），
          而 `global_defaults` 里只有 `stability_window_s`（判稳窗口，不是容差）
          ⇒ 三级覆盖**实际上只有两级**，"全局默认容差"是文档里的说法。
          `channel_overrides` 当时更是**完全无人读取**。
          ★★★ 2026-10-08（第十九轮）**注释更正（docs/09 的 F5）**：
            上面这段描述的是**修之前**的状态；**现在三级都已接通**（本函数即实现）。
            原措辞会被读成"现在还没接" ⇒ 与事实相反。**以本函数的行为为准。**

        优先级（从内到外，与类文档一致）：
          ① 步骤级（工序 JSON 的 low_lim/high_lim）—— 最高
          ② 通道级（`channel_overrides` 显式值 > `channels.csv` 的 tol 列）
          ③ 全局默认（`global_defaults` 按物理量类别）
        `source` 会如实标出来源（`step` / `channel` / `channel_override` /
        `global` / `none`）—— **判定的"依据来自哪一级"必须可追溯**，
        否则现场无法解释"为什么这一条判合格而另一条判不合格"。
        """
        step_param = step_param or {}
        # ① 步骤级
        if step_param.get('low_lim') is not None or step_param.get('high_lim') is not None:
            return {
                'low': step_param.get('low_lim'),
                'high': step_param.get('high_lim'),
                'tol_type': step_param.get('tol_type') or '',
                'tol_value': step_param.get('tol_value'),
                'source': 'step',
            }
        # ② 通道级：**先看 channel_overrides**（判定口径优先），再看通道定义列
        ov = (self.channel_overrides or {}).get(channel_name)
        if isinstance(ov, dict) and (ov.get('tol_type') or ov.get('tol_value') is not None):
            return {
                'low': ov.get('low'), 'high': ov.get('high'),
                'tol_type': ov.get('tol_type') or 'EGU',
                'tol_value': ov.get('tol_value'),
                'source': 'channel_override',
            }
        if channel is not None and channel.tol_type:
            return {
                'low': None, 'high': None,
                'tol_type': channel.tol_type,
                'tol_value': channel.tol_value,
                'source': 'channel',
            }
        # ③ 全局默认（按物理量类别）
        tt, tv = self._global_tol_for(channel_name)
        if tv is not None:
            return {'low': None, 'high': None,
                    'tol_type': tt or 'EGU', 'tol_value': tv,
                    'source': 'global'}
        # 三级都没有 ⇒ 如实说"没有限值"，**不编一个默认容差**
        #   （编一个会让"没有任何依据的判定"看起来像有依据）
        return {
            'low': None, 'high': None, 'tol_type': '', 'tol_value': None,
            'source': 'none',
        }

    # ---------- 单值判定 ----------
    def judge(self, measured, nominal=None, limits: dict = None,
              stability: dict = None, channel=None) -> tuple:
        """返回 (verdict, deviation, reason)

        stability: {'range': float, 'criteria': float} —— 窗口极差与要求
        """
        limits = limits or {}
        if measured is None:
            return VERDICT_UNKNOWN, None, '无读数（数据不可用）'
        # ★★ 非有限值必须判 UNKNOWN，**绝不能落到 PASS**（真实缺陷，审查确认）：
        #   `float('nan') < low` 与 `> high` **都是 False** ⇒ 一路走到函数末尾的
        #   `return VERDICT_PASS` —— 等于把"读到坏值"当"合格放行"。误放行比漏判危险得多。
        try:
            _m = float(measured)
        except (TypeError, ValueError):
            return VERDICT_UNKNOWN, None, '读数非数值（数据不可用）'
        if not math.isfinite(_m):
            return VERDICT_UNKNOWN, None, '读数非有限值（NaN/Inf，数据不可用）'
        if nominal is not None:
            try:
                if not math.isfinite(float(nominal)):
                    return VERDICT_UNKNOWN, None, '标称值非有限值（数据不可用）'
            except (TypeError, ValueError):
                return VERDICT_UNKNOWN, None, '标称值非数值（数据不可用）'
        # 判稳前置：不稳定就不判 PASS/FAIL，返回 UNKNOWN
        if stability:
            r, c = stability.get('range'), stability.get('criteria')
            if c is not None and (r is None or r > c):
                return VERDICT_UNKNOWN, None, f'未稳定（极差 {r} > 要求 {c}）'

        dev = None
        if nominal is not None:
            dev = float(measured) - float(nominal)

        low, high = limits.get('low'), limits.get('high')
        if low is not None and float(measured) < float(low):
            return VERDICT_FAIL, dev, f'低于下限 {low}'
        if high is not None and float(measured) > float(high):
            return VERDICT_FAIL, dev, f'高于上限 {high}'

        tt, tv = limits.get('tol_type'), limits.get('tol_value')
        if tt and tv is not None and channel is not None:
            # ★ 2026-11-10 Gemini 体检 M：改用无状态 `tolerance_ok` 直接传参 ——
            #   原先先 `ch.tol_type/tol_value = tt, tv` 再调方法，**篡改共享的
            #   Channel 对象**：同通道后一个未声明容差的参数，fallback 读到的
            #   是前一步骤写进来的容差 ⇒ 判定依据被污染（且 /api 的通道详情
            #   也会显示被改过的值）。
            if nominal is not None:
                ok = tolerance_ok(float(measured), float(nominal), tt, tv,
                                  channel.low_range, channel.high_range)
                if not ok:
                    return VERDICT_FAIL, dev, f'超出容差 {tt} {tv}'
        return VERDICT_PASS, dev, ''


class JudgeReport:
    """判定报告：一次测试的全部判定结果汇总"""

    def __init__(self):
        self.items: list[dict] = []

    def add(self, para, tp_id, channel, measured, nominal, verdict, dev, reason=''):
        self.items.append({
            'paragraph': para, 'test_point': tp_id, 'channel': channel,
            'measured': measured, 'nominal': nominal, 'deviation': dev,
            'verdict': verdict, 'reason': reason,
            'ts': time.time(),
        })

    @property
    def passed(self) -> int:
        return sum(1 for i in self.items if i['verdict'] == VERDICT_PASS)

    @property
    def failed(self) -> int:
        return sum(1 for i in self.items if i['verdict'] == VERDICT_FAIL)

    @property
    def unknown(self) -> int:
        return sum(1 for i in self.items if i['verdict'] == VERDICT_UNKNOWN)

    @property
    def overall(self) -> str:
        """整机结论：有任何 FAIL → FAIL；全 PASS → PASS；否则 UNKNOWN"""
        if not self.items:
            return VERDICT_UNKNOWN
        if self.failed:
            return VERDICT_FAIL
        if self.unknown:
            return VERDICT_UNKNOWN
        return VERDICT_PASS

    def to_csv_rows(self) -> list:
        return [['paragraph', 'test_point', 'channel', 'nominal', 'measured',
                 'deviation', 'verdict', 'reason']] + [
            [i['paragraph'], i['test_point'], i['channel'],
             i['nominal'], i['measured'], i['deviation'], i['verdict'], i['reason']]
            for i in self.items]

    def summary(self) -> dict:
        return {
            'total': len(self.items),
            'pass': self.passed, 'fail': self.failed, 'unknown': self.unknown,
            'overall': self.overall,
        }
