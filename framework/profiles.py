# -*- coding: utf-8 -*-
"""BenchFlow 设备接入 — 新设备档案的创建、列举、校验与身份编辑。

★ 为什么需要这一层：框架（`framework/`）是通用的，接入一台新设备 = 写一份 profile
  （通道表 / 阈值 / 计算 / 回路 / 工序）。此前只能手工复制 `profiles/_template`
  再逐个改文件 —— 改错一个键往往要等运行时才炸，而且**常常是静默的**：
  例如阈值文件缺限值段时安全判定会回退代码默认值（本轮已把这条改成 fail-closed）。
  ⇒ 接入界面的价值不在"能填表"，而在**在落盘前就把档案问题摆出来**。

★ 本模块只做"档案层"的事：建、列、校验、改身份；**不认识任何具体设备**。
  设备的通道数、串口、寄存器映射全部来自档案自身，框架不预置任何机型分支。

★ fail-closed：校验不通过的档案不允许被标记为当前档案（见 ui_server 的 activate）。
"""
from __future__ import annotations

import csv
import io
import json
import os
from framework import backup as backup_tools
import re
import shutil

from framework.safety import THRESHOLD_SECTIONS

#: 档案目录名：小写字母/数字开头，允许 . _ -，长度 2..41。
#: ★ 只允许这一套字符是有原因的：目录名会直接拼进路径，放开分隔符就等于放开路径穿越。
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{1,40}$')

#: 机型编号（`M4` / `M8` / `M12`…）：**允许大写**。
#  ★ 为什么不能套用目录名规则（真实缺陷）：机型编号只是档案里的字典键与
#    `channels.csv` 的筛选依据（`load_channels_for_machine` 取 `int(id[1:])`），
#    **不参与任何文件路径拼接**；而本项目的机型就是大写 `M4`/`M8` ——
#    套用"只允许小写"的目录名规则，会导致**连本项目自己的机型都建不出档案**。
#    仍然禁止分隔符：它要进 JSON 键与日志，不该带路径味道。
MACHINE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$')

#: 通道表必需列（照 channels.csv 契约）。缺列 ⇒ 通道加载会静默少字段。
CHANNEL_REQUIRED_COLS = ('通道类型', '通道号', '通道名')

#: 档案必需文件（缺失即 error）；可选文件（缺失记 warn，不影响可用性）
REQUIRED_FILES = ('profile.json', 'channels.csv', 'thresholds.json')
#: ★ 注意：`calc_funcs.json`（C2 的宏扩展点）**故意不在**这里 ——
#:   它是**全新**的可选扩展点，当前没有任何档案用它；放进"缺失即 warn"的清单一栏，
#:   会让每份档案都长期挂一条无意义的 warn（实测：真实档案立刻多出
#:   `file:calc_funcs.json` 这条 warn，把"真实档案本来是干净的"这件事搅浑）。
#:   它仍在 `CONFIG_FILES` 里 ⇒ **整份配置复制时，存在就一起带过去**。
OPTIONAL_FILES = ('calc_channels.json', 'loops.json')

TEMPLATE_DIRNAME = '_template'

#: 工位 id：与档案名/机型编号同一套纪律（ASCII 字母数字开头，含 . _ -）。
#: ★ 为什么对 id 也要设字符集：id 会进 DOM（前端拿它做元素 id 与 data 属性），
#:   放开引号/尖括号就等于把"档案内容"变成"注入点"。
STATION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

#: 工位名长度上限。★ 工位名是给人看的显示名（含中文），因此**不限制字符集**，
#:   只挡"整段文本塞进来"这种明显错误 —— 名字不参与路径拼接，没有穿越风险。
STATION_NAME_MAX = 64


def validate_name(name: str) -> str:
    """校验档案目录名；不合法直接抛 ValueError（不返回 False，避免调用方漏判）。"""
    name = str(name or '').strip()
    if not name:
        raise ValueError('档案名不能为空')
    if not NAME_RE.match(name):
        raise ValueError('档案名只允许小写字母/数字开头，含 . _ -，长度 2–41'
                         '（目录名会拼进路径，不放行分隔符）')
    if name == TEMPLATE_DIRNAME:
        raise ValueError('不能使用模板目录名 _template')
    return name


def _profile_dir(profiles_dir: str, name: str) -> str:
    """档案目录绝对路径；再校验一次"确实落在 profiles 目录内"。"""
    safe = validate_name(name)
    root = os.path.realpath(profiles_dir)
    target = os.path.realpath(os.path.join(root, safe))
    if os.path.dirname(target) != root:
        raise ValueError('档案路径越界')
    return target


def _read_json(path: str):
    with io.open(path, encoding='utf-8') as f:
        return json.load(f)


def _read_channel_names(profile_dir: str) -> list:
    path = os.path.join(profile_dir, 'channels.csv')
    if not os.path.isfile(path):
        return []
    try:
        with io.open(path, encoding='utf-8-sig', newline='') as f:
            return [r.get('通道名', '') for r in csv.DictReader(f) if r.get('通道名')]
    except Exception:                                         # noqa: BLE001
        return []


def _load_unit_vocabulary(profile_dir: str = None) -> set:
    """读**单位受控词表**（标准试验台 对标：可迁移项 8）。

    ★ 为什么要有它：标准试验台 的实测教训是同一物理量出现 `°F` 与 `F` 两种写法 ——
      单位一旦能自由输入，"同一个量"在判定窗与报告里就对不上了。
    ★ 为什么从文件读而不是写死在代码里：`config/units.json` 是**配置**，
      换设备加新单位只改配置（与 AGENTS.md R4「设备差异全部走配置」同一条纪律）。
      查找顺序：档案目录 → 工程根 `config/`，便于某台设备自带私有词表。
    ★ 返回 `set()`（空集）表示**词表不可用** —— 调用方据此退化为 `warn`，
      **不静默放过**（"没词表"和"单位都合法"是两件事，不能都返回 True）。
    """
    cands = []
    if profile_dir:
        cands.append(os.path.join(profile_dir, 'units.json'))
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cands.append(os.path.join(here, 'config', 'units.json'))
    for p in cands:
        if not os.path.isfile(p):
            continue
        try:
            d = _read_json(p)
        except Exception:                                     # noqa: BLE001
            continue
        units = set()
        if isinstance(d, dict):
            for k, v in d.items():
                # ★★ 跳过**元数据键**（`_` 开头）：`_note` / `_sources` / `_legacy_aliases` 等
                #   是**给人看的说明**，不是词表条目。
                #   ★ 真实缺陷（2026-10-08 加 标准试验台 词表时踩到）：
                #     原实现遍历**所有** value，把 `"_sources"` 里的说明文字也当成"合法单位"收进词表
                #     ⇒ 词表被污染成一百多字的句子，**真正的非法单位反而查不出来**。
                #     这类"说明文字被当成数据"的缺陷很隐蔽：词表变大了、校验依然"通过"。
                if str(k).startswith('_'):
                    continue
                if isinstance(v, list):
                    units.update(str(x).strip() for x in v if str(x).strip())
                elif isinstance(v, str) and v.strip():
                    units.add(v.strip())
        elif isinstance(d, list):
            units.update(str(x).strip() for x in d if str(x).strip())
        if units:
            return units
    return set()


def _load_unit_aliases(profile_dir: str = None) -> dict:
    """读**历史写法 → 规范写法**的等价表（`config/units.json` 的 `_legacy_aliases`）。

    ★★ 2026-10-08 新增（模拟 标准试验台 档案时暴露，需求方裁定「收进词表作为等价写法」）。
    ★ 问题：标准试验台 通道表里有 27 条通道用的单位是历史写法 ——
        `VAC`(6) / `AMP`(5) / `癋`(13) / `F`(2) / `VDC`(1)，
       而词表只收规范写法（`V` / `A` / `degF`）
       ⇒ 校验按 error 报出，而 `write_active` 是 **fail-closed**
       ⇒ **这台设备在 P12 里根本没法被标记为当前档案**，
         「载入 → 校验 → 应用」整条链对它断在第一步。
    ★ 裁定：**收进词表作为等价写法**（不是改数据）。
       理由：`channels.csv` 是"**这台设备实际怎么写的**"的记录，
       而 `units.json` 是"**我们认哪些写法**"的规范 ——
       **该改的是规范，不是记录**。改数据等于篡改源表证据。
    ★ 等价表**只作用于校验**（判断"这个单位认不认"），
       **不做任何换算、不改写入、不改显示** ——
       `1 VAC` 与 `1 V` 都还是 `1`，本表不承担单位转换的语义
       （真要做换算要有明确依据，那是另一件事）。
    ★ 为什么从 `_legacy_aliases` 读而不是新加一个键：那一节本来就是为此登记的
       （见 `_sources` 里"F 作为已知的历史写法登记在 _legacy_aliases"），
       原先只是**声明了却不被读取** —— 又一个"声明≠实现"。
       现在把声明接上实现，并保留 `_legacy_decision` 作为裁定记录。
       ★ 键值形如 `{"VAC": "V（交流电压；…）"}` —— 括号里是**给人看的说明**，
         故取规范名时只取括号前的第一个词，不把整句说明当成单位名。
    """
    cands = []
    if profile_dir:
        cands.append(os.path.join(profile_dir, 'units.json'))
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cands.append(os.path.join(here, 'config', 'units.json'))
    for p in cands:
        if not os.path.isfile(p):
            continue
        try:
            d = _read_json(p)
        except Exception:                                     # noqa: BLE001
            continue
        raw = d.get('_legacy_aliases') if isinstance(d, dict) else None
        if not isinstance(raw, dict):
            continue
        out = {}
        for k, v in raw.items():
            alias = str(k).strip()
            if not alias:
                continue
            # 规范名 = 说明里括号前的第一个词（如 "degF（标准试验台…）" ⇒ "degF"）
            canon = re.split(r'[（(]', str(v or ''))[0].strip()
            canon = canon.split()[0] if canon else ''
            if canon:
                out[alias] = canon
        if out:
            return out
    return {}


