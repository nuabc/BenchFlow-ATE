# -*- coding: utf-8 -*-
"""设备接入 2.0 — 硬件模块积木库加载、校验与 `devices.json → channels.csv` 幂等编译器。

融合三大现代开源模式：
1. PyMeasure：传输总线（buses）与设备协议（catalog）分离；
2. OpenTAP：逻辑角色/别名（prefix + overrides.alias + device_roles）与物理硬件解耦；
3. FUXA：先建设备 → 自动展开点表 → 保留手工通道不误覆盖（managed_by 分区合并）。
"""
from __future__ import annotations

import csv
import io
import json
import os
import re

from framework import backup as backup_tools

SAFE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$')
PREFIX_RE = re.compile(r'^[A-Z0-9][A-Z0-9_]{0,23}$')

SUPPORTED_PROTOCOLS = (
    'modbus_rtu',
    'modbus_tcp',
    'scpi_serial',
    'scpi_tcp',
    'opcua',
    'simulated',
)

DEFAULT_CSV_HEADERS = [
    '通道类型', '通道号', '通道名', '描述', '类型序号', '工程单位',
    '量程下限', '量程上限', '精度', '时间平均ms',
    '采集器从站', '功能码', '寄存器地址(hex)', '寄存器类型', '数据类型',
    '缩放系数', '缩放偏移', '安全态',
    '容差类型', '容差值', '校准周期天', '仪表型号', '序列号', '制造商', '备注',
    '设备ID', '协议寻址', '来源标记',
]

EXTRA_V2_COLS = ('设备ID', '协议寻址', '来源标记')


def default_catalog_dir(root_dir: str) -> str:
    return os.path.join(root_dir, 'catalog', 'devices')


def _read_json(path: str):
    with io.open(path, encoding='utf-8') as f:
        return json.load(f)


def list_catalog(catalog_dir) -> list[dict]:
    """扫描一个或多个 `catalog/devices/*.json` 目录，返回全部合法硬件积木模板列表。"""
    dirs = [catalog_dir] if isinstance(catalog_dir, str) else list(catalog_dir or [])
    merged: dict[str, dict] = {}
    for cdir in dirs:
        if not cdir or not os.path.isdir(cdir):
            continue
        for fname in sorted(os.listdir(cdir)):
            if not fname.endswith('.json') or fname.startswith('_'):
                continue
            full = os.path.join(cdir, fname)
            if not os.path.isfile(full):
                continue
            try:
                data = _read_json(full)
            except Exception:
                continue
            if isinstance(data, dict) and data.get('catalog_id'):
                data = dict(data)
                data.setdefault('file', fname)
                merged[str(data['catalog_id'])] = data
    items = list(merged.values())
    items.sort(key=lambda x: (str(x.get('category', 'zzz')), str(x.get('display_name', ''))))
    return items


def load_catalog_map(catalog_dir: str) -> dict[str, dict]:
    return {str(it['catalog_id']): it for it in list_catalog(catalog_dir)}


def save_catalog_device(catalog_dir: str, payload: dict) -> dict:
    """保存自定义硬件积木模板到 `catalog/devices/<catalog_id>.json`（防路径穿越）。"""
    if not isinstance(payload, dict):
        raise ValueError('设备模板必须是 JSON 对象')
    cid = str(payload.get('catalog_id') or '').strip()
    if not SAFE_ID_RE.match(cid):
        raise ValueError('catalog_id 仅允许字母/数字开头，含 . _ -（长度 1..48）')
    if not str(payload.get('display_name') or '').strip():
        raise ValueError('display_name 不能为空')
    protos = payload.get('protocols')
    if not isinstance(protos, list) or not protos:
        raise ValueError('protocols 必须是非空数组')
    for p in protos:
        if str(p).lower() not in SUPPORTED_PROTOCOLS:
            raise ValueError(f'不支持的协议: {p!r}')
    channels = payload.get('channels')
    if not isinstance(channels, list) or not channels:
        raise ValueError('channels 必须是非空通道模板列表')

    os.makedirs(catalog_dir, exist_ok=True)
    root = os.path.realpath(catalog_dir)
    target = os.path.realpath(os.path.join(root, f'{cid}.json'))
    if os.path.dirname(target) != root:
        raise ValueError('模板路径越界')

    clean = {k: v for k, v in payload.items() if k != 'file'}
    tmp = target + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    if os.path.isfile(target):
        backup_tools.snapshot(target, reason='catalog')
    os.replace(tmp, target)
    return clean


