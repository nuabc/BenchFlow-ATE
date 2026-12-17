# -*- coding: utf-8 -*-
"""Phase 2 — 零代码可视化测试流程编排引擎（Procedure Builder）+ Excel/CSV 导入导出 + 单步试跑。

设计目标：
1. 让不懂 JSON/YAML/ParameterLinks 的测试工程师也能像填表格一样编排测试步骤；
2. 扁平步骤（steps）与框架原生 `procedures.json`（parameter_links + paragraphs + test_points）
   100% 同源互通：保存后直接可被 `ProcedureEngine` / `Executor` / `P13` 执行并出报告；
3. 原生支持 UTF-8-SIG CSV 模板导入导出（Windows Excel 双击直接打开无乱码，零第三方依赖）；
4. 单步试跑（Dry Run）：支持纯仿真或受保护真机试跑，结束自动恢复输出通道安全态（safe_state）。
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import time
from typing import Optional

from framework import backup as backup_tools
from framework.channel import load_channels
from framework.driver_base import SimulatedDriver
from framework.driver_multibus import MultiBusDriver
from framework.procedure import UNTIL_KINDS

PROC_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$')
STEP_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$')

CSV_HEADERS = [
    '步骤号', '分组', '指令说明', '时长s', '稳态s', '人工确认', '结束条件',
    '输出动作(通道=值;...)', '判定项(通道:下限~上限@标称;...)', 'PASS跳转', 'FAIL跳转',
]


def _opt_float(val) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if s == '':
        return None
    return float(s)


def _to_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or '').strip().lower() in ('1', 'true', 'yes', 'y', 'on', '是')


def _channel_matches(ch_ref: str, known_channels: dict) -> bool:
    """支持精确通道名，或 `CH{n}` 模板名匹配通道表里的 `CH0`..`CHN`。"""
    ref = str(ch_ref or '').strip()
    if not ref:
        return False
    if ref in known_channels:
        return True
    if '{n}' in ref:
        pat = re.compile('^' + re.escape(ref).replace(r'\{n\}', r'\d+') + '$')
        return any(pat.match(k) for k in known_channels)
    return False


def _resolve_channel_obj(ch_ref: str, known_channels: dict, station_idx: int = 0):
    ref = str(ch_ref or '').strip()
    if ref in known_channels:
        return known_channels[ref]
    if '{n}' in ref:
        cand = ref.replace('{n}', str(station_idx))
        if cand in known_channels:
            return known_channels[cand]
        pat = re.compile('^' + re.escape(ref).replace(r'\{n\}', r'\d+') + '$')
        for k, obj in known_channels.items():
            if pat.match(k):
                return obj
    return None


def _normalize_step(raw: dict, idx: int) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f'第 {idx + 1} 步必须是对象')
    step_id = str(raw.get('step_id') or f'1-{idx + 1}').strip()
    if not STEP_ID_RE.match(step_id):
        raise ValueError(f'第 {idx + 1} 步步骤号不合法: {step_id!r}')
    group = str(raw.get('group') or 'DEFAULT').strip() or 'DEFAULT'
    msg = str(raw.get('msg') or '').strip()
    duration_s = float(raw.get('duration_s', 0) or 0)
    if duration_s < 0:
        raise ValueError(f'步骤 {step_id} 时长不能为负数')
    stability_s = float(raw.get('stability_s', 0) or 0)
    if stability_s < 0:
        raise ValueError(f'步骤 {step_id} 稳态时间不能为负数')
    pause = _to_bool(raw.get('pause', False))
    until = str(raw.get('until') or ('MANUAL_NEXT' if pause else 'ALWAYS')).strip().upper()
    if until not in UNTIL_KINDS:
        raise ValueError(f'步骤 {step_id} 结束条件不合法: {until!r}（可选 {UNTIL_KINDS}）')
    stop_dir = str(raw.get('stop_direction') or '').strip().lower()
    if stop_dir not in ('', 'up', 'down'):
        raise ValueError(f'步骤 {step_id} stop_direction 仅允许空 / up / down')

    actions = []
    for a in (raw.get('actions') or []):
        if not isinstance(a, dict):
            continue
        ch = str(a.get('channel') or '').strip()
        if not ch:
            continue
        val = _opt_float(a.get('value'))
        if val is None:
            raise ValueError(f'步骤 {step_id} 输出动作 {ch} 缺少数值')
        actions.append({'channel': ch, 'value': val})

    checks = []
    for c in (raw.get('checks') or []):
        if not isinstance(c, dict):
            continue
        ch = str(c.get('channel') or '').strip()
        if not ch:
            continue
        lo = _opt_float(c.get('low_lim'))
        hi = _opt_float(c.get('high_lim'))
        nom = _opt_float(c.get('nominal'))
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(f'步骤 {step_id} 判定项 {ch} 下限({lo}) 大于 上限({hi})')
        checks.append({
            'channel': ch,
            'nominal': nom,
            'low_lim': lo,
            'high_lim': hi,
            'display': _to_bool(c.get('display', True)),
            'report': _to_bool(c.get('report', True)),
            'stability_s': float(c.get('stability_s', stability_s) or 0),
        })

    return {
        'step_id': step_id,
        'group': group,
        'msg': msg,
        'duration_s': duration_s,
        'stability_s': stability_s,
        'pause': pause,
        'until': until,
        'stop_direction': stop_dir,
        'on_pass_jump': str(raw.get('on_pass_jump') or '').strip(),
        'on_fail_jump': str(raw.get('on_fail_jump') or '').strip(),
        'actions': actions,
        'checks': checks,
    }


def steps_to_procedure_dict(meta: dict, steps: list[dict], known_channels: dict = None,
                            mode: str = 'AUTO') -> dict:
    """将扁平步骤列表编译为框架原生 `procedures.json` 单条工序对象（含校验）。"""
    if not isinstance(meta, dict):
        raise ValueError('meta 必须是对象')
    pid = str(meta.get('procedure_id') or '').strip()
    if not PROC_ID_RE.match(pid):
        raise ValueError(f'工序 ID 不合法: {pid!r}（只允许字母/数字开头，含 . _ -）')
    if not isinstance(steps, list) or not steps:
        raise ValueError('工序至少需要 1 个测试步骤')
    mode_u = str(mode or 'AUTO').strip().upper()
    if mode_u not in ('AUTO', 'STEP'):
        raise ValueError(f'工序模式仅允许 AUTO / STEP（收到 {mode!r}）')

    norm_steps = [_normalize_step(s, i) for i, s in enumerate(steps)]
    all_step_ids = [s['step_id'] for s in norm_steps]
    if len(set(all_step_ids)) != len(all_step_ids):
        raise ValueError('存在重复的步骤号（step_id），请确保每步唯一')

    # 跳转目标校验（fail-closed）
    step_id_set = set(all_step_ids)
    for s in norm_steps:
        for fld in ('on_pass_jump', 'on_fail_jump'):
            tgt = s[fld]
            if tgt and tgt not in step_id_set:
                raise ValueError(f"步骤 {s['step_id']} 的 {fld} 引用了不存在的步骤号: {tgt!r}")

    # 通道引用校验（有通道表时 fail-closed）
    if known_channels:
        for s in norm_steps:
            for item in s['actions'] + s['checks']:
                if not _channel_matches(item['channel'], known_channels):
                    raise ValueError(f"步骤 {s['step_id']} 引用了档案中不存在的通道: {item['channel']!r}")

    # 自动生成 parameter_links（PL001..PLN）
    ch_to_pl: dict[str, str] = {}
    param_links: dict[str, dict] = {}

    def get_pl(ch_name: str) -> str:
        if ch_name not in ch_to_pl:
            pl_id = f'PL{len(ch_to_pl) + 1:03d}'
            ch_to_pl[ch_name] = pl_id
            alias = re.sub(r'^([A-Z]+_CH(?:\d+|\{n\})_)', '', ch_name) or ch_name
            param_links[pl_id] = {'alias': alias, 'ts_param': ch_name}
        return ch_to_pl[ch_name]

    # 按相邻同 group 聚合成 paragraphs
    paragraphs: list[dict] = []
    cur_group = None
    cur_para = None
    for s in norm_steps:
        if s['group'] != cur_group:
            cur_group = s['group']
            p_idx = len(paragraphs)
            cur_para = {
                'para_num': str(p_idx + 1),
                'para_name': cur_group,
                'order': p_idx,
                'test_points': [],
            }
            paragraphs.append(cur_para)

        params = []
        for a in s['actions']:
            params.append({
                'param_link': get_pl(a['channel']),
                'nominal': a['value'],
                'display': False,
                'report': False,
            })
        for c in s['checks']:
            p_entry = {
                'param_link': get_pl(c['channel']),
                'display': c['display'],
                'report': c['report'],
            }
            if c['nominal'] is not None:
                p_entry['nominal'] = c['nominal']
            if c['low_lim'] is not None:
                p_entry['low_lim'] = c['low_lim']
            if c['high_lim'] is not None:
                p_entry['high_lim'] = c['high_lim']
            if c['stability_s'] > 0:
                p_entry['stability_s'] = c['stability_s']
            params.append(p_entry)

        tp = {
            'tp_id': s['step_id'],
            'order': len(cur_para['test_points']),
            'duration_s': s['duration_s'],
            'pause': s['pause'],
            'max_time_s': s['duration_s'] if s['duration_s'] > 0 else -1,
            'stability_s': s['stability_s'],
            'until': s['until'],
            'msg': s['msg'] or f"[ {'OPERATOR' if s['pause'] else 'ATS'} ] {s['group']} {s['step_id']}",
            'params': params,
        }
        if s['stop_direction']:
            tp['stop_direction'] = s['stop_direction']
        if s['on_pass_jump']:
            tp['on_pass_jump'] = {'tp_id': s['on_pass_jump'], 'message': ''}
        if s['on_fail_jump']:
            tp['on_fail_jump'] = {'tp_id': s['on_fail_jump'], 'message': ''}
        cur_para['test_points'].append(tp)

    return {
        'meta': {
            'procedure_id': pid,
            'equipment': str(meta.get('equipment') or '').strip(),
            'doc_number': str(meta.get('doc_number') or '').strip(),
            'doc_rev': str(meta.get('doc_rev') or '1.0').strip(),
            'description': str(meta.get('description') or pid).strip(),
        },
        'mode': mode_u,
        'parameter_links': param_links,
        'paragraphs': paragraphs,
    }


def procedure_dict_to_steps(proc: dict, known_channels: dict = None) -> dict:
    """将原生 `procedures.json` 单条工序对象反解为扁平步骤结构（供可视化编辑与 CSV 导出）。"""
    meta = dict(proc.get('meta') or {})
    plinks = proc.get('parameter_links') or {}
    known = known_channels or {}
    steps = []

    for para in (proc.get('paragraphs') or []):
        gname = str(para.get('para_name') or para.get('para_num') or 'DEFAULT')
        for tp in (para.get('test_points') or []):
            actions = []
            checks = []
            for p in (tp.get('params') or []):
                pl = plinks.get(p.get('param_link') or '') or {}
                ch_name = str(pl.get('ts_param') or p.get('param_link') or '').strip()
                if not ch_name:
                    continue
                ch_obj = _resolve_channel_obj(ch_name, known)
                is_out = (ch_obj.channel_type in ('DO', 'AO', 'VAO')
                          if ch_obj is not None
                          else ch_name.startswith(('DO_', 'AO_', 'VAO_')))
                # P1-12：仅非展示/非报告的纯命令参数归为输出动作；带 display/report 的输出通道回读保留为判定项
                is_cmd_only = not bool(p.get('display', False)) and not bool(p.get('report', False))
                if is_out and is_cmd_only and p.get('low_lim') is None and p.get('high_lim') is None and p.get('nominal') is not None:
                    actions.append({'channel': ch_name, 'value': float(p['nominal'])})
                else:
                    checks.append({
                        'channel': ch_name,
                        'nominal': p.get('nominal'),
                        'low_lim': p.get('low_lim'),
                        'high_lim': p.get('high_lim'),
                        'display': bool(p.get('display', True)),
                        'report': bool(p.get('report', True)),
                        'stability_s': float(p.get('stability_s', 0) or 0),
                    })
            pj = tp.get('on_pass_jump')
            fj = tp.get('on_fail_jump')
            steps.append({
                'step_id': str(tp.get('tp_id') or f'step-{len(steps) + 1}'),
                'group': gname,
                'msg': str(tp.get('msg') or ''),
                'duration_s': float(tp.get('duration_s', 0) or 0),
                'stability_s': float(tp.get('stability_s', 0) or 0),
                'pause': bool(tp.get('pause', False)),
                'until': str(tp.get('until') or ('MANUAL_NEXT' if tp.get('pause') else 'ALWAYS')),
                'stop_direction': str(tp.get('stop_direction') or ''),
                'on_pass_jump': str(pj.get('tp_id', '') if isinstance(pj, dict) else (pj or '')),
                'on_fail_jump': str(fj.get('tp_id', '') if isinstance(fj, dict) else (fj or '')),
                'actions': actions,
                'checks': checks,
            })

    return {
        'meta': meta,
        'mode': str(proc.get('mode') or 'AUTO'),
        'steps': steps,
    }


# ─────────────────── Excel 友好 UTF-8-SIG CSV 导入导出 ───────────────────

def _fmt_num(v) -> str:
    if v is None:
        return ''
    try:
        return f'{float(v):.6g}'
    except (TypeError, ValueError):
        return str(v)


def _fmt_actions(actions: list[dict]) -> str:
    return ';'.join(f"{a['channel']}={_fmt_num(a['value'])}" for a in (actions or []) if a.get('channel'))


def _fmt_checks(checks: list[dict]) -> str:
    parts = []
    for c in (checks or []):
        ch = c.get('channel')
        if not ch:
            continue
        lo = _fmt_num(c.get('low_lim'))
        hi = _fmt_num(c.get('high_lim'))
        nom = '' if c.get('nominal') is None else f"@{_fmt_num(c['nominal'])}"
        parts.append(f'{ch}:{lo}~{hi}{nom}')
    return ';'.join(parts)


def _parse_actions_cell(text: str, row_no: int) -> list[dict]:
    out = []
    for tok in re.split(r'[;；]', str(text or '').strip()):
        tok = tok.strip()
        if not tok:
            continue
        if '=' not in tok:
            raise ValueError(f'第 {row_no} 行输出动作格式错误（应为 通道=值）：{tok!r}')
        ch, val_s = tok.split('=', 1)
        vs = val_s.strip().lower()
        if vs in ('true', 'on', 'yes', '是'):
            val = 1.0
        elif vs in ('false', 'off', 'no', '否'):
            val = 0.0
        else:
            val = float(val_s.strip())
        out.append({'channel': ch.strip(), 'value': val})
    return out


def _parse_checks_cell(text: str, row_no: int) -> list[dict]:
    out = []
    for tok in re.split(r'[;；]', str(text or '').strip()):
        tok = tok.strip()
        if not tok:
            continue
        if ':' not in tok and '：' not in tok:
            out.append({'channel': tok, 'nominal': None, 'low_lim': None, 'high_lim': None,
                        'display': True, 'report': True})
            continue
        ch, spec = re.split(r'[:：]', tok, maxsplit=1)
        ch = ch.strip()
        nom = None
        if '@' in spec:
            spec, nom_s = spec.split('@', 1)
            nom = _opt_float(nom_s)
        lo = hi = None
        if '~' in spec:
            lo_s, hi_s = spec.split('~', 1)
            lo = _opt_float(lo_s)
            hi = _opt_float(hi_s)
        elif spec.strip():
            raise ValueError(f'第 {row_no} 行判定项限值格式错误（应为 通道:下限~上限@标称）：{tok!r}')
        out.append({
            'channel': ch,
            'nominal': nom,
            'low_lim': lo,
            'high_lim': hi,
            'display': True,
            'report': True,
        })
    return out


def steps_to_csv(steps: list[dict]) -> str:
    """导出为带 UTF-8 BOM 的 CSV（Excel 双击直接正常显示中文）。"""
    buf = io.StringIO()
    buf.write('\ufeff')
    w = csv.writer(buf, lineterminator='\r\n')
    w.writerow(CSV_HEADERS)
    for s in (steps or []):
        w.writerow([
            s.get('step_id', ''),
            s.get('group', 'DEFAULT'),
            s.get('msg', ''),
            s.get('duration_s', 0),
            s.get('stability_s', 0),
            '是' if s.get('pause') else '否',
            s.get('until', 'ALWAYS'),
            _fmt_actions(s.get('actions') or []),
            _fmt_checks(s.get('checks') or []),
            s.get('on_pass_jump', ''),
            s.get('on_fail_jump', ''),
        ])
    return buf.getvalue()


def csv_to_steps(csv_text: str) -> list[dict]:
    """解析 Excel/CSV 模板为标准化扁平步骤列表。"""
    text = str(csv_text or '').lstrip('\ufeff')
    if not text.strip():
        raise ValueError('CSV 内容为空')
    rdr = csv.DictReader(io.StringIO(text))
    if not rdr.fieldnames or '步骤号' not in rdr.fieldnames:
        raise ValueError('CSV 缺少必需列「步骤号」（请使用导出的模板表头）')
    steps = []
    for idx, row in enumerate(rdr, start=2):
        if not any(str(v or '').strip() for v in row.values()):
            continue
        act_col = row.get('输出动作(通道=值;...)') or row.get('输出动作') or ''
        chk_col = row.get('判定项(通道:下限~上限@标称;...)') or row.get('判定项') or ''
        raw_step = {
            'step_id': (row.get('步骤号') or '').strip(),
            'group': (row.get('分组') or 'DEFAULT').strip(),
            'msg': (row.get('指令说明') or '').strip(),
            'duration_s': _opt_float(row.get('时长s')) or 0.0,
            'stability_s': _opt_float(row.get('稳态s')) or 0.0,
            'pause': _to_bool(row.get('人工确认')),
            'until': (row.get('结束条件') or '').strip(),
            'actions': _parse_actions_cell(act_col, idx),
            'checks': _parse_checks_cell(chk_col, idx),
            'on_pass_jump': (row.get('PASS跳转') or '').strip(),
            'on_fail_jump': (row.get('FAIL跳转') or '').strip(),
        }
        steps.append(_normalize_step(raw_step, len(steps)))
    if not steps:
        raise ValueError('CSV 中没有任何有效步骤行')
    return steps


# ─────────────────── 档案级工序读写（支持任意 profile） ───────────────────

def _proc_file(profile_dir: str) -> str:
    return os.path.join(profile_dir, 'procedures', 'procedures.json')


def _load_profile_channels(profile_dir: str) -> dict:
    csvp = os.path.join(profile_dir, 'channels.csv')
    if not os.path.isfile(csvp):
        return {}
    try:
        return load_channels(csvp)
    except Exception:
        return {}


def list_profile_procedures(profile_dir: str) -> dict:
    """读取指定档案下的全部工序（扁平化视图）及可用输入/输出通道列表。"""
    known = _load_profile_channels(profile_dir)
    out_chs = [{'name': c.name, 'type': c.channel_type, 'desc': c.description, 'unit': c.unit}
               for c in known.values() if c.channel_type in ('DO', 'AO', 'VAO')]
    in_chs = [{'name': c.name, 'type': c.channel_type, 'desc': c.description, 'unit': c.unit,
               'low_range': c.low_range, 'high_range': c.high_range}
              for c in known.values() if c.channel_type in ('AI', 'DI', 'CE')]

    pf = _proc_file(profile_dir)
    raw_list = []
    if os.path.isfile(pf):
        with io.open(pf, encoding='utf-8') as f:
            data = json.load(f)
        raw_list = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])

    procs = [procedure_dict_to_steps(p, known) for p in raw_list if isinstance(p, dict)]
    return {
        'procedures': procs,
        'output_channels': out_chs,
        'input_channels': in_chs,
        'until_kinds': list(UNTIL_KINDS),
    }


def save_profile_procedure(profile_dir: str, meta: dict, steps: list[dict],
                           mode: str = 'AUTO') -> dict:
    """校验、编译并原子保存单条工序到 `profiles/<name>/procedures/procedures.json`。"""
    known = _load_profile_channels(profile_dir)
    compiled = steps_to_procedure_dict(meta, steps, known_channels=known or None, mode=mode)
    pid = compiled['meta']['procedure_id']

    pdir = os.path.join(profile_dir, 'procedures')
    os.makedirs(pdir, exist_ok=True)
    pf = _proc_file(profile_dir)
    existing = []
    if os.path.isfile(pf):
        with io.open(pf, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, list):
            existing = [x for x in data if isinstance(x, dict)]
        elif isinstance(data, dict):
            # P1-11：兼容单对象格式 procedures.json，不静默丢弃原工序
            existing = [data]

    replaced = False
    for i, item in enumerate(existing):
        if str((item.get('meta') or {}).get('procedure_id') or '') == pid:
            existing[i] = compiled
            replaced = True
            break
    if not replaced:
        existing.append(compiled)

    tmp = pf + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)
    if os.path.isfile(pf):
        backup_tools.snapshot(pf, reason='procedure-builder')
    os.replace(tmp, pf)
    return {'ok': True, 'procedure_id': pid, 'replaced': replaced,
            'steps_count': len(steps), 'procedure': procedure_dict_to_steps(compiled, known)}


def delete_profile_procedure(profile_dir: str, procedure_id: str) -> dict:
    pid = str(procedure_id or '').strip()
    if not pid:
        raise ValueError('缺少 procedure_id')
    pf = _proc_file(profile_dir)
    if not os.path.isfile(pf):
        raise ValueError(f'工序 {pid} 不存在')
    with io.open(pf, encoding='utf-8') as f:
        data = json.load(f)
    if isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = [x for x in data if isinstance(x, dict)]
    else:
        raise ValueError('procedures.json 格式异常')
    kept = [x for x in items if str((x.get('meta') or {}).get('procedure_id') or '') != pid]
    if len(kept) == len(items):
        raise ValueError(f'工序 {pid} 不存在')
    tmp = pf + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump(kept, f, ensure_ascii=False, indent=2)
    backup_tools.snapshot(pf, reason='procedure-delete')
    os.replace(tmp, pf)
    return {'ok': True, 'deleted': pid, 'remaining': len(kept)}


# ─────────────────── 单步试跑（Dry Run，带自动安全复位） ───────────────────

def dry_run_step(profile_dir: str, step: dict, mode: str = 'simulated',
                 confirm_write: bool = False, settle_ms: int = 100,
                 auto_safe: bool = True) -> dict:
    """对单个测试步骤执行即时试跑：下发输出动作 → 短暂稳定 → 读判定通道并判 PASS/FAIL → 自动复位安全态。"""
    norm = _normalize_step(step, 0)
    run_mode = str(mode or 'simulated').lower()
    if run_mode not in ('simulated', 'live'):
        raise ValueError(f'试跑模式仅允许 simulated / live（收到 {mode!r}）')
    if run_mode == 'live' and norm['actions'] and not confirm_write:
        raise ValueError('真机单步试跑含输出动作，必须 confirm_write=true')

    known = _load_profile_channels(profile_dir)
    if not known:
        raise ValueError('该档案通道表为空，请先在「设备接入」生成或填写通道表')

    t0 = time.monotonic()
    if run_mode == 'live' and os.path.isfile(os.path.join(profile_dir, 'devices.json')):
        drv = MultiBusDriver()
        drv.init({'profile_dir': profile_dir, 'channels': list(known.values())})
    elif run_mode == 'live':
        raise ValueError('真机单步试跑需要先在档案中配置 devices.json（请先保存设备接入 2.0）')
    else:
        drv = SimulatedDriver()
        drv.init({'channels': list(known.values())})

    actions_done = []
    written_objs = []
    checks_result = []
    restore_failed = []
    safe_restored = False
    try:
        # 1) 下发输出动作
        for a in norm['actions']:
            ch = _resolve_channel_obj(a['channel'], known)
            if ch is None:
                raise ValueError(f"找不到输出通道: {a['channel']}")
            drv.write(ch, a['value'])
            written_objs.append(ch)
            actions_done.append({'channel': ch.name, 'value': a['value'], 'ok': True})

        # 2) 短暂稳态等待（上限 3 秒，防止阻塞 HTTP 请求）
        wait_ms = max(0, min(3000, int(settle_ms or 0)))
        if wait_ms > 0:
            time.sleep(wait_ms / 1000.0)

        # 3) 读取并判定所有检查项
        all_pass = True
        for c in norm['checks']:
            ch = _resolve_channel_obj(c['channel'], known)
            if ch is None:
                raise ValueError(f"找不到输入通道: {c['channel']}")
            raw, val = drv.read_with_raw(ch)
            passed = True
            reasons = []
            if val is None:
                passed = False
                reasons.append('无有效读数')
            else:
                num_v = float(val)
                if c['low_lim'] is not None and num_v < c['low_lim']:
                    passed = False
                    reasons.append(f'低于下限 {c["low_lim"]}')
                if c['high_lim'] is not None and num_v > c['high_lim']:
                    passed = False
                    reasons.append(f'高于上限 {c["high_lim"]}')
            if not passed:
                all_pass = False
            checks_result.append({
                'channel': ch.name,
                'raw': raw,
                'value': val,
                'unit': ch.unit,
                'nominal': c['nominal'],
                'low_lim': c['low_lim'],
                'high_lim': c['high_lim'],
                'passed': passed,
                'reason': '；'.join(reasons) if reasons else 'PASS',
            })
    finally:
        # 4) 自动安全复位：如实记录失败项，绝不虚报 safe_restored=True（DSH P1-7）
        if auto_safe and written_objs:
            for ch in written_objs:
                try:
                    safe_v = ch.safe_state if ch.safe_state is not None else (False if ch.is_digital else 0.0)
                    drv.write(ch, safe_v)
                except Exception as re_exc:
                    restore_failed.append({'channel': ch.name, 'error': str(re_exc)})
            safe_restored = (len(restore_failed) == 0)
        drv.close()

    return {
        'ok': True,
        'step_id': norm['step_id'],
        'mode': run_mode,
        'passed': all_pass and not restore_failed,
        'actions_done': actions_done,
        'checks_result': checks_result,
        'safe_restored': safe_restored,
        'restore_failed': restore_failed,
        'elapsed_ms': int((time.monotonic() - t0) * 1000),
    }