def _load_channel_name_pattern(profile_dir: str = None):
    """读**通道命名契约**，返回 `(编译好的正则, 来源说明)`。

    ★★ 为什么要有它（真实缺陷）：`config/naming_rules.json` 里写着
      `patterns.channel = "^(AI|AO|VAO|DI|DO|CE|CMD)_(CH[0-9]+)_([A-Z][A-Z0-9_]*)$"`，
      但**全工程没有一处读取它**（只有一句注释提到文件名）。
      与此同时校验用的正则被**硬编码**在代码里 —— 同一个契约两份、一份是死的。
      ⇒ 谁按文档去改 `naming_rules.json` 都不会有任何效果，**也不报错**。
    ★ 查找顺序与单位词表一致：档案目录 → 工程根 `config/`。
    ★ 读不到时**退回内置默认**并如实标注来源 —— 命名契约是判定通道合法性的依据，
      不能因为配置文件缺失就"不校验了"（那等于把错误放进来）。
    """
    default = r'^(AI|AO|VAO|DI|DO|CE|CMD)_CH\d+_[A-Z][A-Z0-9_]*$'
    cands = []
    if profile_dir:
        cands.append(os.path.join(profile_dir, 'naming_rules.json'))
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cands.append(os.path.join(here, 'config', 'naming_rules.json'))
    for p in cands:
        if not os.path.isfile(p):
            continue
        try:
            d = _read_json(p)
        except Exception:                                     # noqa: BLE001
            continue
        pat = ((d or {}).get('patterns') or {}).get('channel')
        if isinstance(pat, str) and pat.strip():
            try:
                return re.compile(pat.strip()), f'{os.path.basename(p)} (patterns.channel)'
            except re.error:
                return re.compile(default), '内置默认（配置文件里的正则无法编译）'
    return re.compile(default), '内置默认（未找到 naming_rules.json）'