def validate_devices_config(dcfg: dict, catalog_map: dict) -> dict:
    """严格校验 devices.json（fail-closed：错误阻断落盘/编译，警告仅提示）。"""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(dcfg, dict):
        return {'ok': False, 'errors': ['devices.json 根节点必须是对象'], 'warnings': []}

    buses = dcfg.get('buses')
    devices = dcfg.get('devices')
    if not isinstance(buses, list):
        errors.append('buses 必须是数组')
        buses = []
    if not isinstance(devices, list):
        errors.append('devices 必须是数组')
        devices = []

    bus_map: dict[str, dict] = {}
    for idx, b in enumerate(buses):
        if not isinstance(b, dict):
            errors.append(f'buses[{idx}] 必须是对象')
            continue
        bid = str(b.get('id') or '').strip()
        if not SAFE_ID_RE.match(bid):
            errors.append(f'总线 ID 不合法: {bid!r}')
            continue
        if bid in bus_map:
            errors.append(f'总线 ID 重复: {bid}')
            continue
        proto = str(b.get('protocol') or '').lower()
        if proto not in SUPPORTED_PROTOCOLS:
            errors.append(f'总线 {bid} 协议不支持: {proto!r}')
            continue
        if proto in ('modbus_rtu', 'scpi_serial') and not str(b.get('port') or '').strip():
            errors.append(f'串口总线 {bid} 缺少串口名 port（如 COM3）')
        if proto in ('modbus_tcp', 'scpi_tcp') and not str(b.get('host') or '').strip():
            errors.append(f'网络总线 {bid} 缺少目标主机 host（如 192.168.1.50）')
        bus_map[bid] = b

    dev_ids = set()
    rtu_slaves: dict[tuple[str, int], str] = {}
    for idx, dev in enumerate(devices):
        if not isinstance(dev, dict):
            errors.append(f'devices[{idx}] 必须是对象')
            continue
        did = str(dev.get('id') or '').strip()
        if not SAFE_ID_RE.match(did):
            errors.append(f'设备 ID 不合法: {did!r}')
            continue
        if did in dev_ids:
            errors.append(f'设备 ID 重复: {did}')
            continue
        dev_ids.add(did)

        cid = str(dev.get('catalog_id') or '').strip()
        tpl = catalog_map.get(cid)
        if not tpl:
            errors.append(f'设备 {did} 引用的积木模板不存在: {cid!r}')
            continue

        bid = str(dev.get('bus_id') or '').strip()
        bus = bus_map.get(bid)
        if not bus:
            errors.append(f'设备 {did} 引用的总线不存在: {bid!r}')
            continue

        mode = str(dev.get('mode', 'live') or 'live').lower()
        if mode not in ('live', 'simulated'):
            errors.append(f'设备 {did} 的 mode 仅允许 live / simulated（当前: {mode!r}）')

        bproto = str(bus.get('protocol') or '').lower()
        allowed = [str(p).lower() for p in (tpl.get('protocols') or [])]
        if bproto != 'simulated' and allowed and bproto not in allowed:
            errors.append(
                f'设备 {did}（模板 {cid} 支持 {allowed}）与总线 {bid}（{bproto}）协议不兼容')

        prefix = str(dev.get('prefix') or '').strip().upper()
        if prefix and not PREFIX_RE.match(prefix):
            errors.append(f'设备 {did} 的通道前缀不合法: {prefix!r}（只允许大写字母/数字/下划线）')

        if bproto in ('modbus_rtu', 'modbus_tcp'):
            addr = dev.get('address') if isinstance(dev.get('address'), dict) else {}
            try:
                slave = int(addr.get('slave', 0))
            except (TypeError, ValueError):
                slave = 0
            if slave < 1 or slave > 247:
                errors.append(f'Modbus 设备 {did} 缺少合法从站号 address.slave（1..247）')
            elif bproto == 'modbus_rtu':
                key = (bid, slave)
                if key in rtu_slaves:
                    errors.append(
                        f'总线 {bid} 上从站号 {slave} 冲突：{rtu_slaves[key]} 与 {did}')
                else:
                    rtu_slaves[key] = did

    if not buses and not devices:
        warnings.append('当前 devices.json 尚未配置任何总线或设备')

    return {'ok': not errors, 'errors': errors, 'warnings': warnings}


