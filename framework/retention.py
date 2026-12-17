# -*- coding: utf-8 -*-
"""ATS922 日志留存 —— 配额 / 轮转 / 归档

★★ 为什么需要这个模块（真实缺陷，不是"最佳实践建议"）★
  2026-09-23 那批记录在交付机上实测长到：
      `logs/` = **1867.6 MB / 1148 个文件**，其中 8 个单文件各 **220.9 MB**。
  而工程内**没有任何轮转/清理逻辑**（`grep -rn "rotate\\|retention\\|cleanup"`
  在 framework/ 下 0 命中）。记录目录和安装盘是**同一个盘**，按这个速率增长，
  迟早把盘写满 —— 而写满的那一刻，**正在跑的安全联锁和记录同时失效**：
  记录 CSV 是判定的证据本体（见 recorder.py 的 flush 注释），
  联锁失效则是安全问题。所以这不是"运维优化"，是**安全前置条件**。

★★ 设计口径 ★
  1. **不删数据，只归档**。轮转 = 压缩 + 移入 `archive/`，永不 unlink。
     证据可以"不常驻"，但不能"消失"（AGENTS.md 的证据纪律）。
     ⇒ 因此默认路径**不提供**任何删除选项。
     ★ 唯一显式例外（WP7，照 标准试验台 Disk Min 的 opt-in 语义）：
     `delete_oldest=true`（**默认 false**）时，磁盘余量低于 `disk_min_gb`
     （默认 20 GB，warn-only 只告警）才从**最旧**的普通日志文件开始删，
     且 `reports/`、`audit/`、`archive/` 与正在写的文件**永不被删**
     （见 `PROTECTED_DELETE_SUBDIRS` / `_disk_min_delete`）。
     这不是"超龄删除"——证据不因为**旧**而删，只因为**盘要满**而删，
     且删的是最旧、压过或可直接删的普通记录，报告与审计永远留下。
  2. **按 profile 配置驱动，不改代码换阈值**（R4）。配额读
     `profile.json` 的 `retention` 段；缺段则用本文件的保守默认值。
  3. **在"开工前"检查，不在"记录中"检查**。轮转要动文件，而记录文件正被
     逐行 flush（recorder.py）。在写入途中搬走文件会让当前会话记录写到
     已被重命名的 inode 上 —— 数据不会丢，但**日志列表里会找不到它**。
     所以本模块由**主管开工前**调用，绝不进入 record() 热路径。
  4. **单文件超限也轮转**。8 个 220.9 MB 的单文件说明"只看总量"不够：
     一个长工序就能写出单个巨型文件，而巨型文件既难打开也难检索。
     ⇒ 同时检查"总量"与"单文件大小"两个维度。
"""
from __future__ import annotations

import gzip
import io
import logging
import os
import shutil
import time

#: 保守默认（字节）。设备档案未配 `retention` 时用这套。
#  ★ 为什么默认值是 8 GB 总量 / 256 MB 单文件：
#    实测单文件峰值 220.9 MB，留约 1.16 倍余量；总量 8 GB 对交付机
#    是可承受的常驻占用，同时给"归档"留出反应时间。
DEFAULT_MAX_TOTAL_BYTES = 8 * 1024 * 1024 * 1024
DEFAULT_MAX_FILE_BYTES = 256 * 1024 * 1024
#: 总量触顶后，向下压到目标的百分比（避免"刚轮转完立刻又触顶"的抖动）。
#  这是滞回（hysteresis）：压到 80% 才停，下次触顶间隔更长。
DEFAULT_TARGET_RATIO = 0.80
#: 归档目录名（相对 logs 根）。永不参与再次轮转。
ARCHIVE_DIRNAME = 'archive'

#: ★★ WP7（标准试验台 对齐）：Disk Min 保护 —— 记录盘**剩余**空间低于该阈值时报警。
#   默认值 20 GB 照 标准试验台 出厂默认（`[DataLogging]` Disk Min(GB)=20）。
#   ★ 默认行为是 **warn-only**：达到阈值只写告警日志 + 置状态位（`disk_alert`），
#     **不删任何文件** —— 证据纪律（本模块头注释第 1 条）不因盘满而自动让步。
#   确需自动腾盘的设备，在 profile 的 `retention` 段显式加 `"delete_oldest": true`
#   才开"删最旧"（且 reports/、audit/、archive/ 与正在写的文件永不被删，见下）。
DEFAULT_DISK_MIN_GB = 20.0
#: 删最旧时的**保护区**（相对 logs 根的顶层子目录名）：报告与审计是证据本体，
#  连同已归档的 archive/ 一起，任何删除路径都不得进入。
PROTECTED_DELETE_SUBDIRS = ('reports', 'audit')