def validate_profile(profile_dir: str) -> dict:
    """逐项校验一份档案。返回 {ok, checks:[{id, level, ok, detail}]}。

    level：error = 不修不能用；warn = 可以跑但会缺功能（例如没有回路配置）。
    ★ 每一项都必须给出**可执行的 detail**：只报"校验失败"等于让现场自己猜。
    """
    checks = []

    def add(cid, level, ok, detail=''):
        checks.append({'id': cid, 'level': level, 'ok': bool(ok), 'detail': detail})

    if not os.path.isdir(profile_dir):
        add('dir', 'error', False, f'档案目录不存在: {profile_dir}')
        return {'ok': False, 'checks': checks}

    # 1) 必需文件
    for fname in REQUIRED_FILES:
        p = os.path.join(profile_dir, fname)
        add(f'file:{fname}', 'error', os.path.isfile(p),
            '' if os.path.isfile(p) else f'缺少 {fname}')
    for fname in OPTIONAL_FILES:
        p = os.path.join(profile_dir, fname)
        add(f'file:{fname}', 'warn', os.path.isfile(p),
            '' if os.path.isfile(p) else f'缺少 {fname}（该能力不可用）')

    # 1b) ★★ 2026-10-08 新增（导入 标准试验台 真实程序时抓到的档案缺件）：
    #     **应有的配置目录**（`procedures/` / `reports/`）缺了要报出来。
    #   ★ 缺陷形态：`demo-bench` 档案**没有 `reports/` 目录**，而 `CONFIG_DIRS`
    #     早就声明了它 —— 于是"生成测试报告"到最后一刻才 `TemplateNotFound` 抛异常，
    #     而**校验一直是绿的**（校验只看文件、不看目录）⇒ 档案"看着完整、实际缺件"。
    #   ★ 为什么算 error 而不是 warn：目录是**配置的容器**，缺了等于整类配置不存在
    #     （报告模板缺 = 这个档案产不出报告），不是"可以跑但少个功能"。
    for dname in CONFIG_DIRS:
        d = os.path.join(profile_dir, dname)
        add(f'dir:{dname}', 'error', os.path.isdir(d),
            '' if os.path.isdir(d) else
            f'缺少目录 {dname}/（该档案的此类配置不存在：'
            + ('工序无法载入' if dname == 'procedures' else '报告无法生成') + '）')

    # 2) profile.json 身份与机型
    prof = None
    pj = os.path.join(profile_dir, 'profile.json')
    if os.path.isfile(pj):
        try:
            prof = _read_json(pj)
            add('profile:parse', 'error', isinstance(prof, dict),
                '' if isinstance(prof, dict) else 'profile.json 根节点必须是对象')
        except Exception as exc:                              # noqa: BLE001
            add('profile:parse', 'error', False, f'profile.json 解析失败: {exc}')
    if isinstance(prof, dict):
        dirname = os.path.basename(os.path.normpath(profile_dir))
        add('profile:name', 'warn', prof.get('profile_name') == dirname,
            '' if prof.get('profile_name') == dirname
            else f"profile_name（{prof.get('profile_name')}）与目录名（{dirname}）不一致")
        mids = prof.get('machine_ids')
        add('profile:machine_ids', 'error',
            isinstance(mids, list) and bool(mids) and all(isinstance(m, str) and m for m in mids),
            '' if isinstance(mids, list) and mids else 'machine_ids 必须是非空字符串数组')
        machines = prof.get('machines') if isinstance(prof.get('machines'), dict) else {}
        if isinstance(mids, list) and mids:
            default = prof.get('default_machine')
            add('profile:default_machine', 'error', default in mids,
                '' if default in mids else f'default_machine（{default}）不在 machine_ids 内')
            for mid in mids:
                m = machines.get(mid)
                ok = isinstance(m, dict) and isinstance(m.get('channels'), int) \
                    and m.get('channels') >= 1
                add(f'machine:{mid}', 'error', ok,
                    '' if ok else f'机型 {mid} 缺 machines 定义或 channels 不是 ≥1 的整数')
        else:
            add('profile:default_machine', 'error', False, '缺少 machine_ids，无法校验机型')

    # 3) 通道表
    csvp = os.path.join(profile_dir, 'channels.csv')
    if os.path.isfile(csvp):
        try:
            # ★ 表头必须从**第一行**读，不能取 `rows[0]`：新档案（照模板建出来）
            #   表头齐全但没有数据行 —— 用数据行取表头会把"还没填"误报成"缺列"，
            #   把人引去找一个并不存在的列问题。
            with io.open(csvp, encoding='utf-8-sig', newline='') as f:
                rdr = csv.reader(f)
                header = next(rdr, [])
                data_rows = [r for r in rdr if any(str(c).strip() for c in r)]
            missing = [c for c in CHANNEL_REQUIRED_COLS if c not in header]
            add('channels:cols', 'error', not missing,
                '' if not missing else f'通道表缺少列 {missing}')
            add('channels:rows', 'error', bool(data_rows),
                '' if data_rows else '通道表还没有数据行 —— 需按设备资料逐条填写'
                                     '（禁止臆造寄存器地址/通道名）')

            # ★★★ 2026-10-08（标准试验台 对标 P0）：通道表**逐行**校验。
            #   对照背景：原实现只查"列齐全 + 至少一数据行"，**没有任何逐行校验** ——
            #   实测把「重复通道名 + 乱码寄存器 0xZZZZ + 单位"木星" + 校准字段全空 +
            #   非法通道号 999」塞进一行，`validate_profile` 依然返回
            #   `ok=True, error=0`，**完全放过**。
            #   ⇒ 这正是 标准试验台「24/349 隐性失控通道」的同型缺陷：
            #     通道加进来了、但它的可信性与放行资格没人管。
            #   ★ 工程内**已有先例**：同文件的 `stations` 段就是逐项 fail-closed 强校验，
            #     所以这里只是把同一套做法补到通道行上，不是引入新风格。
            if data_rows:
                idx = {c: i for i, c in enumerate(header)}

                def cell(row, col):
                    i = idx.get(col)
                    return str(row[i]).strip() if (i is not None and i < len(row)) else ''

                # ① 通道名：非空 + 按命名契约的格式
                bad_name = [cell(r, '通道名') or '(空)' for r in data_rows
                            if not cell(r, '通道名')]
                if bad_name:
                    add('channels:name', 'error', False,
                        f'{len(bad_name)} 行通道名为空：{bad_name[:4]}')
                else:
                    # ★★ 命名契约**从配置读**，不写死在代码里（R4）。
                    #    修前实测：`config/naming_rules.json` 里明明写着
                    #    `patterns.channel = "^(AI|AO|VAO|DI|DO|CE|CMD)_(CH[0-9]+)_([A-Z][A-Z0-9_]*)$"`，
                    #    但**全工程只有一处注释提到它**（0 处真正读取）⇒
                    #    改那个文件不会有任何效果、也不会报错（"声明≠实现"）。
                    #    而校验用的正则被硬编码在这里 —— 同一个契约两份、一份是死的。
                    pat, pat_src = _load_channel_name_pattern(profile_dir)
                    off = [cell(r, '通道名') for r in data_rows
                           if not pat.match(cell(r, '通道名'))]
                    add('channels:name', 'error', not off,
                        '' if not off else
                        f'{len(off)} 行通道名不符合命名契约（词表来源：{pat_src}）：'
                        f'{off[:4]}')

                # ② 通道名唯一（重复名会让两个物理量互相覆盖，且日志列对不上）
                seen, dup = set(), []
                for r in data_rows:
                    n = cell(r, '通道名')
                    if n in seen:
                        dup.append(n)
                    seen.add(n)
                add('channels:unique', 'error', not dup,
                    '' if not dup else f'通道名重复：{sorted(set(dup))[:5]}')

                # ②b ★★ 2026-10-08 新增（需求方裁定 C5：报告层必须与命名契约一致）。
                #   ★ 问题：报告模板同时输出「通道名」（契约字段，如 `AI_CH0_CELL_VOLT`）
                #     与「描述」（**自由文本**，如 `电池电压 CH0`）。而**人看的是描述** ——
                #     描述一旦与契约漂移，报告里就会出现"同一个量两种说法"，
                #     现场对表时对不上号（这正是 标准试验台 那条"同一物理量多写法"的教训，
                #     只是换了载体：从单位换成了名称）。
                #   ★ 判据（**只查矛盾，不查用词**）：
                #     描述若**显式写了别的通道号**（`CH3` 之类），而它与本行通道号不符
                #     ⇒ 必然是把某一行复制过来忘了改 ⇒ **报 error**。
                #     这是可判定的硬矛盾（不是风格问题），所以取 error 而不是 warn。
                #   ★ 为什么不要求"描述必须等于契约名"：描述是**给人看的可读名**
                #     （`电池电压 CH0` 比 `AI_CH0_CELL_VOLT` 更适合现场）——
                #     强制一致会把可读性砍掉。只揪"明确自相矛盾"的那种。
                _mismatch = []
                for r in data_rows:
                    _desc = cell(r, '描述')
                    _ci = cell(r, '通道号')
                    if not _desc or not _ci:
                        continue
                    for _m in re.finditer(r'CH(\d+)', _desc, re.I):
                        if _m.group(1) != _ci:
                            _mismatch.append(
                                f'{cell(r, "通道名")}（通道号 {_ci}，描述写的是 CH{_m.group(1)}）')
                            break
                add('channels:desc_consistent', 'error', not _mismatch,
                    '' if not _mismatch else
                    f'{len(_mismatch)} 行**描述里的通道号与本行不符**'
                    f'（多半是复制行忘了改；报告里人看的就是描述）：{_mismatch[:4]}')

                # ③ 通道号必须是数字（原来完全没查）
                bad_idx = [cell(r, '通道名') for r in data_rows
                           if cell(r, '通道号') and not cell(r, '通道号').isdigit()]
                add('channels:index', 'error', not bad_idx,
                    '' if not bad_idx else f'通道号非数字：{bad_idx[:4]}')

                # ④.5 ★★ OPC UA 节点列（非 Modbus 寻址 —— 标准试验台 对标时确认的模型缺口）
                #   ★ 为什么要单列一条检查：OPC 节点与 Modbus 寄存器是**两种寻址方式**，
                #     各有各的合法形态。混在一列里会让"非法寄存器"与"合法节点"互相误判。
                #   ★ 口径（**两列至少有一个**，但**不强制**都必须有）：
                #     一台设备可以只用其中一种；`simulated` 档甚至两个都不填。
                #     所以这里**不**报"必须有地址"，只报"填了但形态不对"。
                if 'OPC节点' in idx:
                    bad_opc = []
                    for r in data_rows:
                        v = cell(r, 'OPC节点')
                        if not v:
                            continue
                        # 合法形态：ns=<数字>;s=<标识>  或  ns=<数字>;i=<数字>
                        if not re.match(r'^ns=\d+;[si]=.+$', v):
                            bad_opc.append(f'{cell(r, "通道名")}={v}')
                    add('channels:opc_node', 'error', not bad_opc,
                        '' if not bad_opc else
                        f'{len(bad_opc)} 行 OPC 节点形态非法'
                        f'（须 `ns=<n>;s=<标识>` 或 `ns=<n>;i=<数字>`）：{bad_opc[:3]}')

                # ④.6 ★ 寻址方式不得自相矛盾：同一行**同时**填了寄存器与 OPC 节点，
                #   说明这一行不知道该按哪条总线读 —— 驱动会二选一，另一个被静默忽略。
                #   （标准试验台 的教训：它的通道表**只有** OPC 节点列，没有寄存器列。）
                if 'OPC节点' in idx and '寄存器地址(hex)' in idx:
                    both = [cell(r, '通道名') for r in data_rows
                            if cell(r, 'OPC节点') and cell(r, '寄存器地址(hex)')]
                    add('channels:addr_mode', 'error', not both,
                        '' if not both else
                        f'{len(both)} 行**同时**声明了寄存器地址与 OPC 节点，'
                        f'寻址方式矛盾（驱动只会用其中一种，另一种被静默忽略）：{both[:3]}')
                if '寄存器地址(hex)' in idx:
                    bad_reg = []
                    for r in data_rows:
                        v = cell(r, '寄存器地址(hex)')
                        if not v:
                            continue
                        if not re.match(r'^0x[0-9A-Fa-f]+$', v):
                            bad_reg.append(f'{cell(r, "通道名")}={v}')
                    add('channels:register', 'error', not bad_reg,
                        '' if not bad_reg else
                        f'{len(bad_reg)} 行寄存器地址非法（须 0x + 十六进制）：{bad_reg[:4]}')

                    # ★★ 同一从站 + 同一地址被两条通道占用 —— **必须拦下**（2026-10-08 实测缺陷）
                    #    真实事故：本档案曾有 **4 处冲突**（同 slave 2 上
                    #    `0x64/0x65/0x66/0x67` 被"CH0–CH3 充电电流"与"CH4–CH7 电池电压"同时占用），
                    #    根因是地址布局理解错了：本设备的寄存器按**量分块**
                    #    （组 A=电压 0x60..、组 B=充电电流 0x68..、组 C=放电电流 0x70..，
                    #      见参照 `reports/09-Modbus通信接口规格书-v0.2.md` §3.3 与
                    #      `config/machines/M8.json` 的 groups —— 后者有 2026-09-20 **现场实测闭环**），
                    #    **不是**按通道分块。
                    #    ★ 危害：冲突地址意味着**两条通道读同一个寄存器** ——
                    #      M4 的充电电流会读成 M8 的电压值，且**界面显示完全正常**
                    #      （有数、有单位、判定照跑），只是**数是错的**。
                    #      教科书式的"隐性失控通道"：不报错、看起来在工作。
                    #      **这是本工程最该 fail-closed 的一类错误。**
                    #    ★ 冲突判据必须带上**寄存器类型**（自测踩到并修正）：
                    #      Modbus 的**线圈/离散输入/保持寄存器/输入寄存器是四套独立地址空间** ——
                    #      `DI_CH0` 在"离散输入 0x0000"与 `DO_CH0` 在"线圈 0x0000"
                    #      **不冲突**，它们本来就允许同号。
                    #      一开始把"同从站同地址"一律判冲突 ⇒ 误报 8 处 DI/DO（假警报）。
                    #      假警报会让人学会忽略这条检查，比没有检查更糟。
                    # ★★ 2026-10-08 **改判据**（需求方裁定 A1：地址改为 profile 声明、框架换算）：
                    #   地址冲突要**按机型**算 —— 因为地址现在由
                    #   `machines.<机型>.address_groups` 的 base/width 换算而来，
                    #   而不同机型算出的地址**本来就不同**（M4 组宽 4 / M8 组宽 8）。
                    #   原先"拿 CSV 里的静态地址直接比"的判法会产生**假冲突**：
                    #   CSV 里那 8 处"冲突"其实是"M4 的布局被抄进了表"，而 M8 换算后
                    #   根本不在那些地址上（实测：M4/M8 各自换算后**均为 0 冲突**）。
                    #   ★ 判据要点：
                    #     ① 只算**本机型真正会用的通道**（`通道号 < 机型通道数`）——
                    #        CSV 含 CH0–CH7，而 M4 只用 CH0–3；把 CH4–7 也算进来
                    #        会报出"CH4 的电压与 CH0 的充电电流撞了"这种**不存在**的冲突。
                    #     ② 地址按**档案声明的组**换算；写了 `地址组` 的通道以换算值为准。
                    #     ③ 未写 `地址组` 的通道（如温度槽位、OPC 节点）用 CSV 静态地址。
                    #     ④ 仍按 **从站 + 寄存器类型** 分地址空间（四套独立空间）。
                    _machines = prof.get('machines') if isinstance(prof, dict) else None
                    _mids = list((_machines or {}).keys()) or ['']
                    clash_all = []
                    for _mid in _mids:
                        _mdef = (_machines or {}).get(_mid) or {}
                        _nch = _mdef.get('channels')
                        try:
                            _nch = int(_nch) if _nch is not None else None
                        except (TypeError, ValueError):
                            _nch = None
                        _groups = _mdef.get('address_groups') or {}
                        _unres = []
                        seen_addr = {}
                        for r in data_rows:
                            # ① 本机型不用的通道跳过
                            if _nch is not None:
                                try:
                                    if int(cell(r, '通道号') or 0) >= _nch:
                                        continue
                                except (TypeError, ValueError):
                                    pass
                            a = cell(r, '寄存器地址(hex)')
                            gname = (cell(r, '地址组') if '地址组' in idx else '').strip()
                            rtype = (cell(r, '寄存器类型') or 'holding').lower()
                            slave = cell(r, '采集器从站')
                            if gname:
                                # ② 按档案声明的组换算
                                grp = _groups.get(gname)
                                if not isinstance(grp, dict):
                                    _unres.append(f'{cell(r, "通道名")}(组 {gname})')
                                    continue
                                try:
                                    _ci = int(cell(r, '通道号') or 0)
                                    _w = int(grp.get('width') or 0)
                                    _base = int(str(grp.get('base')), 16)
                                    a = f'0x{_base + (_ci % _w) + (_ci // _w) * _w:04X}'
                                    rtype = str(grp.get('type') or rtype).lower()
                                    slave = str(grp.get('slave', slave))
                                except (TypeError, ValueError, ZeroDivisionError):
                                    _unres.append(f'{cell(r, "通道名")}(组 {gname} 的 base/width 非法)')
                                    continue
                            if not a:
                                continue
                            key = (slave, rtype, a.lower())
                            nm = cell(r, '通道名') or '(无名)'
                            if key in seen_addr and seen_addr[key] != nm:
                                clash_all.append(f'[{_mid}] 从站{key[0] or "?"}/{rtype} {a}: '
                                                 f'{seen_addr[key]} 与 {nm}')
                            else:
                                seen_addr[key] = nm
                        if _unres:
                            clash_all.append(f'[{_mid}] 地址组未声明/非法：{_unres[:3]}')
                    add('channels:addr_unique', 'error', not clash_all,
                        '' if not clash_all else
                        f'{len(clash_all)} 处地址冲突（同一机型、同一从站、同一地址空间内'
                        f'两条通道占用同一寄存器 ⇒ 会读到同一个值，数据是错的但不报错）：'
                        f'{clash_all[:3]}')

                # ⑤ 单位受控词表（标准试验台 教训：同一物理量出现 `°F` 与 `F` 两种写法）
                #    ★ 口径：**"要给人看/要判定"的量必须有单位** —— 本条只管这一件事。
                #    ★★ 2026-10-08 改判据（真实缺陷，建 标准试验台 档案时暴露）：
                #      原实现要求 **所有 AI/AO 都必须有单位**。而实测 标准试验台：
                #        · AO **50 条全部没有单位**（它们是 PID 输出 0–100% 与使能类控制量）；
                #        · AI 里 42 条没有单位（PID 的 FF/MAN/OPR 内部通道）。
                #      ⇒ 原判据把一个**合法的设计**（控制量/内部量不带工程单位）
                #        判成 119 条 error。而"为了让校验变绿去给它们编个单位"
                #        是**伪造元数据** —— 比报警更糟。
                #      ⇒ 改为：**只有"够格算物理量"的通道才要求单位**，
                #        判据沿用本工程既有的 `is_physical` 口径
                #        （照 标准试验台：**用"字段是否为空"自然区分**，不加类型枚举）。
                #        - 有量程（上下限至少一个非空）⇒ 是测量量 ⇒ **必须有单位**；
                #        - 无量程 ⇒ 控制/内部量 ⇒ **不要求**单位，但**若填了**就得在词表内
                #          （填了却不在词表，仍然是"同一量多写法"的病，要报）。
                if '工程单位' in idx:
                    vocab = _load_unit_vocabulary(profile_dir)
                    if vocab:
                        # ★★ 2026-10-08：历史写法按**等价**接受（需求方裁定「收进词表」）。
                        #   ★ 为什么不能直接报 error 了事：标准试验台 有 27 条通道用
                        #     `VAC`/`AMP`/`癋`/`F`/`VDC`，而 `write_active` 是 fail-closed
                        #     ⇒ 这台设备**在 P12 里没法被标记为当前档案**，
                        #       「载入→校验→应用」整条链断在第一步。
                        #   ★ 口径：`channels.csv` 记录"设备实际怎么写的"，
                        #     词表记录"我们认哪些写法" —— 该改的是**认法**，不是**记录**。
                        #   ★ 等价表**只作用于校验**：不换算、不改写入、不改显示。
                        aliases = _load_unit_aliases(profile_dir)
                        alias_used = {}
                        bad_u = []
                        bad_range = []
                        for r in data_rows:
                            ct = cell(r, '通道类型').upper()
                            u = cell(r, '工程单位')
                            if ct not in ('AI', 'AO'):
                                continue
                            lo = cell(r, '量程下限')
                            hi = cell(r, '量程上限')
                            measurable = bool(lo or hi)
                            if u:
                                if u in vocab:
                                    pass
                                elif u in aliases:
                                    # 认，但**记下来**（用了哪些历史写法要可见，
                                    # 不能"悄悄地认了" —— 否则词表纪律形同虚设）
                                    alias_used[u] = alias_used.get(u, 0) + 1
                                else:
                                    bad_u.append(f'{cell(r, "通道名")}={u}')
                            elif measurable:
                                # 有量程却没单位 ⇒ 这个"工程值"没有量纲，无法解释
                                bad_range.append(f'{cell(r, "通道名")}')
                        detail = ''
                        if bad_u:
                            detail += (f'{len(bad_u)} 条单位不在受控词表内'
                                       f'（词表见 config/units.json）：{bad_u[:4]}')
                        if bad_range:
                            if detail:
                                detail += '；'
                            detail += (f'{len(bad_range)} 条**有量程却无单位**'
                                       f'（工程值无量纲，无法解释）：{bad_range[:4]}')
                        add('channels:units', 'error', not (bad_u or bad_range), detail)
                        # ★ 用了历史写法的，单列一条 **warn**：不拦（已按等价认），
                        #   但必须看得见 —— 否则"同一量多写法"这条纪律会重新失守。
                        if alias_used:
                            desc = '、'.join(
                                f'{k}×{n}（照 {aliases[k]}）'
                                for k, n in sorted(alias_used.items()))
                            add('channels:units_alias', 'warn', False,
                                f'{sum(alias_used.values())} 条通道用了**历史单位写法**，'
                                f'已按等价接受（不改数据、不做换算）：{desc}。'
                                f'规范写法见 config/units.json；'
                                f'是否统一改写由需求方决定（改写会丢交/直流等区分信息）')
                        else:
                            add('channels:units_alias', 'warn', True, '')
                    else:
                        add('channels:units', 'warn', False,
                            '未找到 config/units.json —— 单位未做受控校验')

                # ⑥ 校准元数据必须登记（标准试验台「24/349」同型缺陷）
                #    ★ 口径：**参与计量的量（AI）**须有容差与校准周期；
                #      DO/DI 不参与计量 ⇒ 不要求。
                #    ★ level 取 `warn`：本机校准台账尚在现场补齐，一上来就 error
                #      会把既有可用档案全卡死；但**必须报出来** ——
                #      静默放过才是真正的问题。台账补齐后可升级为 error。
                if '容差值' in idx and '校准周期天' in idx:
                    miss = []
                    for r in data_rows:
                        if cell(r, '通道类型').upper() != 'AI':
                            continue
                        gaps = [c for c in ('容差值', '校准周期天') if not cell(r, c)]
                        if gaps:
                            miss.append(f'{cell(r, "通道名")}(缺{"/".join(gaps)})')
                    add('channels:calib_meta', 'warn', not miss,
                        '' if not miss else
                        f'{len(miss)} 条测量通道未登记校准信息：{miss[:4]}'
                        f' —— 缺它这份数据的放行资格不明')

                # ★★ 2026-10-08 新增（**落实 R6 / 对标 标准试验台 缺陷 D49**）：
                #     **修改痕迹列**（`修改时间` / `修改人`）。
                #   ★ 缺陷形态：标准试验台 的通道配置**没有任何修改痕迹字段** ⇒
                #     无法追溯"谁何时改了哪条通道"（而同一台设备的 Agenda 库**有**）。
                #   ★ 取 `warn` 而不是 error：**已有档案的历史行填不出真实时间**
                #     （编一个时间就是造假）⇒ 不能因为"列不存在"就卡死档案；
                #     但**必须报出来**，否则新档案会继续不带痕迹。
                #   ★ 盖章逻辑在 `ui_server._write_channels_to`（只盖"真的变了"的行）。
                if '通道名' in idx:
                    _trace_missing = [c for c in ('修改时间', '修改人') if c not in idx]
                    add('channels:trace', 'warn', not _trace_missing,
                        '' if not _trace_missing else
                        f'通道表缺修改痕迹列 {_trace_missing}'
                        f'（标准试验台 D49：无法追溯"谁何时改了哪条通道"）'
                        f' —— 加这两列后，保存时会**只给真的变了的行**盖章')

                # ★★ 2026-10-08 新增（**落实 R6 / 对标 标准试验台 缺陷 D4**）：
                #     仪表的**两个误差指标**要分开存：
                #       `仪表格级`（手册的 `Accuracy Requirement`，仪表格级）
                #       `校准允差`（手册的 `Allowable Error`，校准判定允差）
                #   ★ 缺陷形态：标准试验台 把这两个**压成一个容差字段** ⇒
                #     将来按格级换表/选型时**没有依据**；也无法区分
                #     "仪器本身超差"与"校准判定放宽"。
                #   ★ 取 `warn`：新增字段，老档案没有不算错（`容差值` 仍用于判定）。
                _pair = [c for c in ('仪表格级', '校准允差') if c not in idx]
                if _pair and '容差值' in idx:
                    add('channels:calib_pair', 'warn', not _pair,
                        '' if not _pair else
                        f'通道表缺 {_pair}（手册 Table 6-1 的 '
                        f'`Accuracy Requirement` / `Allowable Error` 两个指标）'
                        f' —— 标准试验台 D4：两个指标压成一个就丢了"选型依据"')
        except Exception as exc:                              # noqa: BLE001
            add('channels:cols', 'error', False, f'通道表解析失败: {exc}')

    # 4) 阈值：复用落盘校验（缺限值段会让安全限值静默回退默认值）
    thp = os.path.join(profile_dir, 'thresholds.json')
    if os.path.isfile(thp):
        try:
            th = _read_json(thp)
        except Exception as exc:                              # noqa: BLE001
            th = None
            add('thresholds:parse', 'error', False, f'thresholds.json 解析失败: {exc}')
        if th is not None:
            ok = isinstance(th, dict) and any(s in th for s in THRESHOLD_SECTIONS)
            add('thresholds:sections', 'error', ok,
                '' if ok else '缺少限值段（至少一个：' + '/'.join(THRESHOLD_SECTIONS) + '）')

    # 5) 计算通道引用：配了却引用不存在的通道 ⇒ 永远算不出值（引擎静默跳过）
    calcp = os.path.join(profile_dir, 'calc_channels.json')
    if os.path.isfile(calcp):
        try:
            from framework.calc import CalcEngine
            known = set(_read_channel_names(profile_dir))
            # ★ `validate_all` 返回的是 **{通道名: [问题,...]}**，不是带 'problems' 键的字典。
            #   按 'problems' 取值会永远拿到空列表 —— 校验项静默失效，
            #   坏的计算配置会被当成"通过"。这里按真实结构展开。
            # ★ C2：带上档案声明的宏，否则"用到宏的公式"会被误判为非法
            _eng = CalcEngine.from_file(
                calcp, n=0, funcs_path=os.path.join(profile_dir, 'calc_funcs.json'))
            report = _eng.validate_all(known or None)
            problems = []
            if isinstance(report, dict):
                for cname, plist in report.items():
                    for p in (plist or []):
                        problems.append(f'{cname}: {p}')
            add('calc:refs', 'error', not problems, '; '.join(problems[:5]))
        except Exception as exc:                              # noqa: BLE001
            add('calc:refs', 'error', False, f'计算通道校验失败: {exc}')

    # 6) 工位定义：档案里**已经写着**的 stations 也必须校验。
    #    ★ 真实缺口（审查确认）：原先只在 `save_stations` 时校验，`validate_profile` 完全不看
    #      `stations` ⇒ 手工改过/遗留的坏工位（未知通道名、重复 id、空名称）也能通过校验、
    #      被 `write_active` 标成"当前档案"，然后在 P1 上渲染出一堆永远取不到值的格子。
    #      校验与写入口径必须**同一套**（复用 validate_stations，避免两处漂移）。
    _st_rows = _read_channel_rows(profile_dir)
    _known_names = [r.get('通道名') for r in _st_rows if r.get('通道名')]
    _st_declared = prof.get('stations') if isinstance(prof, dict) else None
    if _st_declared:
        try:
            validate_stations(_st_declared, _known_names)
            add('stations:valid', 'error', True, '')
        except ValueError as exc:
            add('stations:valid', 'error', False, f'工位定义不合法：{exc}')

    # 6.2) 物理设备清单（设备接入 2.0：devices.json 存在时才校验，旧档案零回归）
    _dev_path = os.path.join(profile_dir, 'devices.json')
    if os.path.isfile(_dev_path):
        try:
            from framework import device_compiler as _dc
            _dcfg = _read_json(_dev_path)
            _root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            _cmap = _dc.load_catalog_map(_dc.default_catalog_dir(_root_dir))
            _dres = _dc.validate_devices_config(_dcfg, _cmap)
            add('devices:valid', 'error', _dres['ok'],
                '' if _dres['ok'] else '；'.join(_dres['errors'][:5]))
            for _w in (_dres.get('warnings') or []):
                add('devices:warn', 'warn', False, _w)
        except Exception as exc:                              # noqa: BLE001
            add('devices:valid', 'error', False, f'devices.json 解析或校验失败：{exc}')

    # 6.5) ★★ 受试件称谓（`nomenclature`）：一台设备的"被测物叫什么"必须由**档案**声明。
    #   ★ 为什么必须由档案声明（2026-10-08，需求方实测指出）：
    #     P1 工位卡上原先**写死**「电池 / 电池序列号 / 电池构型」——
    #     那是 通用台架（电池充放电设备）的语境。
    #     载入 标准试验台（液压泵马达试验台）后，卡上照样显示「电池」，
    #     而它测的是**泵/马达等部件** —— 现场一眼就看出不对。
    #   ★ 危害不止"字不对"：它会让操作员**按错误的语义去登记**
    #     （把泵的件号填进"电池序列号"），而登记值是终止电压等判定的输入。
    #   ★ 正确做法：框架提供**机制**（登记 + 构型 → 参数），
    #     档案提供**称谓**（这台设备的被测物叫什么、构型叫什么）。
    #     与 R4「设备差异全部走 profiles 配置」同一条纪律。
    #   ★ 校验口径：**只查形状，不查用词** ——
    #     词是设备语境（"电池"/"部件"/"工件"都对），框架没有资格规定该叫什么；
    #     但结构必须齐（三项称谓都是非空字符串，否则界面上会出现空白标签）。
    _nom = prof.get('nomenclature') if isinstance(prof, dict) else None
    if _nom is None:
        # 不声明 ⇒ 合法（旧档案零回归）：前端会退回框架默认称谓
        add('nomenclature:valid', 'error', True, '')
    elif not isinstance(_nom, dict):
        add('nomenclature:valid', 'error', False,
            f'nomenclature 必须是对象，收到 {type(_nom).__name__}')
    else:
        _bad_nom = [k for k in ('item', 'serial', 'variant')
                    if not str(_nom.get(k) or '').strip()]
        add('nomenclature:valid', 'error', not _bad_nom,
            '' if not _bad_nom else
            f'nomenclature 缺少非空称谓：{_bad_nom}'
            f'（三项分别用于"受试件/序列号/构型"的界面标签）')

    # 7) 工序：必须至少有一份**可用**的工序。
    #    ★ 真实缺口：模板的 procedures.json 是**空数组** `[]` —— 它"能解析"，于是初版
    #      校验把它算作"有工序"、报 ok=true，而这份档案**根本开不了工**（假通过）。
    #      "能解析"不等于"能用"：可用 = 至少一条带 paragraphs/test_points 的工序。
    pdir = os.path.join(profile_dir, 'procedures')
    usable = []
    if os.path.isdir(pdir):
        for fn in sorted(os.listdir(pdir)):
            if not fn.endswith('.json'):
                continue
            try:
                data = _read_json(os.path.join(pdir, fn))
            except Exception:                                 # noqa: BLE001
                continue
            items = data if isinstance(data, list) else [data]
            if any(isinstance(it, dict)
                   and (it.get('paragraphs') or it.get('test_points'))
                   for it in items):
                usable.append(fn)
    add('procedures:any', 'error', bool(usable),
        '' if usable else 'procedures/ 下没有可用的工序（空数组/占位文件不算）'
                          ' —— 该档案无法开工')

    # 7b) ★★ 2026-10-08 新增（**落实 R6 / 对标 标准试验台 缺陷 D2 + D56 + D61**）：
    #     **工序引用完整性** —— 逐条校验「参数链接 → 通道」能不能解析。
    #   ★ 缺陷形态（标准试验台 的实证）：它的绑定层有 **2 条真悬空引用**
    #     （`ParameterLinks.IDParamLink=143/144` → `UUT_Solenoid_1/2_VDC`，
    #      在 `.hdwr` 与 `.calc` 里都不存在），而**没有任何机制报出来** ⇒
    #     **静默失效**：不报错、不告警，直到某次试验需要那个量才发现。
    #   ★ 我们这边的同型风险：工序里打错一个 `ts_param`（或写了个不存在的 `param_link`），
    #     执行器运行期只会 `continue` 跳过（`_judge` / `capture_now` 都是"取不到就跳过"）
    #     ⇒ **同样是静默**：屏幕上那一格空着，没人知道是"打错了"还是"设备没这个量"。
    #   ★ 判据（三条，全部 error —— 这是**配置层就能判定的错**，不该留到现场）：
    #     ① 每个 `param_link` 必须在 `parameter_links` 里**存在**；
    #     ② 链接的 `ts_param`（替换 `{n}` 后）必须是本档案 `channels.csv` 里的**通道**；
    #     ③ 链接的 `ts_param` 不得为空。
    #   ★ 例外（**按契约跳过**，不算错）：`User` / `Special` 开头的目标 ——
    #     它们是"操作员手输"与"计算量"，本框架按前缀显式跳过（不是悬空）。
    _ch_names = set()
    _cp = os.path.join(profile_dir, 'channels.csv')
    if os.path.isfile(_cp):
        try:
            with io.open(_cp, encoding='utf-8-sig', newline='') as _f:
                for _r in csv.DictReader(_f):
                    _n = str(_r.get('通道名') or '').strip()
                    if _n:
                        _ch_names.add(_n)
        except Exception:                                     # noqa: BLE001
            pass
    # 通道名 → 原通道名（供 D57 的 E 号回退比对；原通道名不在下发白名单里）
    # ★★ 第 29 轮（Q5）：同时收一份**描述** —— 非 E 号的语义比对要看它。
    #   例：`E683` 的描述是 `PRESSURE 3 - PUMP INLET PSI`，别名却写 `PUMP OUTLET`
    #   ⇒ 两边都没有 E 号可比时，**只有描述能判出这个矛盾**。
    _orig_by_name = {}
    _desc_by_name = {}
    if os.path.isfile(_cp):
        try:
            with io.open(_cp, encoding='utf-8-sig', newline='') as _f:
                for _r in csv.DictReader(_f):
                    _n = str(_r.get('通道名') or '').strip()
                    if _n:
                        _orig_by_name[_n] = str(_r.get('原通道名') or '')
                        _desc_by_name[_n] = str(_r.get('描述') or '')
        except Exception:                                     # noqa: BLE001
            pass
    if usable and _ch_names:
        _bad_refs = []
        for fn in usable:
            try:
                data = _read_json(os.path.join(pdir, fn))
            except Exception:                                 # noqa: BLE001
                continue
            for it in (data if isinstance(data, list) else [data]):
                if not isinstance(it, dict):
                    continue
                links = it.get('parameter_links') or {}
                for para in (it.get('paragraphs') or []):
                    for tp in (para.get('test_points') or []):
                        for ps in (tp.get('params') or []):
                            lk = str(ps.get('param_link') or '').strip()
                            if not lk:
                                continue
                            if lk not in links:
                                _bad_refs.append(f'{fn}:{tp.get("tp_id")} 链接 `{lk}` 不存在')
                                continue
                            tgt = str((links.get(lk) or {}).get('ts_param') or '').strip()
                            if not tgt:
                                _bad_refs.append(f'{fn}:{tp.get("tp_id")} 链接 `{lk}` 的 ts_param 为空')
                                continue
                            if tgt.startswith(('User', 'Special')):
                                continue          # 操作员输入 / 计算量：按契约跳过
                            tgt_sub = tgt.replace('{n}', '0')
                            if tgt_sub not in _ch_names and tgt not in _ch_names:
                                _bad_refs.append(
                                    f'{fn}:{tp.get("tp_id")} `{lk}`→`{tgt}` 不是本档案的通道')
        add('procedures:link_refs', 'error', not _bad_refs,
            '' if not _bad_refs else
            f'{len(_bad_refs)} 处工序引用解析不了（打错就**静默空读数**，'
            f'与 标准试验台 的"删除无级联清理"同型）：{_bad_refs[:3]}')

        # 7b-2) ★★ 2026-10-08 新增（**落实 R6 / 对标 标准试验台 缺陷 D57**）：
        #     **别名 ↔ 目标通道 的语义一致性**（不只是"能不能解析"）。
        #   ★ 缺陷形态（标准试验台 的实证）：`ParameterLinks.IDParamLink=57` 的别名是
        #     `EV451 PUMP INLET MEASURE CMD`，而它的 `TSParamName` 是
        #     `Pump_Output_Isolator_CMD` ⇒ **该参数实际动作可能与名称不符**，
        #     **操作员按名称理解就会出错**（源件列 🟠 中高）。
        #   ★ 判据（可自动判的那一半）：**别名里写的 `E###` 与目标通道的 `E###`
        #     必须相交**（无 E 号则跳过）。为什么用"相交"而不是"相等"：
        #     实测有合并名（如别名 `UUT MOTOR SUPPLY FLOW E650` 指向
        #     `…E650_E660…`）⇒ 交集非空即为一致；**完全不相交**才是错配。
        #   ★ 为什么这条与 `link_refs` 分开：`link_refs` 查"**能不能解析**"，
        #     这条查"**指得对不对**" —— 指向一个**存在但错误**的通道，
        #     前者**照样通过**（实测确认）。
        _alias_bad = []
        _e_re = re.compile(r'E(\d{3})')
        for fn in usable:
            try:
                data = _read_json(os.path.join(pdir, fn))
            except Exception:                                 # noqa: BLE001
                continue
            for it in (data if isinstance(data, list) else [data]):
                if not isinstance(it, dict):
                    continue
                links = it.get('parameter_links') or {}
                for lk, lv in links.items():
                    if not isinstance(lv, dict):
                        continue
                    al = str(lv.get('alias') or '')
                    tg = str(lv.get('ts_param') or '')
                    a_e = set(_e_re.findall(al))
                    if not a_e:
                        continue                    # 别名没写 E 号 ⇒ 无从判
                    t_e = set(_e_re.findall(tg))
                    # 目标名里没有 E 号时，再从档案通道表的「原通道名」找一次
                    if not t_e and _orig_by_name.get(tg.replace('{n}', '0')):
                        t_e = set(_e_re.findall(_orig_by_name[tg.replace('{n}', '0')]))
                    if not t_e:
                        continue                    # 目标确实不带 E 号 ⇒ 不妄断
                    if not (a_e & t_e):
                        _alias_bad.append(
                            f'{fn}: `{lk}` 别名「{al[:40]}」写的是 E{"E".join(sorted(a_e))}，'
                            f'而目标是 `{tg}`（E{"E".join(sorted(t_e))}）')
        # 7b-3) ★★ 第 29 轮（Q5：把 D57 那条从"只比 E 号"扩到**非 E 号的语义**）
        #   ★ 缺口形态：`procedures:alias_target` 只在**两边都写了 E 号**时才拦得住；
        #     而"进出口/供回/充放"这类区分常常**没有 E 号** —— 别名写 `PUMP OUTLET`、
        #     目标是 `PRESSURE 3 - PUMP INLET PSI`，E 号比对**完全看不到**这个矛盾。
        #   ★ 判据是**硬矛盾**（不是模糊相似度）：别名里出现了方向词 A、且**不含** B，
        #     而目标的（名字 + 原通道名 + 描述）里出现了 B、且**不含** A ⇒ 明确对不上。
        #     ★ 只有在**两边都明确写了相反方向**时才报 —— 词表不全不会造成假阳性
        #       （没写就是不判，而不是猜）。
        #   ★ 为什么拼进 `_alias_bad` 用同一个 check 名：两者是**同一件事**的两种证据
        #     （"指得对不对"），分成两条会让看的人以为是两个独立问题。
        _DIR_PAIRS = (('INLET', 'OUTLET'), ('SUPPLY', 'RETURN'),
                      ('CHARGE', 'DISCHARGE'), ('FILL', 'DRAIN'))
        for fn in usable:
            try:
                data = _read_json(os.path.join(pdir, fn))
            except Exception:                                 # noqa: BLE001
                continue
            for it in (data if isinstance(data, list) else [data]):
                if not isinstance(it, dict):
                    continue
                for lk, lv in (it.get('parameter_links') or {}).items():
                    if not isinstance(lv, dict):
                        continue
                    al = str(lv.get('alias') or '').upper()
                    tg = str(lv.get('ts_param') or '')
                    if not al or not tg:
                        continue
                    _k = tg.replace('{n}', '0')
                    tgt_txt = ' '.join((tg, _orig_by_name.get(_k, ''),
                                        _desc_by_name.get(_k, ''))).upper()
                    for _A, _B in _DIR_PAIRS:
                        if _A in al and _B not in al and _B in tgt_txt and _A not in tgt_txt:
                            _alias_bad.append(
                                f'{fn}: `{lk}` 别名写的是 **{_A}**，而目标 `{tg}` 是 **{_B}**'
                                f'（E 号比不出这个矛盾，靠语义判出）')

                        elif _B in al and _A not in al and _A in tgt_txt and _B not in tgt_txt:
                            _alias_bad.append(
                                f'{fn}: `{lk}` 别名写的是 **{_B}**，而目标 `{tg}` 是 **{_A}**'
                                f'（E 号比不出这个矛盾，靠语义判出）')
        add('procedures:alias_target', 'error', not _alias_bad,
            '' if not _alias_bad else
            f'{len(_alias_bad)} 处**别名与目标通道对不上**（标准试验台 D57：'
            f'按名称理解会出错）：{_alias_bad[:2]}')



    # 7c) ★★ 2026-10-08 新增（**落实 R6 / 对标 标准试验台 缺陷 D36 + D58**，源件列为 🔴 高）：
    #     **PID 输出独占校验** —— 同一输出通道不得被两个回路驱动，**除非显式声明共用**。
    #   ★ 缺陷形态（标准试验台 的实证，是它最要紧的三角风险之一）：
    #     "同一输出通道被两个回路驱动"**只能靠人工对比 Output Channel 字符串发现**，
    #     配置里没有声明、也没有校验 ⇒ 存在"两个回路同时驱动同一伺服阀"的窗口，
    #     而**配置层看不出、静态审计也验证不了**。
    #   ★ 我们这边的实测（本轮新发现）：`profiles/demo-bench/loops.json` 里
    #     `AO_CH4_E727_629_PUMP_OUT_PSI_LOW` 与 `AO_CH5_E728_627_PUMP_OUT_PSI_HIGH`
    #     **各被 2 个回路引用** ⇒ **我们复现了 D36**。
    #   ★ 判据：按 `out_channel` 分组；一组里 >1 个回路 ⇒ **error**，
    #     **除非**该组每个回路都写了 `shared_output_ok: true` **且**给了 `shared_output_why`。
    #     ⇒ 这样"共用"这件事**从隐性变成显式**（D36 的建议原文就是
    #       "在配置里加'输出独占'声明 + 启动校验"），而**没声明就报错**。
    _lp = os.path.join(profile_dir, 'loops.json')
    if os.path.isfile(_lp):
        try:
            _ld = _read_json(_lp)
            _loops = (_ld or {}).get('loops') or []
            _by_out = {}
            for _l in _loops:
                if not isinstance(_l, dict):
                    continue
                _o = str(_l.get('out_channel') or '').strip()
                if _o:
                    _by_out.setdefault(_o, []).append(_l)
            _conf = []
            for _o, _grp in _by_out.items():
                if len(_grp) < 2:
                    continue
                _declared = all(bool(_l.get('shared_output_ok'))
                                and str(_l.get('shared_output_why') or '').strip()
                                for _l in _grp)
                if not _declared:
                    _conf.append('%s ← %s' % (
                        _o, [str(_l.get('name') or _l.get('index')) for _l in _grp]))
            add('loops:out_unique', 'error', not _conf,
                '' if not _conf else
                f'{len(_conf)} 个输出通道被**多个回路**驱动且**未显式声明共用**'
                f'（标准试验台 D36：配置层看不出、可能同时驱动同一执行机构）：{_conf[:2]}')
        except Exception as _exc:                             # noqa: BLE001
            add('loops:out_unique', 'error', False,
                f'loops.json 解析失败: {_exc}')

    errors = [c for c in checks if c['level'] == 'error' and not c['ok']]
    return {'ok': not errors, 'checks': checks}


