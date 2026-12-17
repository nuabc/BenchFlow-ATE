# -*- coding: utf-8 -*-
"""ATS922 分发包完整性守卫（docs/14 · A 档）

**只读工具模块**：manifest 生成/校验 + 分发模式探测。不含任何服务端逻辑；
接线点在 `src/main.py`（启动门）与 `framework/ui_server.py`（拒 seed），合计 2 处。

设计要点（与 docs/14 §3-A 对应）：
- 保护对象 = `profiles/**` 全部文件 + `config/users.json`。
- profiles/** 用**严格 SHA256**（分发版运行期不写档案目录，字节级即可）。
- users.json **保持可写**（登录每次要更新 last_login_at/fail_count —— 实测
  os.replace 覆盖只读目标在 Windows 直接 PermissionError，只读属性会**打死登录**）；
  保护改用**用户身份指纹**：全部用户的 (username, role, enabled) 集合精确匹配。
  ⇒ 挡：删库（R1）、伪造/新增用户、提权 user→admin、禁用用户（R3）；
     不触发：正常登录态更新、用户自己改口令（口令散列不进指纹 —— 见 docs/14 诚实基线）。
- 任何一条不符 ⇒ 拒绝启动（fail-closed，不回退）。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import time

DIST_MARKER = 'dist.json'
MANIFEST_NAME = '.manifest.json'
USERS_REL = 'config/users.json'
MANIFEST_VERSION = 1

__all__ = ['DIST_MARKER', 'MANIFEST_NAME', 'USERS_REL',
           'is_distribution', 'protected_files', 'make_manifest',
           'verify_manifest', 'users_present', 'user_identity_fingerprint']


# ---------------- 探测 ----------------

def is_distribution(root: str) -> bool:
    """包根存在 dist.json ⇒ 分发模式。开发环境无此文件 ⇒ 一切行为零变化。"""
    return os.path.isfile(os.path.join(root, DIST_MARKER))


def _rel(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, '/')


def protected_files(root: str) -> list[str]:
    """受保护文件全集（相对包根，排序稳定）：profiles/** + config/users.json。

    ★ 不含运行时写区（logs/、config/battery_sessions.json、config 里除 users.json 外的文件）
    —— 那些是设备自己的运行数据，本就该可写。
    """
    out = []
    pdir = os.path.join(root, 'profiles')
    if os.path.isdir(pdir):
        for dp, dns, fns in os.walk(pdir):
            dns.sort()
            for fn in sorted(fns):
                if fn == '__pycache__' or fn.endswith('.pyc'):
                    continue
                out.append(_rel(root, os.path.join(dp, fn)))
    u = os.path.join(root, 'config', 'users.json')
    if os.path.isfile(u):
        out.append(USERS_REL)
    return sorted(out)


# ---------------- 指纹 ----------------

def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with io.open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 16), b''):
            h.update(chunk)
    return h.hexdigest()


def user_identity_fingerprint(users_path: str) -> str:
    """用户身份指纹：全部用户 (username, role, enabled) 的**精确集合**。

    口令散列/登录态字段**故意不进指纹**：
    - 每次登录都写 last_login_at/fail_count（auth._save）—— 进了指纹，正常用一次就"篡改"；
    - 首登强制改密/用户自改口令改 pwd_hash —— 那是该用户的合法操作，不该拒启。
    身份集合精确匹配 ⇒ 增用户/删用户/改角色/改禁用状态 一律被拒。
    """
    with io.open(users_path, encoding='utf-8') as f:
        d = json.load(f)
    users = d.get('users', []) or []
    ids = sorted((str(u.get('username', '')), str(u.get('role') or ''),
                  bool(u.get('enabled', True))) for u in users)
    canon = json.dumps(ids, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canon.encode('utf-8')).hexdigest()


# ---------------- manifest 生成 / 校验 ----------------

def make_manifest(root: str, out_path: str = None) -> dict:
    """生成 manifest（profiles/** 严格 SHA256 + users.json 身份指纹）。

    写盘前先**全量算完**再落盘 —— 算到一半崩了不会留下半份 manifest。
    """
    root = os.path.abspath(root)
    files = {}
    for rel in protected_files(root):
        full = os.path.join(root, rel)
        if rel == USERS_REL:
            files[rel] = {'kind': 'user-identity',
                          'fingerprint': user_identity_fingerprint(full)}
        else:
            files[rel] = {'kind': 'sha256', 'sha256': file_sha256(full)}
    manifest = {'version': MANIFEST_VERSION,
                'created': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'note': 'ATS922 分发包完整性基线（docs/14）。'
                        'users.json 仅核身份指纹（口令/登录态字段除外），其余为严格 SHA256。',
                'files': files}
    if out_path:
        with io.open(out_path, 'w', encoding='utf-8') as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


def verify_manifest(root: str, manifest_path: str = None):
    """校验。返回 (ok, errors)。任何一条不符 ⇒ ok=False（fail-closed）。"""
    root = os.path.abspath(root)
    mp = manifest_path or os.path.join(root, MANIFEST_NAME)
    if not os.path.isfile(mp):
        return False, [f'{MANIFEST_NAME} 缺失（分发版完整性基线丢失，请联系厂商）']
    try:
        with io.open(mp, encoding='utf-8') as f:
            m = json.load(f)
        declared = m.get('files') or {}
    except Exception as e:                                     # noqa: BLE001
        return False, [f'{MANIFEST_NAME} 解析失败：{e}']

    errors = []
    for rel, spec in sorted(declared.items()):
        full = os.path.join(root, rel)
        if not os.path.isfile(full):
            errors.append(f'{rel}: 文件缺失')
            continue
        if rel == USERS_REL:
            try:
                fp = user_identity_fingerprint(full)
            except Exception as e:                             # noqa: BLE001
                errors.append(f'{rel}: 解析失败（用户库损坏？）：{e}')
                continue
            if fp != spec.get('fingerprint'):
                errors.append(f'{rel}: 用户身份指纹不符'
                              f'（用户被增删/改角色/改禁用状态？）')
        else:
            if file_sha256(full) != spec.get('sha256'):
                errors.append(f'{rel}: 内容不符（SHA256 校验失败，文件可能已被修改）')
    # 多出未登记文件（profiles/** 或 users.json 新增文件 = 篡改信号）
    for rel in protected_files(root):
        if rel not in declared:
            errors.append(f'{rel}: 新增未登记文件')
    return (not errors), errors


def users_present(users_path: str) -> bool:
    """用户库可用 = 文件存在 + 可解析 + 至少一个用户。（坏文件按不可用 ⇒ 分发版拒启）"""
    try:
        with io.open(users_path, encoding='utf-8') as f:
            d = json.load(f)
        return len(d.get('users') or []) >= 1
    except Exception:                                          # noqa: BLE001
        return False


# ---------------- CLI ----------------

def _main(argv):
    if len(argv) < 2:
        print('用法：python -X utf8 -m framework.pkg_guard <包根> --make | --check')
        return 2
    root, mode = os.path.abspath(argv[1]), argv[2]
    if mode == '--make':
        m = make_manifest(root, os.path.join(root, MANIFEST_NAME))
        n = len(m['files'])
        print(f'OK  manifest 已生成：{n} 个受保护文件 → {MANIFEST_NAME}')
        return 0
    if mode == '--check':
        ok, errs = verify_manifest(root)
        if ok:
            print(f'OK  完整性校验通过（{MANIFEST_NAME}）')
            return 0
        print(f'[拒绝] 档案完整性校验失败：{len(errs)} 处不符')
        for e in errs:
            print(f'  - {e}')
        return 2
    print(f'未知模式：{mode}（--make | --check）')
    return 2


if __name__ == '__main__':
    sys.exit(_main(sys.argv))