def _fmt_hex(val: int) -> str:
    return f'0x{int(val):04X}'


def _parse_hex(val) -> int:
    if isinstance(val, int):
        return val
    s = str(val or '0').strip()
    return int(s, 16) if s.lower().startswith('0x') else int(s)


def expand_device_channels(dev: dict, tpl: dict, bus_cfg: dict) -> list[dict]:
    """按积木模板展开单个物理设备的通道行列表（对齐 channels.csv 列名）。"""
    did = str(dev['id']).strip()
    dev_name = str(dev.get('name') or tpl.get('display_name') or did).strip()
    st = int(dev.get('station_index', 0) or 0)
    prefix = str(dev.get('prefix') or did).strip().upper()
    prefix = re.sub(r'[^A-Z0-9_]', '_', prefix) or 'DEV'
    addr_obj = dev.get('address') if isinstance(dev.get('address'), dict) else {}
    slave = int(addr_obj.get('slave', 0) or 0)
    overrides = dev.get('overrides') if isinstance(dev.get('overrides'), dict) else {}
    bproto = str((bus_cfg or {}).get('protocol') or '').lower()
    is_modbus = bproto in ('modbus_rtu', 'modbus_tcp')
    model_name = str(tpl.get('display_name') or tpl.get('catalog_id') or '')
    vendor = str(tpl.get('vendor') or '')
    serial_num = str(dev.get('serial_num') or '')

    rows: list[dict] = []
    type_seq: dict[str, int] = {}

    for spec in (tpl.get('channels') or []):
        repeat = max(1, int(spec.get('repeat', 1) or 1))
        for i in range(repeat):
            ctx = {'st': st, 'prefix': prefix, 'dev_name': dev_name, 'i': i, 'i1': i + 1}
            key = str(spec.get('key') or f'ch{i}').format(**ctx)
            ov = overrides.get(key) if isinstance(overrides.get(key), dict) else {}

            ctype = str(ov.get('type') or spec.get('type') or 'AI').upper()
            type_seq[ctype] = type_seq.get(ctype, 0) + 1
            ch_name = str(ov.get('alias') or ov.get('name') or
                          str(spec.get('name_tpl') or f'{ctype}_CH{{st}}_{{prefix}}_{i1}').format(**ctx)).strip()
            desc = str(ov.get('desc') or ov.get('description') or
                       str(spec.get('desc_tpl') or ch_name).format(**ctx)).strip()

            reg_hex = ''
            if is_modbus:
                if ov.get('register_hex'):
                    reg_hex = _fmt_hex(_parse_hex(ov['register_hex']))
                elif spec.get('register_hex'):
                    reg_hex = _fmt_hex(_parse_hex(spec['register_hex']))
                elif spec.get('register_base') is not None:
                    base = _parse_hex(spec['register_base'])
                    step = int(spec.get('register_step', 1) or 1)
                    reg_hex = _fmt_hex(base + i * step)

            paddr = str(ov.get('protocol_addr') or spec.get('protocol_addr') or '').strip()
            safe_val = ov.get('safe_state', spec.get('safe_state'))
            safe_str = '' if safe_val is None or safe_val == '' else str(safe_val)
            scale = ov.get('scale', spec.get('scale', 1.0))
            offset = ov.get('offset', spec.get('offset', 0.0))

            row = {
                '通道类型': ctype,
                '通道号': str(st),
                '通道名': ch_name,
                '描述': desc,
                '类型序号': str(type_seq[ctype]),
                '工程单位': str(ov.get('unit', spec.get('unit', '')) or ''),
                '量程下限': str(ov.get('low_range', spec.get('low_range', '')) if spec.get('low_range') is not None or 'low_range' in ov else ''),
                '量程上限': str(ov.get('high_range', spec.get('high_range', '')) if spec.get('high_range') is not None or 'high_range' in ov else ''),
                '精度': str(ov.get('precision', spec.get('precision', 2 if ctype in ('AI', 'AO') else 0))),
                '时间平均ms': str(ov.get('time_avg_ms', spec.get('time_avg_ms', 0))),
                '采集器从站': str(slave) if is_modbus and slave else '',
                '功能码': str(ov.get('func_code', spec.get('func_code', ''))) if is_modbus else '',
                '寄存器地址(hex)': reg_hex,
                '寄存器类型': str(ov.get('register_type', spec.get('register_type', ''))) if is_modbus else '',
                '数据类型': str(ov.get('data_type', spec.get('data_type', 'uint16' if is_modbus else ''))),
                '缩放系数': str(scale) if ctype in ('AI', 'AO') else '1',
                '缩放偏移': str(offset) if ctype in ('AI', 'AO') else '0',
                '安全态': safe_str,
                '容差类型': str(ov.get('tol_type', spec.get('tol_type', '')) or ''),
                '容差值': str(ov.get('tol_value', spec.get('tol_value', '')) or ''),
                '校准周期天': str(ov.get('cal_days', spec.get('cal_days', 0)) or 0),
                '仪表型号': model_name,
                '序列号': serial_num,
                '制造商': vendor,
                '备注': str(ov.get('remark') or dev.get('role') or ''),
                '设备ID': did,
                '协议寻址': paddr,
                '来源标记': f'device:{did}',
            }
            rows.append(row)
    return rows