def list_profiles(profiles_dir: str) -> list:
    """列出全部档案及其校验摘要（含模板，模板标记 is_template）。"""
    out = []
    if not os.path.isdir(profiles_dir):
        return out
    for name in sorted(os.listdir(profiles_dir)):
        pdir = os.path.join(profiles_dir, name)
        if not os.path.isdir(pdir):
            continue
        is_tpl = name == TEMPLATE_DIRNAME
        prof = {}
        pj = os.path.join(pdir, 'profile.json')
        if os.path.isfile(pj):
            try:
                prof = _read_json(pj)
            except Exception:                                 # noqa: BLE001
                prof = {}
        rep = validate_profile(pdir)
        out.append({
            'name': name,
            'is_template': is_tpl,
            'profile_name': prof.get('profile_name', ''),
            'description': prof.get('description', ''),
            'machine_ids': prof.get('machine_ids') or [],
            'default_machine': prof.get('default_machine', ''),
            'machines': prof.get('machines') or {},
            'hardware': prof.get('hardware') or {},
            'ui': prof.get('ui') or {},
            'ok': rep['ok'],
            'errors': [c for c in rep['checks'] if c['level'] == 'error' and not c['ok']],
            'warns': [c for c in rep['checks'] if c['level'] == 'warn' and not c['ok']],
        })
    return out


