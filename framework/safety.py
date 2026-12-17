# -*- coding: utf-8 -*-
"""ATS922 安全互锁 — 三级安全 + 充放电互锁

照 标准试验台 的安全设计 + Gemini 审查发现的三个隐患：

隐患 5.1 无超温保护 → `check_limits()` 每拍查温度/电压上限
隐患 5.2 异常退出不断继电器 → `safe_shutdown()` 强制断开全部执行器
隐患 5.3 充放电继电器无互锁 → `check_interlock()` 禁止充放电同时闭合

三级安全动作（照 标准试验台）：
  WARN    只记录告警，继续运行
  PAUSE   该通道暂停，等人工确认
  ABORT   该通道立即中止并断电
  STOP_ALL 全局急停（仅限真正影响人身/设备安全的事件）
"""
from __future__ import annotations

import io
import json
import math
import time
from typing import Optional


def _finite(v) -> bool:
    """是否为可用的有限数值（拒绝 NaN/±Inf/非数值）。安全判断前必须先过这一关。"""
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False

LEVEL_OK = 'OK'
LEVEL_WARN = 'WARN'
LEVEL_PAUSE = 'PAUSE'
LEVEL_ABORT = 'ABORT'
LEVEL_STOP_ALL = 'STOP_ALL'

#: 告警/暂停事件去重冷却窗口（秒），防每拍重复追加打爆内存；ABORT 永不节流
WARN_COOLDOWN_S = 10.0
MAX_SAFETY_EVENTS = 500

#: 互斥通道对（照 Gemini 隐患 5.3）：这两组不能同时闭合
#: 格式：(通道A 模板, 通道B 模板, 说明)
INTERLOCK_PAIRS = [
    ('DO_CH{n}_CHARGE_CMD', 'DO_CH{n}_DISCHARGE_CMD',
     '充电继电器与放电继电器不能同时闭合（会短接充电机与放电负载）'),
    ('DO_CH{n}_PLC_CHARGE_CMD', 'DO_CH{n}_PLC_DISCHARGE_CMD',
     'PLC 充电组与放电组不能同时闭合'),
    ('DO_CH{n}_CHARGE_CMD', 'DO_CH{n}_PLC_DISCHARGE_CMD',
     '本机充电与 PLC 放电不能同时闭合'),
    ('DO_CH{n}_PLC_CHARGE_CMD', 'DO_CH{n}_DISCHARGE_CMD',
     'PLC 充电与本机放电不能同时闭合'),
]


class SafetyEvent:
    def __init__(self, level, code, message, channel=None, value=None):
        self.level = level
        self.code = code
        self.message = message
        self.channel = channel
        self.value = value
        self.ts = time.time()

    def to_dict(self):
        return {'level': self.level, 'code': self.code, 'message': self.message,
                'channel': self.channel, 'value': self.value, 'ts': self.ts}


#: thresholds.json 里被引擎消费的限值段。文件**必须至少声明一个**。
#: ★ 为什么必须查这一段（真实事故）：保存路由原先只校验"是对象"，于是一个
#:   401 错误响应 `{"error":...,"need_login":true}` 被当成阈值写进 profile ——
#:   它是合法 JSON、也是合法对象，却**没有任何限值**；加载后 `cmm`/`gate` 全空，
#:   安全判定静默回退到代码默认值（fail-open），超温/超压保护形同虚设，
#:   而且所有测试照样通过（默认值恰好与被覆盖的值接近）。⇒ 缺段即配置错误。
THRESHOLD_SECTIONS = ('global_defaults', 'channel_overrides',
                      'gate_thresholds', 'cmm_limits', 'safety_rules')