def build_polls_from_rows(rows: list[dict], dcfg: dict) -> list[dict]:
    """按 (bus_id, slave, func_code) 自动合并连续可读寄存器，生成 Modbus 批量轮询表。"""
    dev_bus = {str(d['id']): str(d.get('bus_id') or '') for d in (dcfg.get('devices') or []) if isinstance(d, dict) and d.get('id')}
    bus_proto = {str(b['id']): str(b.get('protocol') or '').lower() for b in (dcfg.get('buses') or []) if isinstance(b, dict) and b.get('id')}

    buckets: dict[tuple[str, int, int], list[tuple[int, int]]] = {}
    for r in rows:
        did = str(r.get('设备ID') or '')
        bid = dev_bus.get(did, '')
        if bus_proto.get(bid) not in ('modbus_rtu', 'modbus_tcp'):
            continue
        ctype = str(r.get('通道类型') or '').upper()
        if ctype not in ('AI', 'DI'):
            continue
        try:
            slave = int(r.get('采集器从站') or 0)
            func = int(r.get('功能码') or 3)
            addr = _parse_hex(r.get('寄存器地址(hex)'))
        except Exception:
            continue
        if slave <= 0 or func not in (1, 2, 3, 4):
            continue
        width = 2 if str(r.get('数据类型') or '').lower() == 'float32' else 1
        buckets.setdefault((bid, slave, func), []).append((addr, width))

    polls: list[dict] = []
    for (bid, slave, func), items in sorted(buckets.items()):
        items.sort(key=lambda t: t[0])
        max_span = 2000 if func in (1, 2) else 125
        seg_start = items[0][0]
        seg_end = items[0][0] + items[0][1]
        seg_idx = 0
        for addr, width in items[1:]:
            if addr <= seg_end and (max(seg_end, addr + width) - seg_start) <= max_span:
                seg_end = max(seg_end, addr + width)
            else:
                seg_idx += 1
                polls.append({
                    'name': f'{bid}_s{slave}_f{func}_{seg_idx}',
                    'bus_id': bid,
                    'slave': slave,
                    'func': func,
                    'start': _fmt_hex(seg_start),
                    'count': seg_end - seg_start,
                })
                seg_start = addr
                seg_end = addr + width
        seg_idx += 1
        polls.append({
            'name': f'{bid}_s{slave}_f{func}_{seg_idx}',
            'bus_id': bid,
            'slave': slave,
            'func': func,
            'start': _fmt_hex(seg_start),
            'count': seg_end - seg_start,
        })
    return polls