#: 设备配置里"可整份复制"的项（不含 profile.json/channels.csv —— 那两个各有专门入口）
CONFIG_FILES = ('thresholds.json', 'calc_channels.json', 'loops.json',
                'calc_funcs.json', 'devices.json')
CONFIG_DIRS = ('procedures', 'reports')

#: profile.json 里**属于设备形态**、应当随范例档案一起搬过来的**顶层段**。
#  ★★ 2026-10-08 补（模拟 标准试验台 档案时抓到的真实缺口）。
#   ★ 缺陷：原先只搬 `hardware` / `ui` / `machines` 三段，而一台设备的**形态**
#     还写在这几段里：
#       `opcua`     —— OPC UA 端点（缺了 ⇒ 校验报"档案未闭环"、连不上对端）
#       `monitor`   —— 未开工只读轮询形态（缺了 ⇒ 试验台开机看不到数）
#       `stations`  —— P12 工位定义（缺了 ⇒ P1 退回"按通道号一排卡"）
#       `retention` —— 日志配额（缺了 ⇒ 用框架默认值，可能与本机磁盘不符）
#     ⇒ 复制配置时漏掉它们，新档案会"通道表对了、设备配置也像模像样"，
#       但**形态全丢**：界面退化成通用样子、OPC UA 连不上、工位定义消失。
#   ★ 为什么不连 `profile_name` / `description` / `machine_ids` / `machines` 一起搬：
#     那几项是**身份**（"这台设备叫什么"），由建档/编辑身份入口负责；
#     搬过来会把目标档案的身份覆盖掉（同一份档案被"复制成"范例的名字）。
CARRIED_SECTIONS = ('opcua', 'monitor', 'stations', 'retention')