class SafetyManager:
    """安全总管：加载规则 → 每拍检查 → 返回安全事件列表。

    本类只做**判定**，动作由调用方（executor）执行。
    """

    def __init__(self, rules: dict, channel_index: int = 0):
        self.rules = rules or {}
        self.channel_index = channel_index
        self.cmm = self.rules.get('cmm_limits', {})
        self.gate = self.rules.get('gate_thresholds', {})
        self.custom = self.rules.get('safety_rules', {})
        self.events: list[SafetyEvent] = []
        self._last_warn: dict[str, float] = {}
        #: 通用卡死检测历史：{通道名: [(monotonic_t, float_v), ...]}
        self._stuck_hist: dict[str, list] = {}
        self.config_error: Optional[str] = None
        #: 档案里**缺哪条安全限值**（`[{key, what}]`）—— 见 `_note_missing`。
        #  ★ 为什么单独留一份：`config_error` 表示"配置读坏了、拒绝启动"，
        #    而"这个键没写"是**档案不完整**（可能这台设备本来就没这个量）。
        #    两者混为一谈会让"设备没温度通道"被报成"档案坏了"。
        #    ⇒ 缺失记在这里，由界面/诊断如实暴露，**不编默认值**。
        self.config_notes: list = []

    def _note_missing(self, key: str, what: str):
        """记录"档案缺这条安全限值"（去重）。★ 不静默、也不编数。"""
        if not any(x.get('key') == key for x in self.config_notes):
            self.config_notes.append({'key': key, 'what': what})

    @classmethod
    def from_file(cls, path: str, channel_index: int = 0) -> 'SafetyManager':
        manager = cls({}, channel_index)
        try:
            with io.open(path, encoding='utf-8') as f:
                rules = json.load(f)
            if not isinstance(rules, dict):
                raise ValueError('安全阈值根节点必须是对象')
            if not any(s in rules for s in THRESHOLD_SECTIONS):
                raise ValueError('安全阈值没有任何限值段（' +
                                 '/'.join(THRESHOLD_SECTIONS) + '）')
            manager = cls(rules, channel_index)
        except (OSError, ValueError, TypeError) as exc:
            manager.config_error = f'安全阈值加载失败: {exc}'
        return manager

    # ---------- 1. 限值检查（隐患 5.1） ----------
    def check_limits(self, temp: Optional[float], voltage: Optional[float],
                     charge_current: Optional[float] = None,
                     discharge_current: Optional[float] = None) -> list:
        """返回本拍触发的事件（已去重，不会每拍刷屏）

        ★ 防御性有限性过滤：非有限值（NaN/±Inf）**一律当成无读数**丢弃后再比较。
          为什么两道都要有：上游（executor._get_value）已把非有限值转成 None，
          但安全检查是**最后一道闸**，不能依赖上游 —— 比较式 `NaN >= t_max` 恒为 False，
          一旦有别的调用路径漏进来，超温/超压就静默不触发（安全门失效）。
        """
        out = []
        n = self.channel_index
        temp = temp if (temp is not None and _finite(temp)) else None
        voltage = voltage if (voltage is not None and _finite(voltage)) else None
        charge_current = (charge_current if (charge_current is not None
                                             and _finite(charge_current)) else None)
        discharge_current = (discharge_current if (discharge_current is not None
                                                   and _finite(discharge_current)) else None)
        # ★★ 2026-10-08 修（Gemini 全项目扫描 + 回代码验真）：**不再静默回退 通用台架 的数值**。
        #   ★ 原写法 `self.cmm.get('t_max_c', 60)` / `self.gate.get('v_max_v', 7.7)`：
        #     档案没声明该键时，框架**悄悄**套用 通用台架 的数（60℃ / 7.7V）。
        #   ★ 两个方向的危害不同，**温度那个是危险方向**：
        #     · `v_max_v` 回退 7.7 ⇒ 12V 设备一开工就 V_OVER 中止（**fail-closed**，
        #       虽然误报但至少是停下来的 —— 可见、可查）；
        #     · `t_max_c` 回退 **60** ⇒ 若该设备真限值是 45℃，则 **45~60℃ 区间不再报警**
        #       ⇒ **保护范围被悄悄放宽（fail-open）**，而且**没有任何迹象**。
        #       这正是本项目已经吃过一次亏的形态：「安全限值静默回退代码默认值，保护形同虚设」。
        #   ★ 改法：**取不到就不判该条**，并把"缺哪个键"记进 `config_notes`（不静默）。
        #     为什么是"不判"而不是"报错拒绝启动"：
        #       ① 不是每台设备都有温度/电压通道（缺通道时**根本无从判起**），
        #          硬拒绝会把"这台设备本来就没这个量"误判成"档案坏了"；
        #       ② 真正该 fail-closed 的是**配置读坏了**（那已由 `config_error` 覆盖），
        #          而"这个键没写"是**档案不完整**，属于要在界面上暴露、由人去补的事。
        #     ⇒ 于是：**不再编一个数出来**，而是如实"这条不判" + 把缺失暴露出来。
        t_max = self.cmm.get('t_max_c')
        if t_max is None:
            self._note_missing('cmm_limits.t_max_c', '温度上限')
        elif temp is not None and temp >= t_max:
            out.append(SafetyEvent(LEVEL_ABORT, 'T_OVER',
                                   f'温度 {temp:.1f}°C ≥ 上限 {t_max}°C（热失控风险）',
                                   n, temp))
        v_max = self.gate.get('v_max_v')
        if v_max is None:
            self._note_missing('gate_thresholds.v_max_v', '电压上限')
        elif voltage is not None and voltage >= v_max:
            out.append(SafetyEvent(LEVEL_ABORT, 'V_OVER',
                                   f'电压 {voltage:.2f}V ≥ 上限 {v_max}V', n, voltage))
        ic_max = self.gate.get('current_max_charge_ma')
        if (charge_current is not None and ic_max is not None
                and charge_current * 1000 > ic_max * 1.5):
            out.append(SafetyEvent(LEVEL_PAUSE, 'IC_OVER',
                                   f'充电电流 {charge_current*1000:.0f}mA 超门限 {ic_max}mA 的 1.5 倍',
                                   n, charge_current))
        id_max = self.gate.get('current_max_discharge_ma')
        if (discharge_current is not None and id_max is not None
                and discharge_current * 1000 > id_max * 1.5):
            out.append(SafetyEvent(LEVEL_PAUSE, 'ID_OVER',
                                   f'放电电流 {discharge_current*1000:.0f}mA 超门限 {id_max}mA 的 1.5 倍',
                                   n, discharge_current))
        # 去重冷却：WARN/PAUSE 按 (code, channel) 节流，ABORT/STOP_ALL 立即透出；并限制历史上限
        now_m = time.monotonic()
        accepted = []
        for e in out:
            if e.level in (LEVEL_ABORT, LEVEL_STOP_ALL):
                accepted.append(e)
            else:
                k = f'{e.code}:{e.channel}'
                prev_t = self._last_warn.get(k)
                if prev_t is None or (now_m - prev_t) >= WARN_COOLDOWN_S:
                    self._last_warn[k] = now_m
                    accepted.append(e)
        if accepted:
            self.events.extend(accepted)
            if len(self.events) > MAX_SAFETY_EVENTS:
                del self.events[:-MAX_SAFETY_EVENTS]
        return accepted

    # ---------- 2. 互锁（优先读取档案 safety_rules.interlock_pairs，缺省回退默认表） ----------
    def check_interlock(self, values: dict) -> list:
        """检查互斥通道对是否被同时闭合。values = {通道名: 值}"""
        out = []
        n = self.channel_index
        custom_pairs = (self.custom.get('interlock_pairs')
                        if isinstance(self.custom, dict) else None)
        if isinstance(custom_pairs, list) and custom_pairs:
            pairs = [(p.get('a', ''), p.get('b', ''), p.get('desc', '互斥输出同时闭合'))
                     for p in custom_pairs if isinstance(p, dict)]
        else:
            pairs = INTERLOCK_PAIRS
        for a_tpl, b_tpl, desc in pairs:
            a = str(a_tpl).replace('{n}', str(n))
            b = str(b_tpl).replace('{n}', str(n))
            if not a or not b:
                continue
            va, vb = values.get(a), values.get(b)
            if va and vb:      # 两个都闭合 → 立即中止
                out.append(SafetyEvent(LEVEL_ABORT, 'INTERLOCK',
                                       f'互锁触发：{a} 与 {b} 同时闭合。{desc}', n))
        if out:
            self.events.extend(out)
            if len(self.events) > MAX_SAFETY_EVENTS:
                del self.events[:-MAX_SAFETY_EVENTS]
        return out

    # ---------- 2.5 通用数据化安全规则（R4：支持任意设备在 thresholds.json safety_rules 声明） ----------
    def check_custom_rules(self, values: dict) -> list:
        """按 thresholds.json 的 `safety_rules` 检查通用限值与传感器卡死。

        支持两种声明：
          - `limits`: [{channel, max?, min?, level?, code?, message?}]
          - `stuck_rules`: [{channel, window_s, min_delta, level?, active_when?}]
        """
        if not isinstance(self.custom, dict) or not self.custom:
            return []
        out = []
        n = self.channel_index
        now_m = time.monotonic()

        # ① 通用通道上下限规则
        for idx, rule in enumerate(self.custom.get('limits') or []):
            if not isinstance(rule, dict):
                continue
            ch_name = str(rule.get('channel') or '').replace('{n}', str(n))
            if not ch_name:
                continue
            raw_v = values.get(ch_name)
            if raw_v is None or isinstance(raw_v, bool) or not _finite(raw_v):
                continue
            v = float(raw_v)
            lv = str(rule.get('level') or LEVEL_ABORT).upper()
            if lv not in (LEVEL_WARN, LEVEL_PAUSE, LEVEL_ABORT, LEVEL_STOP_ALL):
                lv = LEVEL_ABORT
            code = str(rule.get('code') or f'RULE_{idx}')
            hi = rule.get('max')
            lo = rule.get('min')
            if hi is not None and _finite(hi) and v >= float(hi):
                msg = rule.get('message') or f'{ch_name}={v:.4g} ≥ 安全上限 {hi}'
                out.append(SafetyEvent(lv, code, msg, n, v))
            elif lo is not None and _finite(lo) and v <= float(lo):
                msg = rule.get('message') or f'{ch_name}={v:.4g} ≤ 安全下限 {lo}'
                out.append(SafetyEvent(lv, code, msg, n, v))

        # ② 传感器卡死规则（如温度探头长期不变）
        for idx, rule in enumerate(self.custom.get('stuck_rules') or []):
            if not isinstance(rule, dict):
                continue
            ch_name = str(rule.get('channel') or '').replace('{n}', str(n))
            win_s = float(rule.get('window_s') or 0)
            min_d = float(rule.get('min_delta') or 0.05)
            if not ch_name or win_s <= 0:
                continue
            active_when = rule.get('active_when') or []
            if active_when:
                if not any(values.get(str(k).replace('{n}', str(n))) for k in active_when):
                    self._stuck_hist.pop(ch_name, None)
                    continue
            raw_v = values.get(ch_name)
            if raw_v is None or isinstance(raw_v, bool) or not _finite(raw_v):
                continue
            hist = self._stuck_hist.setdefault(ch_name, [])
            hist.append((now_m, float(raw_v)))
            while hist and (now_m - hist[0][0]) > win_s * 1.2:
                hist.pop(0)
            if len(hist) >= 3 and (now_m - hist[0][0]) >= win_s:
                vals_w = [x[1] for x in hist]
                if (max(vals_w) - min(vals_w)) < min_d:
                    lv = str(rule.get('level') or LEVEL_WARN).upper()
                    out.append(SafetyEvent(
                        lv, str(rule.get('code') or f'STUCK_{idx}'),
                        rule.get('message') or f'{ch_name} 在 {win_s:.0f}s 内变化 < {min_d}（疑似探头卡死）',
                        n, float(raw_v)))

        if not out:
            return []
        accepted = []
        for e in out:
            if e.level in (LEVEL_ABORT, LEVEL_STOP_ALL):
                accepted.append(e)
            else:
                k = f'{e.code}:{e.channel}'
                prev_t = self._last_warn.get(k)
                if prev_t is None or (now_m - prev_t) >= WARN_COOLDOWN_S:
                    self._last_warn[k] = now_m
                    accepted.append(e)
        if accepted:
            self.events.extend(accepted)
            if len(self.events) > MAX_SAFETY_EVENTS:
                del self.events[:-MAX_SAFETY_EVENTS]
        return accepted

    # ---------- 3. 综合检查（每拍调用） ----------
    def check_all(self, values: dict, temp=None, voltage=None,
                  charge_current=None, discharge_current=None) -> list:
        ev = []
        ev += self.check_limits(temp, voltage, charge_current, discharge_current)
        ev += self.check_interlock(values)
        ev += self.check_custom_rules(values)
        return ev

    # ---------- 汇总 ----------
    @property
    def highest_level(self) -> str:
        order = {LEVEL_OK: 0, LEVEL_WARN: 1, LEVEL_PAUSE: 2,
                 LEVEL_ABORT: 3, LEVEL_STOP_ALL: 4}
        best = LEVEL_OK
        for e in self.events:
            if order.get(e.level, 0) > order[best]:
                best = e.level
        return best

    def recent(self, n: int = 20) -> list:
        return [e.to_dict() for e in self.events[-n:]]

    def clear(self):
        self.events.clear()
        self._last_warn.clear()