def _read_existing_csv(csv_path: str) -> tuple[list[str], list[dict]]:
    if not os.path.isfile(csv_path):
        return list(DEFAULT_CSV_HEADERS), []
    with io.open(csv_path, encoding='utf-8-sig', newline='') as f:
        rdr = csv.DictReader(f)
        headers = list(rdr.fieldnames or DEFAULT_CSV_HEADERS)
        rows = [dict(r) for r in rdr if any(str(v or '').strip() for v in r.values())]
    for col in EXTRA_V2_COLS:
        if col not in headers:
            headers.append(col)
    if '安全态' not in headers:
        headers.append('安全态')
    return headers, rows


def compile_devices_preview(profile_dir: str, dcfg: dict, catalog_dir: str) -> dict:
    """无副作用预览：校验 devices.json 并计算展开通道、轮询与 channels.csv Diff。"""
    cmap = load_catalog_map(catalog_dir)
    val = validate_devices_config(dcfg, cmap)
    if not val['ok']:
        return {'ok': False, 'validation': val, 'diff': {}, 'rows': [], 'polls': []}

    buses_by_id = {str(b['id']): b for b in (dcfg.get('buses') or [])}
    generated: list[dict] = []
    seen_names: set[str] = set()
    dup_names: list[str] = []
    roles: dict[str, str] = {}

    for dev in (dcfg.get('devices') or []):
        tpl = cmap[str(dev['catalog_id'])]
        bus = buses_by_id[str(dev['bus_id'])]
        if dev.get('role'):
            roles[str(dev['role']).strip()] = str(dev['id']).strip()
        for row in expand_device_channels(dev, tpl, bus):
            nm = row['通道名']
            if nm in seen_names:
                dup_names.append(nm)
            seen_names.add(nm)
            generated.append(row)

    if dup_names:
        val['ok'] = False
        val['errors'].append(f'展开后出现重复通道名（请调整设备 prefix 或 station_index）：{", ".join(sorted(set(dup_names))[:5])}')
        return {'ok': False, 'validation': val, 'diff': {}, 'rows': [], 'polls': []}

    csv_path = os.path.join(profile_dir, 'channels.csv')
    headers, existing = _read_existing_csv(csv_path)
    manual_rows = [r for r in existing if not str(r.get('来源标记') or '').startswith('device:')]
    old_managed = {str(r.get('通道名') or ''): r for r in existing
                   if str(r.get('来源标记') or '').startswith('device:')}
    new_managed = {str(r.get('通道名') or ''): r for r in generated}

    # P1-10：拦截生成通道与手工通道同名冲突，避免手工通道被静默覆盖
    manual_names = {str(r.get('通道名') or '') for r in manual_rows if str(r.get('通道名') or '')}
    collision = sorted(set(new_managed) & manual_names)
    if collision:
        val['ok'] = False
        val['errors'].append(
            f'设备展开通道与现有手工通道同名冲突（请修改设备 prefix 或删除重复手工行）：{", ".join(collision[:5])}')
        return {'ok': False, 'validation': val, 'diff': {}, 'rows': [], 'polls': []}

    added = [k for k in new_managed if k not in old_managed]
    removed = [k for k in old_managed if k not in new_managed]
    _diff_cols = (
        '描述', '工程单位', '量程下限', '量程上限', '精度', '安全态',
        '容差类型', '容差值', '采集器从站', '功能码', '寄存器地址(hex)',
        '寄存器类型', '数据类型', '缩放系数', '缩放偏移', '协议寻址', '设备ID',
    )
    updated = [
        k for k in new_managed
        if k in old_managed and any(
            str(new_managed[k].get(c, '') or '') != str(old_managed[k].get(c, '') or '')
            for c in _diff_cols
        )
    ]

    merged = list(manual_rows) + generated
    polls = build_polls_from_rows(generated, dcfg)
    return {
        'ok': True,
        'validation': val,
        'headers': headers,
        'rows': merged,
        'generated_count': len(generated),
        'polls': polls,
        'device_roles': roles,
        'diff': {
            'added': added,
            'updated': updated,
            'removed': removed,
            'preserved_manual': len(manual_rows),
            'total_channels': len(merged),
        },
    }