def _disk_free_bytes(path: str) -> int:
    """记录盘剩余空间（字节）。量不到（OSError）时返回 -1（未知 ≠ 告警，也不假装没事）。

    ★ 单独包一层函数：演练/测试里把配额和磁盘余量一起"参数化调小"时，
      只需替换这一个入口（见 tests/test_align_data.py 的参数化演练）。
    """
    return int(shutil.disk_usage(os.path.abspath(path)).free)


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _list_candidates(archive_root: str):
    """列出可轮转的文件：(mtime, size, path)，**从旧到新**。

    ★ 排除项（每一项都有理由，不是随手加的）：
      - `archive/`：已归档的，不重复处理。
      - 正在被写的文件：靠 mtime 太近判断不可靠，改用**调用方传入的
        active_paths** 显式排除（见 scan()）—— 即"当前会话正在写的记录文件"。
    """
    out = []
    if not os.path.isdir(archive_root):
        return out
    for root, dirs, files in os.walk(archive_root):
        dirs[:] = [d for d in dirs if d != ARCHIVE_DIRNAME]
        for f in files:
            p = os.path.join(root, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((st.st_mtime, st.st_size, p))
    out.sort(key=lambda t: t[0])          # 最旧的排前面 ⇒ 先归档最旧的
    return out


def scan(logs_root: str, active_paths=(), config: dict | None = None) -> dict:
    """只读扫描：返回当前占用与"是否需要轮转"的判断。**不修改任何文件。**

    ★★ 口径（这里踩过一次坑，写清楚）★
      `active_paths` 只影响**"哪些文件可以被轮转"**，**绝不影响"占了多少盘"**。
      一开始我把活跃文件从 `total` 里剔除了 —— 那是错的：盘是真的被占着，
      剔掉之后 scan 会报"没超限"，而实际盘还在涨。结果是**配额看着合规、
      盘照样写满**，比不检查更糟（因为它把问题藏起来了）。
      ⇒ 占用**如实计**；活跃文件只在"选择归档对象"时被跳过，
        并在 `report.active_bytes` 里单独标出来，让人看见"有一部分压不动"。
    """
    cfg = config or {}
    max_total = int(cfg.get('max_total_bytes', DEFAULT_MAX_TOTAL_BYTES))
    max_file = int(cfg.get('max_file_bytes', DEFAULT_MAX_FILE_BYTES))
    # ★★ WP7：Disk Min 磁盘余量检查（与"总量/单文件配额"相互独立 ——
    #   配额管 logs 目录自身，Disk Min 管**整块记录盘**：logs 可能只占盘的
    #   一小部分，而盘上还有别的写入者；标准试验台 的 Disk Min 正是这个维度）。
    #   ★ 状态位 `disk_alert` **不并入 `need`**：need 只表示"配额超限、该归档"，
    #     磁盘告警是独立的安全信号（默认 warn-only，见 rotate 的③步）——
    #     混在一起会让"配额没超但盘快满了"的情形被 `need=False` 掩盖。
    disk_min_gb = float(cfg.get('disk_min_gb', DEFAULT_DISK_MIN_GB))
    delete_oldest = bool(cfg.get('delete_oldest', False))
    disk_min = int(disk_min_gb * 1024 * 1024 * 1024)
    try:
        disk_free = _disk_free_bytes(logs_root)
    except OSError:
        disk_free = -1
    disk_alert = disk_free >= 0 and disk_min > 0 and disk_free < disk_min
    if disk_alert:
        # ★ 默认 warn-only：告警日志 + 状态位，**不删任何文件**。
        #   删除是 opt-in（delete_oldest=true），且受 _disk_min_delete 的保护区约束。
        logging.getLogger('ats922.retention').warning(
            '磁盘余量 %.1f GB 低于 Disk Min %.1f GB（%s）——默认只告警不删除；'
            '确需自动删最旧，请在 profile 的 retention 段设 delete_oldest=true',
            disk_free / 1048576 / 1024, disk_min_gb, logs_root)
    if max_total <= 0:                     # 显式关闭（配额轮转；Disk Min 检查仍生效）
        return {'total_bytes': 0, 'file_count': 0, 'max_file_bytes': 0,
                'max_file_path': '', 'need': False, 'reason': '已关闭（max_total_bytes<=0）',
                'max_total_bytes': max_total, 'max_file_bytes_limit': max_file,
                'active_bytes': 0, 'oversize': [],
                'disk_free_bytes': disk_free, 'disk_min_bytes': disk_min,
                'disk_alert': disk_alert, 'delete_oldest': delete_oldest}

    active = {os.path.abspath(p) for p in (active_paths or ())}
    total, count, biggest, big_path = 0, 0, 0, ''
    active_bytes = 0
    oversize = []
    for _mt, sz, p in _list_candidates(logs_root):
        total += sz                      # ★ 如实计：占用与"能不能动"是两件事
        count += 1
        if os.path.abspath(p) in active:
            active_bytes += sz
            continue                     # 活跃文件不参与"超限待处理"清单
        if sz > biggest:
            biggest, big_path = sz, p
        if max_file > 0 and sz > max_file:
            oversize.append(p)

    # ★ "可归档余量"才是判断依据：若活跃文件本身就占满了配额，
    #   轮转**做不了任何事**，此时必须说"压不动"，而不是空转一遍假装成功。
    rotatable = total - active_bytes
    reason = ''
    if total > max_total:
        reason = (f'总量 {total / 1048576:.1f} MB 超过上限 '
                  f'{max_total / 1048576:.0f} MB')
        if rotatable <= int(max_total * 0.2):
            reason += '（其中大部分是正在写的文件，本轮可归档的很少）'
    elif oversize:
        reason = (f'{len(oversize)} 个单文件超过 {max_file / 1048576:.0f} MB '
                  f'（最大 {biggest / 1048576:.1f} MB）')
    return {'total_bytes': total, 'file_count': count,
            'max_file_bytes': biggest, 'max_file_path': big_path,
            'need': bool(reason), 'reason': reason,
            'active_bytes': active_bytes, 'rotatable_bytes': rotatable,
            'max_total_bytes': max_total, 'max_file_bytes_limit': max_file,
            'oversize': oversize,
            'disk_free_bytes': disk_free, 'disk_min_bytes': disk_min,
            'disk_alert': disk_alert, 'delete_oldest': delete_oldest}


def _plan_one(path: str, logs_root: str) -> dict:
    """dry_run 的**纯计算**分支：只算出"会归档到哪、能省多少"，不碰磁盘。

    ★ 为什么必须与 `_archive_one` 分开：dry_run 若走 `_archive_one` 会真的写出
      一个 `.gz`（哪怕不删原件）—— 那是**修改了现场**，"只看看"变成"已经动了"。
      而且写出的 `.gz` 会被下一次 scan 计入占用，导致"预览"和"实做"看到不同的
      数字（本次就是被这条绊倒的：`.gz` 一写，总量不再超限，第二轮循环直接空转）。
    """
    rel = os.path.relpath(path, logs_root)
    try:
        before = os.path.getsize(path)
    except OSError:
        before = 0
    # CSV/文本的 gzip 实测压缩比约 8–12 倍；这里取保守的 6 倍估算，
    # 宁可**低估**节省量（预告"省得比实际少"是安全的，反过来会让操作员误判）。
    est = int(before / 6)
    return {'src': path, 'dst': os.path.join(logs_root, ARCHIVE_DIRNAME, rel + '.gz'),
            'before': before, 'after': est, 'removed': False,
            'planned': True, 'freed': before}


def _archive_one(path: str, logs_root: str, active: set, keep_original=False) -> dict:
    """把一个文件压缩进 `archive/`，保持相对目录结构。

    ★ `keep_original=False` 时压缩成功后**才**删除原件（先写后删，
      任何一步失败都保留原件）。这不是"清理"，是把同样的字节换个更省地方的
      存放形式 —— 证据内容零丢失（gzip 无损）。
    """
    rel = os.path.relpath(path, logs_root)
    dst = os.path.join(logs_root, ARCHIVE_DIRNAME, rel + '.gz')
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        before = os.path.getsize(path)
        with io.open(path, 'rb') as fi, gzip.open(dst, 'wb', compresslevel=6) as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
        after = os.path.getsize(dst)
        if keep_original:
            return {'src': path, 'dst': dst, 'before': before, 'after': after,
                    'removed': False, 'freed': before}
        # ★ 压缩后自检：解压字节数必须与原文件一致，否则不删原件。
        with gzip.open(dst, 'rb') as f:
            n = 0
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                n += len(chunk)
        if n != before:
            os.remove(dst)
            return {'src': path, 'dst': dst, 'before': before, 'after': 0,
                    'removed': False, 'freed': 0,
                    'error': f'校验失败 {n} != {before}'}
        os.remove(path)
        return {'src': path, 'dst': dst, 'before': before, 'after': after,
                'removed': True, 'freed': before}
    except (OSError, EOFError) as exc:
        return {'src': path, 'dst': dst, 'before': 0, 'after': 0,
                'removed': False, 'freed': 0, 'error': str(exc)}


def _is_delete_protected(p: str, logs_root: str) -> bool:
    """删最旧的保护区判定：`archive/`、`reports/`、`audit/` 子树下的一切都不删。

    ★ 报告（reports/）与审计流水（audit/）是证据本体，磁盘再满也不能由
      本模块自动删 —— 要腾这部分空间是**人**的决策（对应 标准试验台 里
      Disk Min 只作用于日志文件，报表/审计走独立存储）。
    """
    try:
        rel = os.path.relpath(os.path.abspath(p), os.path.abspath(logs_root))
    except ValueError:                     # 不同盘符等 ⇒ 保守按"受保护"处理
        return True
    if rel.startswith('..'):
        return True                        # 在 logs 根之外 ⇒ 本就不该出现在候选里
    return any(part in (ARCHIVE_DIRNAME, *PROTECTED_DELETE_SUBDIRS)
               for part in rel.split(os.sep)[:-1])


def _disk_min_delete(logs_root: str, active: set, min_bytes: int,
                     free_bytes: int, actions: list, dry_run: bool) -> int:
    """（opt-in）删**最旧**的可删文件，直到磁盘余量回到 Disk Min 线上。

    返回实际删除（dry_run 下为计划删除）的字节数。
    ★ 顺序与保护：
      - 候选按 mtime **从旧到新**（复用 `_list_candidates`，archive/ 已排除）；
      - 跳过 active_paths（正在写的文件）、reports/、audit/、以及本轮已归档
        （.gz 落点已记在 actions 里）的同一原件；
      - 每删一个就**重测**一次磁盘余量；重测失败时按"已删字节"估算，
        够了就停（宁可少删，不可删过头）。
    """
    deleted = 0
    cur_free = free_bytes
    for _mt, sz, p in _list_candidates(logs_root):
        if cur_free >= min_bytes:
            break
        if os.path.abspath(p) in active:
            continue
        if _is_delete_protected(p, logs_root):
            continue
        if p.endswith('.gz'):
            continue                       # 压缩件是归档产物，不是待删日志
        if any(a.get('src') == p for a in actions):
            continue                       # 本轮已计划的（归档）不再重复
        if dry_run:
            actions.append({'src': p, 'dst': '', 'before': sz, 'after': 0,
                            'removed': False, 'freed': sz, 'planned': True,
                            'kind': 'disk_min_delete'})
            deleted += sz
            # ★ dry_run 也按"删一个余量涨回来"推进（预测与真删同一停止线）
            cur_free = min_bytes if free_bytes < 0 else free_bytes + deleted
            continue
        try:
            os.remove(p)
        except OSError as exc:
            actions.append({'src': p, 'dst': '', 'before': 0, 'after': 0,
                            'removed': False, 'freed': 0, 'error': str(exc),
                            'kind': 'disk_min_delete'})
            continue
        actions.append({'src': p, 'dst': '', 'before': sz, 'after': 0,
                        'removed': True, 'freed': sz, 'kind': 'disk_min_delete'})
        deleted += sz
        try:
            cur_free = _disk_free_bytes(logs_root)
        except OSError:
            cur_free = min_bytes if free_bytes < 0 else free_bytes + deleted
    return deleted


def rotate(logs_root: str, active_paths=(), config: dict | None = None,
           dry_run: bool = False) -> dict:
    """按配额轮转：**最旧的先归档**，直到降到目标线以下。

    :param dry_run: True ⇒ **完全不碰磁盘**，只返回"会动哪些文件、能省多少"。
    :returns: dict(actions=[...], freed_bytes, scanned=scan 结果, dry_run)
    """
    cfg = config or {}
    target_ratio = float(cfg.get('target_ratio', DEFAULT_TARGET_RATIO))
    st = scan(logs_root, active_paths, cfg)
    # ★ Disk Min 摘要在**任何**返回路径都要在（含"配额没超"的早退路径）：
    #   磁盘告警独立于配额，配额没超不代表盘不紧。
    disk = {'free_bytes': st.get('disk_free_bytes', -1),
            'min_bytes': st.get('disk_min_bytes', 0),
            'alert': bool(st.get('disk_alert')),
            'delete_oldest': bool(st.get('delete_oldest')),
            'deleted_bytes': 0,
            'deleted': []}
    # ★ 不再有"配额没超就早退"的返回路径：Disk Min 保护（下面第③步）独立于
    #   配额 —— logs 目录没超限、但整块记录盘快满时同样要能告警/删最旧。
    active = {os.path.abspath(p) for p in (active_paths or ())}
    actions, freed = [], 0

    # ①② 配额轮转（原有行为，一字未动）——只在 `need` 时发生
    if st['need']:
        target = int(st['max_total_bytes'] * target_ratio)
        # ★ 计划态与实做态走**不同**函数：dry_run 一律只算不写（见 _plan_one 注释）。
        plan = _plan_one if dry_run else (
            lambda p, root: _archive_one(p, root, active, keep_original=False))

        # ① 先处理超限的单个大文件（不管总量，它们本身就是问题）
        for p in st.get('oversize', []):
            if os.path.abspath(p) in active:
                continue
            r = plan(p, logs_root)
            actions.append(r)
            freed += r.get('freed', 0)

        # ② 若**可归档部分**仍超目标线，继续从最旧的开始归档（滞回到 target_ratio）
        #    ★ 用 rotatable 而不是 total：活跃文件压不动，拿它当分母会让循环永远
        #      判断"还没压够"而空转（或者更糟：为了够到目标去归档不该动的文件）。
        cur = st.get('rotatable_bytes', st['total_bytes']) - freed
        if cur > target:
            for _mt, sz, p in _list_candidates(logs_root):
                if cur <= target:
                    break
                if os.path.abspath(p) in active or p.endswith('.gz'):
                    continue
                if any(a['src'] == p for a in actions):
                    continue
                r = plan(p, logs_root)
                actions.append(r)
                freed += r.get('freed', 0)
                cur -= r.get('freed', 0)

    # ③ ★★ WP7：Disk Min 保护（照 标准试验台 的 Disk Min(GB)，默认 20）。
    #    ★ 独立于配额（①②）之外：logs 目录可能只占记录盘的一小部分，
    #      盘满多半是别的写入者造成的 —— 配额没超也要看磁盘余量。
    #    默认（delete_oldest=false，**默认值**）：只告警不删 —— 告警日志与状态位
    #    在 scan() 里已产生（disk_alert=True），本步不产生任何动作。
    #    opt-in（delete_oldest=true）：从最旧的可删文件开始删，直到余量回到线上。
    #    保护区（reports/、audit/、archive/、正在写的文件）见 _disk_min_delete。
    if disk['alert'] and disk['delete_oldest']:
        disk['deleted_bytes'] = _disk_min_delete(
            logs_root, active, disk['min_bytes'], disk['free_bytes'],
            actions, dry_run)
        disk['deleted'] = [os.path.basename(a['src']) for a in actions
                           if a.get('kind') == 'disk_min_delete']

    return {'actions': actions, 'freed_bytes': freed, 'scanned': st,
            'dry_run': dry_run, 'disk': disk}


def load_config(profile: dict | None) -> dict:
    """从 profile 取 `retention` 段；缺段返回 `{}`（⇒ scan 用默认值）。"""
    if not isinstance(profile, dict):
        return {}
    cfg = profile.get('retention')
    return cfg if isinstance(cfg, dict) else {}