#: 通道数上限。
#  ★★ 2026-10-08 由 **256 放宽到 4096**（模拟 标准试验台 档案时抓到的真实缺陷）。
#   ★ 缺陷现象：标准试验台 有 **349** 个通道，而 P12「从模板新建档案」的通道数
#     写死 `max="256"`、后端也写死 `1..256` ⇒ **这台设备根本建不出来**，
#     报错还是"通道数必须在 1..256 之间"（听起来像操作员填错了，其实是判据太窄）。
#   ★ 为什么原来写 256：它是"按已见过的设备"定的经验值（通用台架 是 4/8 通道），
#     不是任何规格书的约束 —— 又一个**把当前设备当成通用规律**的例子。
#   ★ 为什么是 4096 而不是"不限制"：这个数会进 `channels.csv` 的校验与
#     UI 的 `max` 属性，完全不限制就失去了"打字打错一个 0"的拦截能力。
#     4096 对测控设备是足够宽的上界，同时仍能挡住 100 万这种明显误输入。
#   ★ 单一来源：本常量是**唯一**判据，前端通过 `/api/ui` 拿到它渲染 `max`
#     （前端不再自己写一个数字 —— 两处各写一份必然漂移）。
MAX_CHANNELS = 4096


def copy_device_config(profiles_dir: str, name: str, src: str) -> dict:
    """把范例档案的**设备配置**整份复制到目标档案（阈值/计算/回路/工序/报告模板）。

    ★ 为什么需要它（真实缺口）：P12 原先只能复制**通道表**，于是"新建档案"出来的
      thresholds/calc/loops 是模板占位、procedures 是**空数组** —— 档案看着"校验通过"，
      实际开不了工。接入一台设备必须能把设备配置一起带过来，否则只能手工抄文件。
    ★ 只搬运、不判断：寄存器/系数/限值对本设备是否成立由人核对，返回值里带 warning。
    ★ 不动 profile.json 与 channels.csv：身份与通道各有专门入口，避免"复制把身份也覆盖了"。
    """
    safe_name = validate_name(name)
    safe_src = validate_name(src)
    dst_dir = _profile_dir(profiles_dir, safe_name)
    src_dir = _profile_dir(profiles_dir, safe_src)
    if not os.path.isdir(dst_dir):
        raise ValueError(f'目标档案 {safe_name} 不存在（先建档案）')
    if not os.path.isdir(src_dir):
        raise ValueError(f'范例档案 {safe_src} 不存在')
    if safe_name == safe_src:
        raise ValueError('范例档案与目标档案相同，无需复制')
    copied = []
    for rel in CONFIG_FILES:
        s = os.path.join(src_dir, rel)
        if os.path.isfile(s):
            shutil.copy2(s, os.path.join(dst_dir, rel))
            copied.append(rel)
    for sub in CONFIG_DIRS:
        s = os.path.join(src_dir, sub)
        if os.path.isdir(s):
            shutil.copytree(s, os.path.join(dst_dir, sub), dirs_exist_ok=True)
            copied.append(sub + '/')
    # ★ 身份与机型块也要带过来（但**不覆盖**目标档案自己的身份/工位）：
    #   模板里的 `hardware.vendor/transport`、`machines.*.ports` 都是 `【未验证】` 占位符，
    #   只复制文件的话新档案会被判"**档案未闭环**"（界面按规格 §3.1 把判定按钮置灰）。
    #   同一设备族接入时，串口/机型块本来就该沿用范例档案的既有配置。
    dst_pj = os.path.join(dst_dir, 'profile.json')
    src_pj = os.path.join(src_dir, 'profile.json')
    if os.path.isfile(dst_pj) and os.path.isfile(src_pj):
        dst_prof = _read_json(dst_pj)
        src_prof = _read_json(src_pj)
        if isinstance(dst_prof, dict) and isinstance(src_prof, dict):
            if isinstance(src_prof.get('hardware'), dict):
                dst_prof['hardware'] = dict(src_prof['hardware'])
                copied.append('profile.hardware')
            if isinstance(src_prof.get('ui'), dict) and src_prof['ui']:
                dst_prof['ui'] = dict(src_prof['ui'])
                copied.append('profile.ui')
            src_machines = src_prof.get('machines') or {}
            dst_machines = dst_prof.get('machines') or {}
            merged = dict(dst_machines)
            for mid in (dst_prof.get('machine_ids') or []):
                if mid in src_machines:
                    merged[mid] = dict(src_machines[mid])
            dst_prof['machines'] = merged
            copied.append('profile.machines')
            # ★★ 2026-10-08 补：把**设备形态**的顶层段也搬过来（见 CARRIED_SECTIONS）。
            #   ★ 判据：源档案里有、且不是空值 ⇒ 搬。空段不搬（搬了等于把"没有"也覆盖过去）。
            for sec in CARRIED_SECTIONS:
                val = src_prof.get(sec)
                if val in (None, '', [], {}):
                    continue
                dst_prof[sec] = json.loads(json.dumps(val))   # 深拷贝，避免共享引用
                copied.append(f'profile.{sec}')
            with io.open(dst_pj, 'w', encoding='utf-8') as f:
                json.dump(dst_prof, f, ensure_ascii=False, indent=2)
    # ★★ 工位定义（`stations`）自带一条**跨文件一致性**要求：它存的是**通道名**，
    #   而通道表是单独复制的。若只复制了设备配置、没复制通道表（或反过来），
    #   工位里写着的名字在通道表里不存在 ⇒ P1 会显示"N 个通道不在通道表"。
    #   ★ 这里**只报告不阻断**：复制顺序由操作员决定（P12 是两个按钮），
    #     硬拦会把"先配后表"这条正常路径也堵死。把事实说清楚即可。
    warn_extra = ''
    try:
        _known = set(_read_channel_names(dst_dir))
        _st = _read_json(dst_pj).get('stations') or []
        _miss = sorted({str(n) for st in _st for n in (st.get('channels') or [])
                        if str(n) not in _known})
        if _miss:
            warn_extra = (f'；★ 工位定义里有 {len(_miss)} 个通道名不在本档案的通道表内'
                          f'（如 {_miss[0]}）—— 请确认通道表也已复制/填写')
    except Exception:                                         # noqa: BLE001
        pass                                                  # 查不了就不编，不阻断
    return {'name': safe_name, 'from': safe_src, 'copied': copied,
            'warning': '阈值/计算/回路/工序/报告模板、机型块与设备形态段（'
                       + '/'.join(CARRIED_SECTIONS) + '）均按范例档案原样复制，'
                       '必须逐条按本设备资料核对后才能用于判定' + warn_extra}