def read_devices_config(profile_dir: str) -> dict:
    path = os.path.join(profile_dir, 'devices.json')
    if not os.path.isfile(path):
        return {'schema_version': 2, 'buses': [], 'devices': [], '_exists': False}
    data = _read_json(path)
    if not isinstance(data, dict):
        return {'schema_version': 2, 'buses': [], 'devices': [], '_exists': True}
    out = dict(data)
    out['_exists'] = True
    out.setdefault('schema_version', 2)
    out.setdefault('buses', [])
    out.setdefault('devices', [])
    return out


def save_and_compile_devices(profile_dir: str, dcfg: dict, catalog_dir: str,
                             compile_now: bool = True) -> dict:
    """校验、备份并保存 `devices.json`；compile_now=True 时同步更新 channels.csv 与 profile.json。"""
    clean_cfg = {
        'schema_version': int(dcfg.get('schema_version', 2) or 2),
        'buses': list(dcfg.get('buses') or []),
        'devices': list(dcfg.get('devices') or []),
    }
    preview = compile_devices_preview(profile_dir, clean_cfg, catalog_dir)
    if not preview['ok']:
        raise ValueError('；'.join(preview['validation']['errors']))

    dpath = os.path.join(profile_dir, 'devices.json')
    tmp = dpath + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump(clean_cfg, f, ensure_ascii=False, indent=2)
    if os.path.isfile(dpath):
        backup_tools.snapshot(dpath, reason='devices')
    os.replace(tmp, dpath)

    result = {
        'ok': True,
        'compiled': bool(compile_now),
        'diff': preview['diff'],
        'polls_count': len(preview['polls']),
        'validation': preview['validation'],
    }
    if not compile_now:
        return result

    # 1) 原子回写 channels.csv（保留手工通道 + 替换设备编译通道）
    csv_path = os.path.join(profile_dir, 'channels.csv')
    headers = preview['headers']
    csv_tmp = csv_path + '.tmp'
    with io.open(csv_tmp, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=headers, extrasaction='ignore')
        w.writeheader()
        for row in preview['rows']:
            w.writerow({h: row.get(h, '') for h in headers})
    if os.path.isfile(csv_path):
        backup_tools.snapshot(csv_path, reason='devices-compile')
    os.replace(csv_tmp, csv_path)

    # 2) 同步 profile.json（polls + hardware 摘要 + device_roles）
    pj = os.path.join(profile_dir, 'profile.json')
    if os.path.isfile(pj):
        prof = _read_json(pj)
        if isinstance(prof, dict):
            hw = dict(prof.get('hardware') or {})
            bus_protos = sorted({str(b.get('protocol') or '') for b in clean_cfg['buses'] if b.get('protocol')})
            if bus_protos:
                hw['protocol'] = 'Multi-Bus (' + '+'.join(bus_protos) + ')' if len(bus_protos) > 1 else bus_protos[0]
            if str(hw.get('vendor') or '').startswith('【未验证】') or not hw.get('vendor'):
                hw['vendor'] = '模块化集成台架（devices.json）'
            ports_summary = [str(b.get('port') or b.get('host') or b.get('protocol')) for b in clean_cfg['buses']]
            if ports_summary:
                hw['transport'] = ', '.join(ports_summary)
            prof['hardware'] = hw
            if preview['device_roles']:
                prof['device_roles'] = preview['device_roles']

            dm = str(prof.get('default_machine') or '')
            machines = prof.get('machines')
            if isinstance(machines, dict) and dm in machines and isinstance(machines[dm], dict):
                machines[dm]['polls'] = preview['polls']
                ports_map = dict(machines[dm].get('ports') or {})
                for b in clean_cfg['buses']:
                    if b.get('port'):
                        ports_map[str(b['id'])] = str(b['port'])
                        if str(ports_map.get('data') or '').startswith('【未验证】') or not ports_map.get('data'):
                            ports_map['data'] = str(b['port'])
                machines[dm]['ports'] = ports_map

            pj_tmp = pj + '.tmp'
            with io.open(pj_tmp, 'w', encoding='utf-8') as f:
                json.dump(prof, f, ensure_ascii=False, indent=2)
            backup_tools.snapshot(pj, reason='devices-compile')
            os.replace(pj_tmp, pj)

    return result
