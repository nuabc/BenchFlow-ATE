# -*- coding: utf-8 -*-
"""配置快照与恢复 —— 每次写入前留一份可回溯的副本。

★★ 为什么必须有这个模块（2026-10-11，第 28 轮完整审查的产出）：
  ★ **这个后果已经真实发生过一次**：`docs/04` 第十三轮 #26 记录 ——
    `profiles/demo-dc-bench/thresholds.json` **被一次错误响应覆盖**，
    而项目内**没有备份** ⇒ 最后只能从**只读参照档案**恢复，
    恢复出来的限值到底对不对**至今只是候选值**（要现场复核）。
    ★ 换句话说：**判定依据**（限值）曾经丢过一次，而我们**没有能力证明复原的是原值**。
  ★ 处置：在**写入之前**先留一份带时间戳的副本（`logs/backups/`），
    并且**保留最近 N 份**（不是只留一份 —— 连改两次就查不到中间态了）。
  ★ 为什么放 `logs/backups/` 而不是各目录下的 `.bak`：
    · 一处集中，接手人**一眼能看到"这东西有备份"**；
    · `logs/` 已是运行产物目录，不会被误当成"配置真源"；
    · 各目录下的散落 `.bak` 实测已经出现 3 个（`web/index.html.bak-p2align` 等），
      没人知道哪个是活的。
  ★ **不自动覆盖回去**：恢复必须**显式**调用（`restore()`），而且恢复动作本身
    也会**先给当前状态留一份快照** ⇒ 恢复也能撤销。

用法（代码里）：
    from framework.backup import snapshot, list_backups, restore
    snapshot('/path/to/thresholds.json', reason='save')       # 写之前
    list_backups('/path/to/thresholds.json')                  # 看有哪些
    restore(backup_path, '/path/to/thresholds.json')           # 显式恢复

用法（命令行）：见 `tools/restore_backup.py`。
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import time

#: 快照根目录（相对仓库根）：`logs/backups/`
BACKUP_DIRNAME = os.path.join('logs', 'backups')

#: 每个文件保留最近多少份快照。
#  ★ 20 是"够用且不涨爆"的折中：配置改动不频繁，而 20 份足以覆盖"改了几轮发现不对"。
KEEP_DEFAULT = 20

_SANITIZE = re.compile(r'[^A-Za-z0-9_.-]+')


def _repo_root() -> str:
    """仓库根（本文件在 framework/ 下 ⇒ 上一层）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def backup_dir(root: str = None) -> str:
    return os.path.join(root or _repo_root(), BACKUP_DIRNAME)


def _stamp() -> str:
    return time.strftime('%Y%m%d_%H%M%S')


def snapshot(path: str, reason: str = '', keep: int = KEEP_DEFAULT,
             root: str = None) -> str:
    """给 `path` 留一份快照，返回快照路径（源不存在则返回 ''）。

    ★ 三类边界，都是**不让备份把正事搞坏**：
      ① 源文件不存在 ⇒ 直接返回 ''（**不报错**：新建文件的路径上没有"旧版本"可备）；
      ② 任何异常 ⇒ 返回 ''（**备份失败不该拦住写入** —— 但会记一行到 stderr，
         因为"备份静默失效"和"没有备份"是同一种危险）；
      ③ 只备**普通文件**，不跟符号链接（防止备份到别处去）。
    """
    try:
        p = os.path.abspath(path)
        if not os.path.isfile(p) or os.path.islink(p):
            return ''
        d = backup_dir(root)
        os.makedirs(d, exist_ok=True)
        base = os.path.basename(p)
        tag = _SANITIZE.sub('-', str(reason or '').strip())[:24]
        name = '%s.%s%s.bak' % (base, _stamp(), ('.' + tag) if tag else '')
        dst = os.path.join(d, name)
        shutil.copy2(p, dst)                 # copy2 保留修改时间（判断"哪份更新"要看它）
        _prune(base, keep, root)
        return dst
    except Exception as e:                                     # noqa: BLE001
        import sys
        print(f'[警告] 配置快照失败（写入继续）：{path} -> {e}', file=sys.stderr)
        return ''


def _prune(base: str, keep: int, root: str = None):
    """只保留该文件最近的 `keep` 份快照。★ 按**修改时间**排，不按文件名（名字里有秒级戳，
    但同一秒内多次写入时顺序要靠 mtime 才可靠）。"""
    if keep is None or keep <= 0:
        return
    d = backup_dir(root)
    try:
        items = [os.path.join(d, f) for f in os.listdir(d)
                 if f.startswith(base + '.') and f.endswith('.bak')]
    except OSError:
        return
    if len(items) <= keep:
        return
    items.sort(key=lambda x: os.path.getmtime(x), reverse=True)
    for old in items[keep:]:
        try:
            os.remove(old)
        except OSError:
            pass


def list_backups(path: str, root: str = None) -> list:
    """列出某文件的快照（新的在前）。每项 {file, path, size, mtime, mtime_str}。"""
    d = backup_dir(root)
    base = os.path.basename(os.path.abspath(path))
    out = []
    if not os.path.isdir(d):
        return out
    for f in os.listdir(d):
        if f.startswith(base + '.') and f.endswith('.bak'):
            fp = os.path.join(d, f)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            out.append({'file': f, 'path': fp, 'size': st.st_size,
                        'mtime': st.st_mtime,
                        'mtime_str': time.strftime('%Y-%m-%d %H:%M:%S',
                                                   time.localtime(st.st_mtime))})
    # ★ 2026-11-09（全量复跑抓到 flake）：同一 mtime tick 内连写两次时
    #   纯 mtime 排序退化成 listdir 任意序 ⇒「新的在前」不成立。
    #   加文件名做次级键 ⇒ 同 tick 时按名字稳定排序（`%s.%s.%.t%.bak`
    #   秒级戳同值时 reason 序号仍单调），列表永远确定。
    out.sort(key=lambda x: (x['mtime'], x['file']), reverse=True)
    return out


def restore(backup_path: str, target_path: str, root: str = None) -> dict:
    """把快照恢复到目标路径。★ **恢复前先给当前状态留一份快照** ⇒ 恢复本身也可撤销。

    返回 {'ok', 'restored', 'undo_snapshot', 'error'}。
    """
    try:
        b = os.path.abspath(backup_path)
        t = os.path.abspath(target_path)
        if not os.path.isfile(b):
            return {'ok': False, 'error': f'快照不存在：{b}'}
        # ★ 只允许从**快照目录**里恢复 —— 否则这个函数就成了"用任意文件覆盖配置"的入口
        d = os.path.realpath(backup_dir(root))
        if os.path.dirname(os.path.realpath(b)) != d:
            return {'ok': False, 'error': f'只允许从 {d} 里恢复（拒绝任意路径覆盖）'}
        if not os.path.basename(b).startswith(os.path.basename(t) + '.'):
            return {'ok': False, 'error': '快照文件名与目标不符（拒绝张冠李戴）'}
        undo = snapshot(t, reason='before-restore', root=root)   # 先保当前态
        os.makedirs(os.path.dirname(t), exist_ok=True)
        shutil.copy2(b, t)
        return {'ok': True, 'restored': t, 'undo_snapshot': undo, 'from': b}
    except Exception as e:                                     # noqa: BLE001
        return {'ok': False, 'error': str(e)}