def create_profile(profiles_dir: str, name: str, description: str = '',
                   machine_id: str = 'M1', channels: int = 1,
                   profile_name: str = '') -> str:
    """从 `_template` 建一份新档案；已存在则拒绝（绝不覆盖别人的档案）。"""
    safe = validate_name(name)
    target = _profile_dir(profiles_dir, safe)
    if os.path.exists(target):
        raise ValueError(f'档案 {safe} 已存在，拒绝覆盖')
    tpl = os.path.join(profiles_dir, TEMPLATE_DIRNAME)
    if not os.path.isdir(tpl):
        raise ValueError(f'模板目录 {TEMPLATE_DIRNAME} 不存在，无法建档案')
    try:
        channels = int(channels)
    except (TypeError, ValueError):
        raise ValueError('通道数必须是整数')
    if channels < 1 or channels > MAX_CHANNELS:
        raise ValueError(f'通道数必须在 1..{MAX_CHANNELS} 之间')
    mid = str(machine_id or '').strip() or 'M1'
    if not MACHINE_ID_RE.match(mid):
        raise ValueError('机型编号只允许字母/数字开头，含 . _ -（如 M4 / M8）')

    shutil.copytree(tpl, target)
    pj = os.path.join(target, 'profile.json')
    prof = _read_json(pj)
    prof['profile_name'] = str(profile_name or safe)
    if description:
        prof['description'] = description
    prof['machine_ids'] = [mid]
    prof['default_machine'] = mid
    machines = prof.get('machines') if isinstance(prof.get('machines'), dict) else {}
    # 模板里的机型键是示例，按用户填的机型重建（不留孤立的示例机型）
    prof['machines'] = {mid: {**(machines.get(mid) or {}), 'channels': channels}}
    prof['machines'][mid].setdefault('ports', {})
    prof['machines'][mid].setdefault('polls', [])
    with io.open(pj, 'w', encoding='utf-8') as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)
    return target


def save_identity(profiles_dir: str, name: str, payload: dict) -> dict:
    """改档案身份（profile_name/description/hardware/machine_ids/default_machine/machines）。

    ★ 只接受白名单键：档案里还有 ui/relay 等段，不能因为"界面上没显示"就被抹掉
      （合并写，不是整体替换）。
    """
    if not isinstance(payload, dict):
        raise ValueError('payload 必须是对象')
    target = _profile_dir(profiles_dir, name)
    pj = os.path.join(target, 'profile.json')
    if not os.path.isfile(pj):
        raise ValueError(f'档案 {name} 不存在')
    prof = _read_json(pj)
    if not isinstance(prof, dict):
        raise ValueError('profile.json 根节点必须是对象')

    if 'profile_name' in payload:
        prof['profile_name'] = str(payload.get('profile_name') or '').strip() or name
    if 'description' in payload:
        prof['description'] = str(payload.get('description') or '')
    if 'hardware' in payload:
        hw = payload.get('hardware')
        if not isinstance(hw, dict):
            raise ValueError('hardware 必须是对象')
        merged = dict(prof.get('hardware') or {})
        merged.update({k: v for k, v in hw.items() if not str(k).startswith('_')})
        prof['hardware'] = merged
    if 'machine_ids' in payload or 'default_machine' in payload or 'machines' in payload:
        mids = payload.get('machine_ids', prof.get('machine_ids'))
        if not isinstance(mids, list) or not mids:
            raise ValueError('machine_ids 必须是非空数组')
        mids = [str(m).strip() for m in mids if str(m).strip()]
        for m in mids:
            if not MACHINE_ID_RE.match(m):
                raise ValueError(f'机型编号不合法: {m}（如 M4 / M8）')
        machines = payload.get('machines', prof.get('machines'))
        if not isinstance(machines, dict):
            raise ValueError('machines 必须是对象')
        clean = {}
        for mid in mids:
            m = machines.get(mid)
            if not isinstance(m, dict):
                raise ValueError(f'机型 {mid} 缺定义')
            try:
                ch = int(m.get('channels'))
            except (TypeError, ValueError):
                raise ValueError(f'机型 {mid} 的通道数必须是整数')
            if ch < 1 or ch > MAX_CHANNELS:
                raise ValueError(f'机型 {mid} 的通道数必须在 1..{MAX_CHANNELS} 之间')
            clean[mid] = {**m, 'channels': ch}
        default = str(payload.get('default_machine') or prof.get('default_machine') or mids[0])
        if default not in mids:
            raise ValueError(f'默认机型 {default} 不在 machine_ids 内')
        prof['machine_ids'] = mids
        prof['machines'] = clean
        prof['default_machine'] = default

    tmp = pj + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)
    # ★★ 写前快照（profile.json 里含 stations 工位定义 —— P12 改坏它是最容易发生的一种）
    backup_tools.snapshot(pj, reason='profile')
    os.replace(tmp, pj)
    return prof


def _read_channel_rows(profile_dir: str) -> list:
    """读该档案 channels.csv 的**全部列**（工位界面的"可用通道池"要显示单位/量程等）。

    ★ 与 `_read_channel_names` 分开：那个只取通道名做引用校验，这个要给界面用，
      列集必须原样保留（换设备换列集，前端不写死列名）。
    """
    path = os.path.join(profile_dir, 'channels.csv')
    if not os.path.isfile(path):
        return []
    try:
        with io.open(path, encoding='utf-8-sig', newline='') as f:
            return [dict(r) for r in csv.DictReader(f)]
    except Exception:                                         # noqa: BLE001
        return []


def _channels_by_number(rows: list) -> dict:
    """{通道号: [通道名, ...]} —— location_map 的键是**通道号**，反推工位要靠它翻译。

    ★ 必须是**一对多**：channels.csv 里同一个通道号对应多条通道（AI/DI/DO/CMD 各一条）。
      早先写成 `{通道号: 通道名}` 会让后一行覆盖前一行，反推出来的工位内容取决于
      CSV 的书写顺序 —— 那是"随机挑一条"，比不反推还坏。
    """
    out = {}
    for r in rows:
        num = str(r.get('通道号') or '').strip()
        cname = str(r.get('通道名') or '').strip()
        if num and cname:
            out.setdefault(num, []).append(cname)
    return out


def _num_sort_key(key):
    """通道号排序键：数字优先按数值排。

    ★ 为什么不直接用字符串序：`'10' < '2'`，人工核对工位顺序时会看到"1、10、2"，
      像是通道丢了。排不动的（非数字键）统一排到后面。
    """
    s = str(key).strip()
    try:
        return (0, int(s), s)
    except (TypeError, ValueError):
        return (1, 0, s)


def derive_stations_from_location_map(prof: dict, rows: list):
    """从既有 `location_map`（{通道号: 工位名}）反推工位定义。返回 (stations, derived)。

    ★ 为什么要有这条：通用台架 这类已闭环档案的工位命名一直只存在于 location_map 里
      （P1/P2 的工位标题就吃它）。P12 要"载入当前设备已有的定义"就不能装作没有，
      但**只能反推、不能编造**（R3）：同名归一组；通道号翻不出通道名的直接丢掉
      （宁缺勿造）；一个都推不出来就返回空列表 + derived='none'，由界面明说
      "档案未定义工位"，而不是替设备起一批名字。
    ★ 同一个通道号下的通道**全部**归入该工位，不做"只挑 AI 类"这类挑选：
      挑哪一类属于设备语义，框架不知道，硬挑就是臆造 —— 反推结果只是起点，
      由人在界面上删到对（界面会明示"由 location_map 反推，需人工核对"）。
    """
    lm = prof.get('location_map') if isinstance(prof, dict) else None
    if not isinstance(lm, dict) or not lm:
        return [], 'none'
    by_num = _channels_by_number(rows)
    groups, order = {}, []
    for num, stname in sorted(lm.items(), key=lambda kv: _num_sort_key(kv[0])):
        stname = str(stname or '').strip()
        cnames = by_num.get(str(num).strip()) or []
        if not stname or not cnames:
            continue
        if stname not in groups:
            groups[stname] = []
            order.append(stname)
        for cname in cnames:
            if cname not in groups[stname]:
                groups[stname].append(cname)
    stations = [{'id': f's{i + 1}', 'name': nm, 'channels': groups[nm]}
                for i, nm in enumerate(order)]
    return stations, ('location_map' if stations else 'none')