def safe_shutdown(executor) -> int:
    """安全断电：断开本执行器所属的全部 DO，并将全部 AO/VAO 归零/置安全态。

    ★ 2026-12-06 修（多设备安全缺陷）：
      1) 原实现过滤 `ch.channel_index == executor.config.channel_index`，在 通用台架 多工位
         恰好成立，但在 直流供电被测件（1 工位 17 路 DO，通道号 0..16）与 标准试验台（1 工位 136 路 DO）
         上只断开 index=0 的 1 路 DO，其余继电器全部漏关。
         `executor._channels` 本身已按工位严格隔离，应关断本工位全部 DO/AO 输出通道。
      2) 原实现不处理 AO/VAO，急停后电源/负载/比例阀设定值仍留在最后输出。
      3) 尊重 R3 护栏：非模拟驱动下，无寄存器/OPC 寻址的占位通道不物理写入。

    返回成功置安全态的输出通道数量；失败项记为 None 并写 critical 日志。
    """
    driver = getattr(executor, '_driver', None)
    if not driver:
        return 0
    drv_type = str(getattr(getattr(executor, 'config', None), 'driver_type', '') or '').lower()
    n = 0
    errors = []
    for name, ch in executor._channels.items():
        ctype = getattr(ch, 'channel_type', '')
        if ctype not in ('DO', 'AO', 'VAO'):
            continue
        has_addr = bool((getattr(ch, 'register_hex', '') or '').strip()
                        or (getattr(ch, 'opc_node', '') or '').strip())
        if not has_addr and drv_type != 'simulated':
            continue
        safe_val = getattr(ch, 'safe_state', None)
        if ctype == 'DO':
            target = bool(safe_val) if safe_val is not None else False
        else:
            target = float(safe_val) if safe_val is not None else 0.0
        try:
            driver.write(ch, target)
            executor._last_values[name] = target
            n += 1
        except Exception as exc:
            executor._last_values[name] = None
            errors.append(f'{name}: {exc}')
    if errors:
        import logging
        # ★ `ats922.*` 命名空间：安全联锁的 critical 是本设备最该留证的事件，
        #   必须真的落盘（见 framework/logging_setup.py 的说明）。
        logging.getLogger(f'ats922.CH{executor.config.channel_index}').critical(
            'SAFE-SHUTDOWN FAILED: %s', '; '.join(errors))
        executor._error = 'Safe shutdown failed: ' + '; '.join(errors)
    return n


def validate_interlock(procedure) -> list:
    """静态检查：工序里是否有测试点同时给充放电输出通道配了非空标称值。

    这是**加载时**就能发现的问题，不该留到运行时。
    ★ 只检查输出/命令类通道（排除 AI/DI/CE 测量量，避免同一步采集充电与放电电流被误报）。
    """
    problems = []
    for para in (procedure.paragraphs or []):
        for tp in (para.test_points or []):
            on = set()
            for ps in (tp.params or []):
                if ps.nominal in (None, 0, False):
                    continue
                link = (procedure.parameter_links or {}).get(ps.param_link, {})
                tgt = (link.get('ts_param') or '').upper()
                if tgt.startswith(('AI_', 'DI_', 'CE_')):
                    continue
                if 'CHARGE' in tgt and 'DISCHARGE' not in tgt:
                    on.add('CHARGE')
                if 'DISCHARGE' in tgt:
                    on.add('DISCHARGE')
            if len(on) > 1:
                problems.append(f'{para.para_num}/{tp.tp_id}: 同一测试点同时打开充放电'
                                f'（{", ".join(sorted(on))}）—— 会短接设备')
    return problems
