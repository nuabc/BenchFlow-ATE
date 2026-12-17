# -*- coding: utf-8 -*-
"""测试工步表 YAML 源编译器 — YAML（人维护）→ canonical procedure dict（机器装载）。

规格：`docs/13-测试工步表-格式与加载器.md` v0.1（2026-11-08，J 规划 / Lead 设计）。
- YAML 是**源格式**（人写，可注释），JSON 是**运行时 canonical**（机器读），同一 schema；
  executor / judge / recorder **零改动** —— 编译产物就是它今天消费的 canonical JSON。
- **fail-closed**：7 条检查任何一条不过 → 抛 `ProcedureYAMLError`（一次性列出全部问题项），
  拒绝加载，**不静默降级**（规格 §5-7）。

7 条检查（docs/13 §5，全部编译期）：
 1. `signals` 中每个通道名必须存在于该档案 channels.csv（缺失 → 列出缺名报错）；
 2. `do`/`judge`/`record` 引用的别名必须在 `signals` 声明（`actions` 键映射的别名同样）；
 3. 动词必须在 `actions` 白名单；参数键必须是该动词声明的键
    （DO 通道值必须 0/1，AO 通道值必须数值；`one_hot` 声明的动作每点最多一个键=1）；
 4. `judge` 区间与通道工程单位一致：AI 通道判界必须落在该通道量程内（越界 = 单位错配的硬信号），
    DI/DO 通道判值必须 0/1；
 5. `id` 全表唯一；`order` 由 section 内出现顺序生成（步级显式 `order:` 可手工 override）；
 6. 编译产物写入 `procedures/<id>.json`，头部注入 `_compiled_from`（sha1 前 8 位 + UTC 时间）——
    由 `compile_to_json()` 提供（装载路径本身不落盘，避免服务启动时的写副作用）；
 7. 任何一条不过 → 拒绝加载（见上）。

WP6 扩展（2026-11-08，照 标准试验台 Agenda 表 12 Branching；向后兼容：不声明 = 纯线性）：
 - 步级 `on_pass_jump` / `on_fail_jump`：字符串（= 目标 tp_id）或
   mapping `{'tp_id': …, 'message': …}`（message 可选，跳转事件界面消息）；
   直通进 tp dict（`framework/procedure.py` 的 TestPoint 同名消费）。
 - **检查 8（fail-closed）**：跳转目标 tp_id 必须存在于本表 `id` 全集
   （目标可**后于**声明处出现 —— 前向引用合法；检查在全部步解析完后统一做）。
   目标不存在 ⇒ 拒绝编译（不允许"永远跳不成的跳转"混进运行时；
   JSON 路径无编译期检查，运行时由 `ProcedureEngine.apply_jump` 兜底报错）。

P1 扩展（直流供电被测件 机械转换需要，随 P1 验收文档化；均向后兼容纯规格写法）：
 - signal 值可为 `{channel: 通道名, pl: "PL002"}`：机械对齐原 JSON 的 PL 编号
   （缺省按 signals 声明顺序编 PL001..PLnnn，跳过已占用的显式编号）；
 - do 条目（映射形式）可带 `_report: true` 元键：该条目的写参数 display/report=true
   （规格假设 do→display:false；设点型写参数如 PSU2_V=10.2 需要上报，此为扩展）；
 - judge `in: [lo, hi]` 的 lo/hi 可为 null（单侧区间，如 F4 "≤500 mA"）；
 - 步级 `point`/`gate`/`txt`/`stop_direction` 直通进 tp dict
   （executor 模型不消费 point/gate，但报告/UI 消费 —— 忠实保留原 JSON 语义）；
 - 顶层 `note` → 产物 `_note`；`equipment`/`description`/`doc_rev`/`bench` 直通 meta
   （`bench` 缺省不输出 —— 纯规格档案零差异）。

CLI（规格 §5-6 的落盘编译，可选执行）：
    python -X utf8 -m framework.procedure_yaml <工步表.yaml> [--profile <档案目录>] [--write]
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
from datetime import datetime, timezone

try:
    import yaml
except ImportError as _e:                                   # pragma: no cover
    yaml = None
    _YAML_IMPORT_ERROR: Exception = _e
else:
    _YAML_IMPORT_ERROR = None

#: 与 framework/procedure.py 的 UNTIL_KINDS 保持同步（本模块不 import 它，避免循环依赖）。
UNTIL_KINDS = ('ALWAYS', 'MANUAL_NEXT', 'TERMINATE_OR_TIMEOUT', 'VOLTAGE_STOP_OR_TIMEOUT')
GATE_VALUES = ('all', 'standard', 'full')


class ProcedureYAMLError(ValueError):
    """工步表编译/校验失败（fail-closed：装载方必须让加载整体失败）。"""

    def __init__(self, path: str, errors: list):
        self.path = path
        self.errors = list(errors)
        super().__init__(
            f'工步表 {path} 编译失败（fail-closed，共 {len(self.errors)} 项）：\n'
            + '\n'.join(f'  - {e}' for e in self.errors))


# ---------------------------------------------------------------- 输入读取

def load_yaml_file(path: str) -> dict:
    """读 YAML 源；缺 PyYAML 时给出明确报错（preflight 点名项，不崩启动只崩本文件加载）。"""
    if yaml is None:
        raise ProcedureYAMLError(path, [f'PyYAML 未安装（pip install pyyaml）：{_YAML_IMPORT_ERROR}'])
    with io.open(path, encoding='utf-8') as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ProcedureYAMLError(path, ['顶层必须是 mapping（work_step_sheet/signals/actions/steps …）'])
    return data


def _num(s):
    s = (s or '').strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return int(v) if v == int(v) else v


def load_channel_table(profile_dir: str, path: str = '<profile>') -> dict:
    """读档案 channels.csv → {通道名: {type, unit, lo, hi}}（工程单位）。"""
    csv_path = os.path.join(profile_dir, 'channels.csv')
    if not os.path.isfile(csv_path):
        raise ProcedureYAMLError(path, [f'档案 channels.csv 不存在：{csv_path}'])
    table = {}
    with io.open(csv_path, encoding='utf-8-sig', newline='') as f:
        for row in csv.DictReader(f):
            name = (row.get('通道名') or '').strip()
            if not name:
                continue
            table[name] = {
                'type': (row.get('通道类型') or '').strip(),
                'unit': (row.get('工程单位') or '').strip(),
                'lo': _num(row.get('量程下限')),
                'hi': _num(row.get('量程上限')),
            }
    return table


def _sha1_file(path: str) -> str:
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 编译核心

def compile_work_step_sheet(sheet: dict, channels: dict, path: str = '<yaml>',
                            source: str = '', sha1: str = '') -> dict:
    """YAML 工步表 dict + 通道表 → canonical procedure dict（与 procedures/*.json 同 schema）。

    任一检查不过 → 抛 ProcedureYAMLError（汇总全部问题项）。
    """
    errs: list = []

    def err(msg):
        errs.append(msg)

    if not isinstance(sheet, dict):
        raise ProcedureYAMLError(path, ['顶层必须是 mapping'])

    # ---- 头部字段
    pid = sheet.get('work_step_sheet')
    if not isinstance(pid, str) or not pid:
        err('缺 work_step_sheet（= procedure_id，顶层字符串）')
        pid = ''
    mode = sheet.get('mode', 'AUTO')
    if not isinstance(mode, str):
        err(f'mode 必须是字符串（AUTO/STEP），实际：{mode!r}')
    steps = sheet.get('steps')
    if not isinstance(steps, list) or not steps:
        err('steps 缺失或为空（必须是非空列表）')
        steps = []
    signals_raw = sheet.get('signals')
    if not isinstance(signals_raw, dict) or not signals_raw:
        err('signals 缺失（别名 → 通道名 的声明表）')
        signals_raw = {}
    actions_raw = sheet.get('actions')
    if not isinstance(actions_raw, dict):
        err('actions 缺失（动词 → {键: 信号别名} 的白名单表）')
        actions_raw = {}
    one_hot_raw = sheet.get('one_hot') or []
    if not isinstance(one_hot_raw, list):
        err('one_hot 必须是动作名列表')
        one_hot_raw = []

    # ---- signals → 通道表 + PL 表（检查 1；显式 PL 对齐原 JSON 编号）
    explicit_pl = set()
    sig_of = {}                                   # alias -> 通道名
    for alias, spec in signals_raw.items():
        if isinstance(spec, dict):
            chan, pl = spec.get('channel'), spec.get('pl')
            if pl is not None and not isinstance(pl, str):
                err(f'signals.{alias}.pl 必须是字符串')
                pl = None
            if pl:
                explicit_pl.add(pl)
        else:
            chan, pl = spec, None
        if not isinstance(chan, str) or not chan:
            err(f'signals.{alias}: 通道名缺失')
            continue
        if chan not in channels:
            err(f'signals.{alias}: 通道名不存在于 channels.csv：{chan}')     # 检查 1
        sig_of[alias] = chan

    pl_table = {}                                 # alias -> {'ts_param', 'pl'}
    _n = 0
    for alias, chan in sig_of.items():
        spec = signals_raw.get(alias)
        pl = (spec.get('pl') if isinstance(spec, dict) else None) or None
        if not pl:
            while True:
                _n += 1
                pl = f'PL{_n:03d}'
                if pl not in explicit_pl:
                    break
        if pl in [v['pl'] for v in pl_table.values()]:
            err(f'signals: PL 编号重复：{pl}')
        pl_table[alias] = {'ts_param': chan, 'pl': pl}

    # ---- actions 白名单（检查 3 前置：键→别名必须已声明）
    action_keys = {}                              # 动词 -> {键: 别名}
    for verb, keys in actions_raw.items():
        if not isinstance(keys, dict) or not keys:
            err(f'actions.{verb}: 必须是非空 mapping（键 → 信号别名）')
            continue
        m = {}
        for k, alias in keys.items():
            if not isinstance(alias, str) or not alias:
                err(f'actions.{verb}.{k}: 值必须是信号别名（字符串）')
                continue
            if alias not in signals_raw:
                err(f'actions.{verb}.{k}: 信号别名未在 signals 声明：{alias}')   # 检查 2
            m[k] = alias
        action_keys[verb] = m
    for v in one_hot_raw:
        if v not in action_keys:
            err(f'one_hot 声明了未定义的动词：{v}')

    def channel_of(alias):
        return channels.get(sig_of.get(alias, ''), {}) if alias in sig_of else {}

    def write_param(alias, value, where, sid):
        """do 写值 → (别名, 值)；检查 3 的值类型约束。失败返回 None。"""
        ch = channel_of(alias)
        ctype = ch.get('type', '')
        if ctype == 'DO':
            if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
                err(f'{where} ({sid}): DO 通道 {sig_of[alias]} 写值必须 0/1，实际 {value!r}')
                return None
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                err(f'{where} ({sid}): {sig_of[alias]} 写值必须是数值，实际 {value!r}')
                return None
        return (alias, value)

    # ---- steps → paragraphs / test_points
    seen_id_at = {}
    paragraphs = []                               # [{'para_num','para_name','order','test_points'}]
    cur = None                                    # 当前段落 [para_name, tps]
    _jump_refs = []                               # (where, 字段名, 目标tp_id) —— 检查 8 用
    for i, st in enumerate(steps):
        where = f'steps[{i}]'
        if not isinstance(st, dict):
            err(f'{where}: 必须是 mapping')
            continue
        sid = st.get('id')
        if not isinstance(sid, (str, int)) or sid == '':
            err(f'{where}: 缺 id（tp_id，全表唯一）')
            continue
        sid = str(sid)
        if sid in seen_id_at:
            err(f'{where}: id 重复：{sid}（首次出现 steps[{seen_id_at[sid]}]）')   # 检查 5
        else:
            seen_id_at[sid] = i

        sec = st.get('section')
        if not isinstance(sec, str) or not sec:
            err(f'{where} ({sid}): 缺 section（段落名）')
        else:
            if cur is None or cur[0] != sec:
                cur = [sec, []]
                paragraphs.append({
                    'para_num': str(len(paragraphs)),
                    'para_name': sec,
                    'order': len(paragraphs),
                    'test_points': cur[1],
                })
        if cur is None:
            continue
        w = f'{where} ({sid})'

        # -- order：显式 override，否则 section 内出现顺序（检查 5）
        order = st.get('order')
        if order is not None and (isinstance(order, bool) or not isinstance(order, int) or order < 1):
            err(f'{w}: order override 必须是正整数，实际 {order!r}')
            order = len(cur[1]) + 1
        elif order is None:
            order = len(cur[1]) + 1

        # -- gate（缺省/'all' = 不输出 gate 键，与 executor 默认一致）
        gate = st.get('gate')
        if gate is not None and gate != 'all':
            if gate not in GATE_VALUES:
                err(f'{w}: gate 取值必须是 all|standard|full，实际 {gate!r}')
                gate = None

        # -- until
        until = st.get('until')
        if until is not None and until not in UNTIL_KINDS:
            err(f'{w}: until 取值必须是 {UNTIL_KINDS}，实际 {until!r}')

        # -- dwell_s
        dwell = st.get('dwell_s', 0)
        if isinstance(dwell, bool) or not isinstance(dwell, (int, float)) or dwell < 0:
            err(f'{w}: dwell_s 必须是非负数值，实际 {dwell!r}')
            dwell = 0

        # -- do（检查 2/3；按序编译为写参数）
        do_params = []
        for d in (st.get('do') or []):
            report_flag = False
            pairs = []                             # [(alias, value)]
            if isinstance(d, str):
                # 字符串糖："verb.key"（on→1 / off→0，仅限 DO 键）
                verb, _, key = d.partition('.')
                if verb not in action_keys:
                    err(f'{w}: do 动词未在 actions 声明：{verb}')                # 检查 3
                elif key not in action_keys[verb]:
                    err(f'{w}: do 参数键未在 actions.{verb} 声明：{key}')        # 检查 3
                else:
                    alias = action_keys[verb][key]
                    if channel_of(alias).get('type') != 'DO':
                        err(f'{w}: do 字符串糖仅支持 DO 键：{verb}.{key}')
                    elif key not in ('on', 'off'):
                        err(f'{w}: do 字符串糖的键必须是 on/off，实际 {key!r}')
                    else:
                        p = write_param(alias, 1 if key == 'on' else 0, w, sid)
                        if p:
                            pairs.append(p)
            elif isinstance(d, dict):
                for k, v in d.items():
                    if k == '_report':
                        if not isinstance(v, bool):
                            err(f'{w}: do._report 必须是布尔')
                        report_flag = bool(v)
                        continue
                    verb, _, key = k.partition('.')
                    if not key or verb not in action_keys:
                        err(f'{w}: do 动词未在 actions 声明：{verb!r}')         # 检查 3
                        continue
                    if key not in action_keys[verb]:
                        err(f'{w}: do 参数键未在 actions.{verb} 声明：{key!r}')  # 检查 3
                        continue
                    alias = action_keys[verb][key]
                    p = write_param(alias, v, w, sid)
                    if p:
                        pairs.append(p)
            else:
                err(f'{w}: do 条目必须是字符串或 mapping，实际 {type(d).__name__}')
            for alias, value in pairs:
                do_params.append({
                    'param_link': pl_table[alias]['pl'],
                    'nominal': value,
                    'display': report_flag,
                    'report': report_flag,
                })

        # -- one_hot 互斥（规格 §4：一热一冷）
        for verb in one_hot_raw:
            keys = action_keys.get(verb, {})
            hot = {k for k in keys
                   for d in (st.get('do') or [])
                   if isinstance(d, dict) and k in d and d[k] == 1}
            if len(hot) > 1:
                err(f'{w}: one_hot 动作 {verb} 同点多个键=1：{hot}')

        # -- judge（检查 2/4）
        judge_params = []
        for j in (st.get('judge') or []):
            if not isinstance(j, dict):
                err(f'{w}: judge 条目必须是 mapping，实际 {type(j).__name__}')
                continue
            alias = j.get('sig')
            if not isinstance(alias, str) or alias not in signals_raw:
                err(f'{w}: judge 引用了未声明的信号别名：{alias!r}')           # 检查 2
                continue
            ch = channel_of(alias)
            ctype = ch.get('type', '')
            kinds = [k for k in ('is', 'in', 'ref', 'expect_text') if k in j]
            if len(kinds) != 1:
                err(f'{w}: judge[{alias}] 必须恰好含 is|in|ref|expect_text 之一，实际 {kinds}')
                continue
            stab = j.get('stab_s', 0)
            if isinstance(stab, bool) or not isinstance(stab, (int, float)) or stab < 0:
                err(f'{w}: judge[{alias}].stab_s 必须是非负数值，实际 {stab!r}')
                stab = 0
            if 'ref' in j or 'expect_text' in j:
                # 仅记录（规格 §3.2 ref:true / expect_text 注记）
                judge_params.append({'param_link': pl_table[alias]['pl'],
                                     'display': True, 'report': True})
                continue
            if 'is' in j:
                v = j['is']
                if v not in (0, 1) or isinstance(v, bool):
                    err(f'{w}: judge[{alias}].is 必须是 0/1，实际 {v!r}')       # 检查 4
                    continue
                if ctype not in ('DI', 'DO', ''):
                    err(f'{w}: judge[{alias}] 是 {ctype or "未知"} 通道，is 判定仅用于离散通道')
                    continue
                lo = hi = v
            else:  # 'in'
                iv = j['in']
                if (not isinstance(iv, list)) or len(iv) != 2 or \
                        any(x is not None and (isinstance(x, bool) or not isinstance(x, (int, float))) for x in iv):
                    err(f'{w}: judge[{alias}].in 必须是 [lo, hi]（可含 null），实际 {iv!r}')
                    continue
                lo, hi = iv
                if ctype in ('DI', 'DO'):
                    if lo is None or hi is None or lo != hi or lo not in (0, 1):
                        err(f'{w}: judge[{alias}] 离散通道区间判定必须是 [v, v]（v∈0/1），实际 {iv!r}')  # 检查 4
                        continue
                else:
                    # AI 区间：工程单位量界检查（单位错配的硬信号：V 值给 mA 通道 → 越量程）
                    for bound, tag in ((lo, 'lo'), (hi, 'hi')):
                        if bound is None:
                            continue
                        lo_r, hi_r = ch.get('lo'), ch.get('hi')
                        if lo_r is not None and hi_r is not None and not (lo_r <= bound <= hi_r):
                            err(f'{w}: judge[{alias}] 区间 {tag}={bound} 超出通道工程量程 '
                                f'[{lo_r}, {hi_r}] {ch.get("unit") or "?"}（单位错配？）')   # 检查 4
            param = {'param_link': pl_table[alias]['pl']}
            if 'is' in j or 'in' in j:
                if lo is not None:
                    param['low_lim'] = lo
                if hi is not None:
                    param['high_lim'] = hi
                if stab:
                    param['stability_s'] = stab
                # 显式 display/report（机械转换保真：原 JSON 冗余显式键也原样保留；
                # 缺省不输出 → _parse_procedure 默认 display/report=True，语义不变）
                for flag in ('display', 'report'):
                    if flag in j:
                        if not isinstance(j[flag], bool):
                            err(f'{w}: judge[{alias}].{flag} 必须是布尔，实际 {j[flag]!r}')
                        else:
                            param[flag] = j[flag]
            judge_params.append(param)

        # -- record（检查 2）
        record_params = []
        for alias in (st.get('record') or []):
            if not isinstance(alias, str) or alias not in signals_raw:
                err(f'{w}: record 引用了未声明的信号别名：{alias!r}')          # 检查 2
                continue
            record_params.append({'param_link': pl_table[alias]['pl'],
                                  'display': True, 'report': True})

        # -- 组装 tp（键序对齐原 canonical JSON，便于 diff 审阅）
        tp = {'tp_id': sid, 'order': order}
        if isinstance(st.get('point'), str) and st['point']:
            tp['point'] = st['point']
        if gate:
            tp['gate'] = gate
        tp['duration_s'] = dwell
        tp['pause'] = bool(st.get('pause', False))
        if 'max_time_s' in st:
            mt = st['max_time_s']
            if isinstance(mt, bool) or not isinstance(mt, (int, float)):
                err(f'{w}: max_time_s 必须是数值（秒，-1=无限制），实际 {mt!r}')
            else:
                tp['max_time_s'] = mt
        stab_tp = st.get('stability_s', 0)
        if isinstance(stab_tp, bool) or not isinstance(stab_tp, (int, float)) or stab_tp < 0:
            err(f'{w}: stability_s 必须是非负数值，实际 {stab_tp!r}')
            stab_tp = 0
        tp['stability_s'] = stab_tp
        if until:
            tp['until'] = until
        tp['msg'] = str(st.get('msg') or '')
        if st.get('txt'):
            tp['txt'] = str(st['txt'])
        if st.get('stop_direction'):
            tp['stop_direction'] = str(st['stop_direction'])
        # -- on_pass_jump / on_fail_jump（WP6，照 标准试验台 Branching 表；
        #    形态与 framework/procedure.py 的 TestPoint 同名声明一致）
        for _jf in ('on_pass_jump', 'on_fail_jump'):
            jspec = st.get(_jf)
            if jspec is None:
                continue
            jump = None
            if isinstance(jspec, str):
                if not jspec.strip():
                    err(f'{w}: {_jf} 不能是空字符串（要跳转请给 tp_id，不跳转就不声明）')
                else:
                    jump = {'tp_id': jspec.strip(), 'message': ''}
            elif isinstance(jspec, dict):
                jt = str(jspec.get('tp_id') or '').strip()
                if not jt:
                    err(f'{w}: {_jf} 缺 tp_id：{jspec!r}')
                else:
                    jump = {'tp_id': jt, 'message': str(jspec.get('message') or '')}
            else:
                err(f'{w}: {_jf} 必须是字符串(tp_id)或 mapping，实际 {type(jspec).__name__}')
            if jump is not None:
                tp[_jf] = jump
                # 目标存在性（检查 8）在全部步解析完后统一做：
                # 目标可能**后于**声明处出现（前向引用合法）。
                _jump_refs.append((w, _jf, jump['tp_id']))
        tp['params'] = do_params + judge_params + record_params
        cur[1].append(tp)

    # ---- 检查 8（WP6，fail-closed）：跳转目标必须存在
    #   目标 tp_id 不在 `id` 全集 ⇒ 拒绝编译。理由见模块 docstring 的
    #   WP6 扩展段（"永远跳不成的跳转"不能混进运行时）。
    for _w, _jf, _tgt in _jump_refs:
        if _tgt not in seen_id_at:
            err(f'{_w}: {_jf} 目标 tp_id 不存在：{_tgt!r}（检查 8）')

    if errs:
        raise ProcedureYAMLError(path, errs)

    # ---- 组装 procedure dict
    meta = {}
    if pid:
        meta['procedure_id'] = pid
    if sheet.get('equipment'):
        meta['equipment'] = str(sheet['equipment'])
    if sheet.get('doc_rev'):
        meta['doc_number'] = str(sheet.get('doc') or '')
        meta['doc_rev'] = str(sheet['doc_rev'])
    elif sheet.get('doc'):
        # 规格 §3：单 doc 字符串按 "… Rev…" 拆分
        m = re.search(r'\s+Rev[\.\s]', str(sheet['doc']))
        if m:
            meta['doc_number'] = str(sheet['doc'])[:m.start()]
            meta['doc_rev'] = str(sheet['doc'])[m.start() + 1:]
        else:
            meta['doc_number'] = str(sheet['doc'])
            meta['doc_rev'] = ''
    if sheet.get('description'):
        meta['description'] = str(sheet['description'])
    if sheet.get('bench'):
        meta['bench'] = list(sheet['bench'])

    parameter_links = {v['pl']: {'alias': alias, 'ts_param': v['ts_param']}
                       for alias, v in pl_table.items()}
    out = {
        'meta': meta,
        'mode': mode,
        'parameter_links': parameter_links,
        'paragraphs': paragraphs,
    }
    if sheet.get('note'):
        out['_note'] = str(sheet['note'])
    if source and sha1:
        utc = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        out['_compiled_from'] = f'{source} @ {sha1[:8]} @ {utc}'
    return out


def compile_procedure_file(yaml_path: str, profile_dir: str = None) -> dict:
    """装载路径入口：YAML 文件 + 档案 channels.csv → canonical procedure dict（含 _compiled_from）。

    profile_dir 缺省 = yaml 所在目录的上一级（约定 <profile>/procedures/<id>.yaml）。
    """
    if profile_dir is None:
        profile_dir = os.path.dirname(os.path.dirname(os.path.abspath(yaml_path)))
    channels = load_channel_table(profile_dir, path=yaml_path)
    sheet = load_yaml_file(yaml_path)
    sha = _sha1_file(yaml_path)
    return compile_work_step_sheet(sheet, channels, path=yaml_path,
                                   source=os.path.basename(yaml_path), sha1=sha)


def compile_to_json(yaml_path: str, out_json: str = None, profile_dir: str = None) -> str:
    """规格 §5-6：把编译产物写入 procedures/<id>.json（_compiled_from 已注入）。

    out_json 缺省 = 与 yaml 同名的同目录 .json。返回实际写入路径。
    """
    data = compile_procedure_file(yaml_path, profile_dir)
    if out_json is None:
        out_json = os.path.splitext(yaml_path)[0] + '.json'
    with io.open(out_json, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
    return out_json


# ---------------------------------------------------------------- CLI

def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description='测试工步表 YAML → canonical JSON 编译器（docs/13 v0.1）')
    ap.add_argument('yaml', help='工步表 .yaml/.yml 路径')
    ap.add_argument('--profile', help='档案目录（缺省 = yaml 所在目录的上一级）')
    ap.add_argument('--write', action='store_true', help='落盘编译产物（同目录 <id>.json）')
    args = ap.parse_args(argv)

    out = None
    try:
        if args.write:
            out = compile_to_json(args.yaml, profile_dir=args.profile)
        else:
            data = compile_procedure_file(args.yaml, profile_dir=args.profile)
    except ProcedureYAMLError as e:
        print(e)
        return 2
    if args.write:
        print(f'OK  编译产物已写入：{out}')
        return 0
    n_para = len(data['paragraphs'])
    n_tp = sum(len(p['test_points']) for p in data['paragraphs'])
    n_par = sum(len(tp['params']) for p in data['paragraphs'] for tp in p['test_points'])
    print(f'OK  {data.get("meta", {}).get("procedure_id", "?")}: '
          f'{n_para} 段 / {n_tp} tp / {n_par} 参数（7 项检查全过，未落盘；--write 写 JSON）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