def _coerce_stations(raw) -> list:
    """把档案里已有的 stations 段读成前端契约的形状（**读侧宽容，写侧严格**）。

    ★ 读侧为什么宽容：档案可能是人手改过的，缺 id、名字写成 null 都不该让整页读不出来
      —— 但也**不许静默丢工位**（丢掉等于下次保存把它们删掉）。
    ★ 缺 id 时补一个位置键 sN：id 是**技术键**（前端拿它做 DOM id），不是设备事实，
      补它不违反"禁止臆造"；补出来的值会在下次保存时写回档案。
    """
    out = []
    for i, st in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(st, dict):
            continue
        sid = str(st.get('id') or '').strip() or f's{i + 1}'
        chans, seen = [], set()
        for c in (st.get('channels') or []):
            c = str(c).strip()
            if c and c not in seen:
                seen.add(c)
                chans.append(c)
        out.append({'id': sid, 'name': str(st.get('name') or '').strip(),
                    'channels': chans})
    return out


def validate_stations(stations, known_channels) -> list:
    """校验并归一化要落盘的 stations 段；不合法抛 ValueError（fail-closed）。

    ★ 未知通道名**一律拒绝**，绝不自动新建通道：工位里写一个 channels.csv 里不存在的
      名字，运行时永远取不到值（界面上就是一个永远空着的格子），而"通道表少了这一条"
      这件事会被悄悄掩盖。拒绝 + 报出是哪一个，才是可修的错。
    ★ 归一化只保留 id/name/channels 三个键：界面状态（选中/展开/临时颜色）不该顺着
      请求混进档案 —— 档案是设备定义，不是前端草稿纸。
    """
    if stations is None:
        raise ValueError('stations 为空（null），拒绝写入')
    if not isinstance(stations, list):
        raise ValueError(f'stations 必须是数组，收到 {type(stations).__name__}')
    known = set(known_channels or ())
    out, ids = [], set()
    for i, st in enumerate(stations):
        if not isinstance(st, dict):
            raise ValueError(f'第 {i + 1} 个工位不是对象（收到 {type(st).__name__}）')
        sid = str(st.get('id') or '').strip()
        if not sid:
            raise ValueError(f'第 {i + 1} 个工位缺少 id')
        if not STATION_ID_RE.match(sid):
            raise ValueError(f'工位 id 不合法: {sid}'
                             f'（只允许字母/数字开头，含 . _ -）')
        if sid in ids:
            raise ValueError(f'工位 id 重复: {sid}（同一档案内必须唯一）')
        ids.add(sid)
        name = str(st.get('name') or '').strip()
        if not name:
            raise ValueError(f'工位 {sid} 的名称不能为空')
        if len(name) > STATION_NAME_MAX:
            raise ValueError(f'工位 {sid} 的名称过长（最多 {STATION_NAME_MAX} 字）')
        chans = st.get('channels')
        if chans is None:
            chans = []
        if not isinstance(chans, list):
            raise ValueError(f'工位 {sid} 的 channels 必须是数组')
        clean, seen, unknown = [], set(), []
        for c in chans:
            c = str(c).strip()
            if not c:
                continue
            if c not in known:
                unknown.append(c)
            if c in seen:
                raise ValueError(f'工位 {sid} 内通道重复: {c}')
            seen.add(c)
            clean.append(c)
        if unknown:
            raise ValueError(
                f'工位 {sid} 引用了档案通道表里不存在的通道: {unknown[:5]}'
                f'（未知通道一律拒绝，且不会自动新建通道；'
                f'请先在"通道定义"里按设备资料补上该通道）')
        out.append({'id': sid, 'name': name, 'channels': clean})
    return out


def read_stations(profiles_dir: str, name: str) -> dict:
    """读某档案的工位定义 + 可用通道清单（P12 的"载入"）。

    返回 `{name, stations, channels, derived_from, unknown_channels}`：
      derived_from      —— 'stations'（档案里本来就有）/ 'location_map'（反推）/
                           'none'（推不出来，界面必须明说而不是留空让人猜）
      channels          —— 该档案 channels.csv 的**全部列**（前端据此渲染通道池）
      unknown_channels  —— 档案里存了、但通道表里已不存在的通道名

    ★ 显式的空数组 `stations: []` 算"定义过"（derived='stations'），**不回退到反推**：
      否则用户刚把工位全删掉、一刷新又被 location_map 复活，删除就永远不生效。
    ★ unknown_channels 只报不删：读的时候过滤掉未知通道，看起来是"读出来干净"，
      实际上是**下次保存把它们删了** —— 那是静默丢定义。
    """
    safe = validate_name(name)
    target = _profile_dir(profiles_dir, safe)
    rows = _read_channel_rows(target)
    known_set = {str(r.get('通道名') or '').strip() for r in rows}
    known_set.discard('')
    prof = {}
    pj = os.path.join(target, 'profile.json')
    if os.path.isfile(pj):
        try:
            prof = _read_json(pj)
        except Exception:                                     # noqa: BLE001
            prof = {}
    if not isinstance(prof, dict):
        prof = {}
    if isinstance(prof.get('stations'), list):
        stations, derived = _coerce_stations(prof['stations']), 'stations'
    else:
        stations, derived = derive_stations_from_location_map(prof, rows)
    unknown = []
    for st in stations:
        for c in st['channels']:
            if c not in known_set and c not in unknown:
                unknown.append(c)
    return {'name': safe, 'stations': stations, 'channels': rows,
            'derived_from': derived, 'unknown_channels': unknown}


def save_stations(profiles_dir: str, name: str, stations) -> dict:
    """把工位定义合并写进档案 `profile.json` 的 `stations` 段。返回 {ok, count, ...}。

    ★ 合并写（不是整体替换）：profile.json 里还有 ui / hardware / machines /
      relay_controller / temperature 等段 —— 界面只编辑工位，**不能因为"界面上没显示"
      就把它们抹掉**（save_identity 是同一条纪律）。
    ★ 临时文件 + `os.replace`：断电/崩溃时要么是旧档案、要么是新档案，不会留下写了一半
      的 profile.json（档案坏了整台设备起不来）。
    ★ 先校验、后落盘：校验不过抛 ValueError，**一个字节都不写**（fail-closed）。
    """
    safe = validate_name(name)
    target = _profile_dir(profiles_dir, safe)
    pj = os.path.join(target, 'profile.json')
    if not os.path.isfile(pj):
        raise ValueError(f'档案 {safe} 不存在')
    prof = _read_json(pj)
    if not isinstance(prof, dict):
        raise ValueError('profile.json 根节点必须是对象')
    known = set(_read_channel_names(target))
    if not known and isinstance(stations, list) and stations:
        raise ValueError(f'档案 {safe} 没有通道表（channels.csv），无法校验通道归属'
                         f' —— 请先在"通道定义"里建立通道')
    clean = validate_stations(stations, known)
    prof['stations'] = clean
    tmp = pj + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)
    # ★★ 写前快照（profile.json 里含 stations 工位定义 —— P12 改坏它是最容易发生的一种）
    backup_tools.snapshot(pj, reason='profile')
    os.replace(tmp, pj)
    return {'ok': True, 'count': len(clean), 'stations': clean}


def write_active(profiles_dir: str, config_dir: str, name: str) -> str:
    """把某份档案记为"当前档案"。

    ★ 必须诚实：**运行中的实例不会因为写这个文件就换档案**（机型/档案在启动时确定，
      照规格"不提供界面内切换"）。此文件供启动器/下次启动读取 ⇒ 界面必须显示
      "下次启动生效"，不能让人以为点一下就换了。
    """
    safe = validate_name(name)
    target = _profile_dir(profiles_dir, safe)
    if not os.path.isdir(target):
        raise ValueError(f'档案 {safe} 不存在')
    report = validate_profile(target)
    if not report['ok']:
        bad = '; '.join(c['id'] + ': ' + c['detail']
                        for c in report['checks'] if c['level'] == 'error' and not c['ok'])
        raise ValueError('档案校验未通过，拒绝标记为当前档案 —— ' + bad)
    path = os.path.join(config_dir, 'active_profile')
    os.makedirs(config_dir, exist_ok=True)
    tmp = path + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'active_profile': safe}, f, ensure_ascii=False, indent=2)
    backup_tools.snapshot(path, reason='active-profile')
    os.replace(tmp, path)
    return safe


def read_active(config_dir: str) -> Optional[str]:
    """读"当前档案"标记。**读不动或文件损坏 ⇒ 抛 ValueError**（不静默当"没标记"）。

    ★ 为什么不把"损坏"和"没有"都返回 None：这两件事的处理方式**完全不同** ——
       · 没有标记 ⇒ 正常情况（还没人标记过），回退默认档案合理；
       · 标记**损坏** ⇒ 说明有人写过、但内容坏了 ⇒ 必须报出来让操作员修，
         悄悄回退会让"我明明标记过 A，起来却是默认档案"无从追查。
      （自测踩到：第一版就是把两者都返回 None，测试里立刻表现为
        `source='none'` 而不是 `'invalid'` —— 这正是该缺陷的现场形态。）
    """
    path = os.path.join(config_dir, 'active_profile')
    if not os.path.isfile(path):
        return None
    try:
        with io.open(path, encoding='utf-8') as f:
            val = (json.load(f) or {}).get('active_profile')
    except Exception as exc:                                  # noqa: BLE001
        raise ValueError(f'config/active_profile 读不动（文件可能损坏）：{exc}')
    val = str(val or '').strip()
    return val or None


def resolve_active(config_dir: str, profiles_dir: str) -> dict:
    """把"当前档案"标记解析成**可直接用来启动**的结果（fail-closed）。

    返回 `{'name': str|None, 'source': str, 'error': str}`：
      - `source='explicit'` —— 调用方显式指定（`--profile`），不读标记；
      - `source='active'`   —— 读到标记且该档案确实存在；
      - `source='none'`     —— 没有标记（尚无档案被标记过）；
      - `source='missing'`  —— **有标记但档案不在了**（被删/被改名）⇒ 必须报错，
        绝不能静默回退到默认档案：那会让"我在界面上切到了 A，起来却是 B"，
        而操作员**看不出发生了替换**（最坏的一类失败：没有报错的错误）。
      - `source='invalid'`  —— 标记文件读不动（JSON 坏了）。
    """
    try:
        name = read_active(config_dir)
    except ValueError as exc:
        # ★ 损坏**不等于**"没有标记"：必须分开报（见 `read_active` 的说明）
        return {'name': None, 'source': 'invalid', 'error': str(exc)}
    if not name:
        return {'name': None, 'source': 'none', 'error': ''}
    if not validate_name_ok(name):
        return {'name': None, 'source': 'invalid',
                'error': f'config/active_profile 里的档案名不合法：{name!r}'}
    if not os.path.isdir(_profile_dir(profiles_dir, name)):
        return {'name': name, 'source': 'missing',
                'error': f'config/active_profile 指向的档案 {name!r} 不存在'
                         f'（可能已被删除或改名）—— 请到 P12「设备接入」重新标记，'
                         f'或显式用 --profile 指定'}
    return {'name': name, 'source': 'active', 'error': ''}


def validate_name_ok(name: str) -> bool:
    """档案名是否合法（不抛异常的版本，给"只判断不抛"的调用方用）。"""
    try:
        validate_name(name)
        return True
    except ValueError:
        return False