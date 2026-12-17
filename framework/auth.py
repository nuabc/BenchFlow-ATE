# -*- coding: utf-8 -*-
"""ATS922 用户、角色与权限 —— 登录 + 用户管理 + 改动留痕

照 通用台架 `src/core/auth.py` 移植（那套是 J 在本项目里已经定过的口径）。
**安全与可追溯优先**，因为这是工业设备上位机：

| 主题 | 决定 | 为什么 |
|---|---|---|
| 口令存储 | `pbkdf2_hmac('sha256', pwd, salt, 200000)` + 每用户独立随机 salt | 绝不存明文/可逆密文 |
| 比较 | `hmac.compare_digest` | 防时序侧信道 |
| 初始口令 | **随机生成**并打印到启动控制台，`must_change_pwd=1` | 绝不内置硬编码默认口令 —— 现场"admin/123456"是重大风险 |
| 登录限速 | 连续失败 5 次 ⇒ 锁定 5 分钟 | 防在线爆破 |
| 会话 | 内存令牌 + TTL（默认 8 h），**重启即失效** | 现场单机；不落盘可避免令牌被拷走 |
| 用户不存在 vs 口令错 | **返回同一个错误码** | 不泄露"哪些用户名存在" |
| 角色 | `admin` 管理员 / `metrologist` 计量人员 / `user` 用户 | 照 通用台架 |
| ★★ 安全例外 | **停机类动作（stop / abort / void）不设角色门槛；未登录也放行** | **绝不能因为"要登录"把停机挡在门外**。与 标准试验台「急停在任何降级级都可用」是同一条红线 |
| 改动留痕 | 每个改变系统状态的动作都写审计（含 actor=用户名 + actor_role） | 回答"谁在什么时候把什么改成了什么" |

★ 与 通用台架 的差异：那套落 SQLite，本框架**不引 SQL 依赖**，用户存 `config/users.json`、
审计存 `logs/audit/audit.jsonl`（见 `framework/audit.py`）。表结构/列名保持同源，便于对账。
★ 本模块**只做认证与授权**，不碰采集，不碰判定。
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import secrets
import threading
import time

__all__ = ['ROLES', 'ROLE_LABELS', 'PERMISSIONS', 'SAFE_ACTIONS', 'PUBLIC_USER_COLS',
           'Auth', 'AuthError', 'hash_password', 'verify_password', 'role_label']

#: 三个角色（照 通用台架：用户 / 管理员 / 计量人员）
ROLES = ('admin', 'metrologist', 'user')
ROLE_LABELS = {'admin': '管理员', 'metrologist': '计量人员', 'user': '用户'}

#: ★ 权限矩阵：动作 → 允许的角色（**最小权限**）
#:   命名沿用 通用台架 的 `<域>.<动作>`，便于两边对账。
PERMISSIONS = {
    # —— 用户与口令 ——
    'user.manage':     ('admin',),                    # 增删用户、改角色、重置口令
    'auth.pwd':        ('admin', 'metrologist', 'user'),   # 改**自己**的口令
    # —— 配置类（改的是"这台机器是什么/接在哪/"） ——
    'machine.cfg':     ('admin',),                    # 机型档案、串口参数
    'channel.cfg':     ('admin',),                    # 通道表增删改（硬件映射真源）
    # —— 计量类 ——
    'threshold.cfg':   ('admin', 'metrologist'),       # 门控/判定阈值
    'calib.cfg':       ('admin', 'metrologist'),       # 标定录入与接受
    'calib.view':      ('admin', 'metrologist', 'user'),
    # —— 测试定义（工序） ——
    'procedure.edit':  ('admin', 'metrologist'),
    'procedure.load':  ('admin', 'metrologist', 'user'),
    # —— 运行控制 ——
    'run.control':     ('admin', 'metrologist', 'user'),
    # —— 报告 ——
    'report.generate': ('admin', 'metrologist', 'user'),
    'report.delete':   ('admin', 'metrologist'),
    # —— 审计与诊断 ——
    'audit.view':      ('admin', 'metrologist', 'user'),
    'audit.export':    ('admin', 'metrologist'),
    'diag.view':       ('admin', 'metrologist', 'user'),
}

#: ★★ 停机类动作：**不设角色门槛，且未登录也放行**（见模块 docstring 的安全例外）。
#:   漏掉这一条，等于在真正的紧急情况下要求操作员先登录 —— 那是设计事故，不是安全。
SAFE_ACTIONS = ('stop', 'abort', 'void')

#: 连续失败多少次锁定、锁多久
MAX_FAILS = 5
LOCK_SECONDS = 300
#: 会话有效期（秒）
TOKEN_TTL_S = 8 * 3600
#: pbkdf2 迭代次数（工业现场老机器：20 万次约 100 ms，登录不频繁可接受）
PBKDF2_ROUNDS = 200000
#: 口令最小长度
MIN_PWD_LEN = 8

#: ★ 可外发的用户列白名单 —— **`pwd_salt` / `pwd_hash` 永不在此**。
#:   用户管理界面与 `/api/users` 只能用这份列名取数；任何"整个对象往外倒"都可能
#:   把口令散列发给浏览器。
PUBLIC_USER_COLS = ('username', 'display_name', 'role', 'role_label', 'enabled',
                    'must_change_pwd', 'created_at', 'created_by',
                    'updated_at', 'updated_by', 'last_login_at',
                    'fail_count', 'locked_until')


class AuthError(Exception):
    """认证/授权失败（附机器可读的 code，便于 UI 给准确提示）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def role_label(role: str) -> str:
    return ROLE_LABELS.get(role, role or '—')


def hash_password(pwd: str, salt_hex: str = None, rounds: int = PBKDF2_ROUNDS):
    """返回 `(salt_hex, hash_hex)`。`salt_hex=None` ⇒ 生成新 salt。"""
    if not isinstance(pwd, str) or not pwd:
        raise AuthError('BAD_PASSWORD', '口令不得为空')
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac('sha256', pwd.encode('utf-8'), salt, int(rounds))
    return salt.hex(), h.hex()


def verify_password(pwd: str, salt_hex: str, hash_hex: str, rounds: int = PBKDF2_ROUNDS) -> bool:
    """常量时间比较。任何异常/缺参 ⇒ False（**不抛**，避免把"格式坏"变成"能探到更多信息"）。"""
    try:
        if not pwd or not salt_hex or not hash_hex:
            return False
        _, h = hash_password(pwd, salt_hex, rounds)
        return hmac.compare_digest(h, hash_hex)
    except Exception:                                     # noqa: BLE001
        return False


def check_pwd_strength(pwd: str) -> list:
    """返回不符合项（空 = 通过）。规则保持简单可解释，别让现场猜。"""
    bad = []
    if not isinstance(pwd, str) or len(pwd) < MIN_PWD_LEN:
        bad.append(f'长度至少 {MIN_PWD_LEN} 位')
    else:
        kinds = sum(bool(f(pwd)) for f in (
            lambda s: any(c.isdigit() for c in s),
            lambda s: any(c.isalpha() for c in s),
            lambda s: any(not c.isalnum() for c in s)))
        if kinds < 2:
            bad.append('需含数字/字母/符号中的至少两类')
    if isinstance(pwd, str) and pwd.lower() in ('12345678', 'password', 'admin123',
                                                '11111111', 'admin', '123456'):
        bad.append('过于常见的口令')
    return bad


class Auth(object):
    """登录会话 + 用户管理 + 权限判定。线程安全（内部一把 RLock）。"""

    def __init__(self, users_path: str, audit=None, token_ttl_s: float = TOKEN_TTL_S,
                 permissions: dict = None, roles: tuple = None):
        self.path = users_path
        self.audit = audit                                   # framework.audit.AuditLog 或 None
        self.ttl = float(token_ttl_s)
        self.roles = tuple(roles or ROLES)
        #: 允许 profile 覆盖动作→角色矩阵（换站点换组织，不改 framework）
        self.permissions = dict(permissions) if permissions else dict(PERMISSIONS)
        self._lock = threading.RLock()
        #: token -> {'username','role','issued_at','last_seen','must_change_pwd'}
        self._sessions: dict[str, dict] = {}
        self._users: list[dict] = []
        self._load()

    # ---------------- 落盘 ----------------
    def _load(self):
        if not os.path.isfile(self.path):
            self._users = []
            return
        try:
            with io.open(self.path, encoding='utf-8') as f:
                d = json.load(f)
            self._users = list(d.get('users', []))
        except Exception:                                    # noqa: BLE001
            # 用户文件坏了**绝不能静默变空**（那会变成"谁都能进"或"谁都进不去"）
            raise AuthError('USERS_FILE_BROKEN',
                            f'用户文件解析失败：{self.path}（请从备份恢复）')

    def _save(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = self.path + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'users': self._users}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def _change(self, actor, action, target, detail=None, result='OK', reason=''):
        if self.audit:
            try:
                self.audit.append(actor=actor, actor_role=self._role_of(actor),
                                  action=action, target=target, result=result,
                                  reason=reason, detail=detail)
            except Exception:                                # noqa: BLE001
                pass                                         # 审计失败不得让业务动作失败

    # ---------------- 初始化 ----------------
    def ensure_seed(self, password: str = None):
        """一个用户都没有 ⇒ 建一个 `admin`，**随机口令**返回给调用方打印。

        ★ 绝不内置默认口令；★ 必须首登改密（`must_change_pwd=1`）。
        `password`：装机人/自动化验证可指定初始口令（**仅当用户库为空时生效**，
        且同样强制首登改密）——日常运行不要传。
        """
        with self._lock:
            if self._users:
                return None
            pwd = password or secrets.token_urlsafe(9)       # 12 位左右，肉眼可抄
            salt, h = hash_password(pwd)
            now = time.time()
            self._users.append({
                'username': 'admin', 'display_name': '管理员', 'role': 'admin',
                'pwd_salt': salt, 'pwd_hash': h, 'enabled': True,
                'must_change_pwd': 1, 'created_at': now, 'created_by': 'system',
                'updated_at': now, 'updated_by': 'system',
                'last_login_at': None, 'fail_count': 0, 'locked_until': None,
            })
            self._save()
        self._change('system', 'USER_CREATE', 'admin',
                     {'role': 'admin', 'seed': True, 'must_change_pwd': True})
        return pwd

    def bootstrap_info(self) -> dict:
        """首启/首登状态 + 角色/权限矩阵 —— **绝不含任何口令**，可安全下发给前端。

        为什么要单独一个方法：前端需要知道"初始口令还没改"，才能在登录页给出**可操作**的
        指引（否则现场只看到"登录失败"，不知道口令从哪来）。但口令本身不能进状态接口
        （会被截屏/日志带走）⇒ 这里只给"有没有这回事"。

        `permissions` 一并下发，是为了让**前端不自己维护一份角色矩阵** ——
        两处各写一份，改一处忘一处必然漂移。
        """
        with self._lock:
            users = list(self._users)
        return {
            'roles': list(self.roles),
            'role_labels': dict(ROLE_LABELS),
            'permissions': dict((k, list(v)) for k, v in self.permissions.items()),
            'safe_actions': list(SAFE_ACTIONS),
            'max_fails': MAX_FAILS,
            'lock_seconds': LOCK_SECONDS,
            'token_ttl_s': int(self.ttl),
            'user_count': len(users),
            'seed_pending': any(u.get('must_change_pwd') and not u.get('last_login_at')
                                for u in users),
            'must_change_any': any(u.get('must_change_pwd') for u in users),
        }

    # ---------------- 登录 / 会话 ----------------
    def login(self, username: str, pwd: str, ip: str = None) -> dict:
        u = self._user(username)
        if u is None:
            # ★ 用户不存在与口令错**返回同一个错误码**（不泄露"哪些用户名存在"）
            self._change(username or '?', 'LOGIN_FAIL', username,
                         {'ip': ip, 'why': 'no_such_user'}, result='FAIL')
            raise AuthError('BAD_CREDENTIALS', '用户名或口令不正确')
        if not u.get('enabled', True):
            self._change(username, 'LOGIN_FAIL', username,
                         {'ip': ip, 'why': 'disabled'}, result='FAIL')
            raise AuthError('DISABLED', '该用户已被禁用，请联系管理员')
        now = time.time()
        lu = u.get('locked_until')
        if lu and float(lu) > now:
            self._change(username, 'LOGIN_FAIL', username,
                         {'ip': ip, 'why': 'locked'}, result='FAIL')
            raise AuthError('LOCKED', '连续失败过多，已锁定 %d 秒' % int(float(lu) - now))
        if not verify_password(pwd, u.get('pwd_salt'), u.get('pwd_hash')):
            with self._lock:
                n = int(u.get('fail_count') or 0) + 1
                u['fail_count'] = n
                u['locked_until'] = (now + LOCK_SECONDS) if n >= MAX_FAILS else None
                self._save()
            self._change(username, 'LOGIN_FAIL', username,
                         {'ip': ip, 'fails': n, 'locked': bool(u['locked_until'])},
                         result='FAIL')
            raise AuthError('BAD_CREDENTIALS', '用户名或口令不正确')
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = {'username': u['username'], 'role': u['role'],
                                     'issued_at': now, 'last_seen': now,
                                     'must_change_pwd': int(u.get('must_change_pwd') or 0)}
            u['fail_count'] = 0
            u['locked_until'] = None
            u['last_login_at'] = now
            self._save()
        self._change(u['username'], 'LOGIN_OK', u['username'],
                     {'ip': ip, 'role': u['role']})
        return {'token': token, 'username': u['username'],
                'display_name': u.get('display_name') or u['username'],
                'role': u['role'], 'role_label': role_label(u['role']),
                'must_change_pwd': int(u.get('must_change_pwd') or 0),
                'permissions': sorted(k for k, v in self.permissions.items()
                                      if u['role'] in v)}

    def logout(self, token: str):
        with self._lock:
            s = self._sessions.pop(token, None)
        if s:
            self._change(s['username'], 'LOGOUT', s['username'])

    def who(self, token: str):
        """令牌 → 会话（含 TTL 滑动续期）。无效/过期 ⇒ None。"""
        if not token:
            return None
        now = time.time()
        with self._lock:
            s = self._sessions.get(token)
            if not s:
                return None
            if now - s['issued_at'] > self.ttl:
                self._sessions.pop(token, None)
                return None
            s['last_seen'] = now
            return dict(s)

    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    # ---------------- 授权 ----------------
    def can(self, role: str, perm: str) -> bool:
        if not perm:
            return True
        allowed = self.permissions.get(perm)
        if allowed is None:
            # 未登记的动作：**默认拒绝**（不是默认放行）。
            # 漏登记一个动作的后果是"这个动作谁都做不了"，看得见、好修；
            # 反过来（默认放行）的后果是"谁都能改"，看不见。
            return False
        return role in allowed

    def require(self, session, perm: str, action: str = ''):
        """无会话/权限不足 ⇒ 抛 AuthError。

        ★ SAFE_ACTIONS 在此**直接放行**（即使 session 为 None）——
          停机不能被登录挡住。
        """
        if action and action in SAFE_ACTIONS:
            return None
        if not session:
            raise AuthError('NO_SESSION', '未登录或会话已过期，请重新登录')
        if not self.can(session.get('role'), perm):
            raise AuthError('FORBIDDEN',
                            f'当前角色（{role_label(session.get("role"))}）无权执行该操作')
        return session

    # ---------------- 用户管理 ----------------
    def list_users(self) -> list:
        """**只出 PUBLIC_USER_COLS** —— 口令散列永不出库。"""
        with self._lock:
            rows = []
            for u in self._users:
                d = {k: u.get(k) for k in PUBLIC_USER_COLS if k != 'role_label'}
                d['role_label'] = role_label(u.get('role'))
                rows.append(d)
            return rows

    def create_user(self, actor: str, username: str, pwd: str, role: str,
                    display_name: str = None):
        username = (username or '').strip()
        if not username:
            raise AuthError('BAD_USERNAME', '用户名不得为空')
        if role not in self.roles:
            raise AuthError('BAD_ROLE', f'未知角色 {role}（可选：{list(self.roles)}）')
        bad = check_pwd_strength(pwd)
        if bad:
            raise AuthError('WEAK_PASSWORD', '口令不符合要求：' + '；'.join(bad))
        salt, h = hash_password(pwd)
        now = time.time()
        with self._lock:
            if any(u['username'] == username for u in self._users):
                raise AuthError('USER_EXISTS', f'用户 {username} 已存在')
            self._users.append({
                'username': username, 'display_name': display_name or username,
                'role': role, 'pwd_salt': salt, 'pwd_hash': h, 'enabled': True,
                'must_change_pwd': 1, 'created_at': now, 'created_by': actor,
                'updated_at': now, 'updated_by': actor,
                'last_login_at': None, 'fail_count': 0, 'locked_until': None,
            })
            self._save()
        self._change(actor, 'USER_CREATE', username,
                     {'role': role, 'display_name': display_name})
        return True

    def change_password(self, token: str, old_pwd: str, new_pwd: str):
        s = self.who(token)
        if not s:
            raise AuthError('NO_SESSION', '未登录或会话已过期')
        u = self._user(s['username'])
        if not u or not verify_password(old_pwd, u.get('pwd_salt'), u.get('pwd_hash')):
            raise AuthError('BAD_CREDENTIALS', '原口令不正确')
        bad = check_pwd_strength(new_pwd)
        if bad:
            raise AuthError('WEAK_PASSWORD', '新口令不符合要求：' + '；'.join(bad))
        if new_pwd == old_pwd:
            raise AuthError('SAME_PASSWORD', '新口令不得与原口令相同')
        self._set_pwd(u['username'], new_pwd, actor=u['username'], must_change=0)
        # 改密后让**其它**会话失效（口令泄露场景下这一条才是真正的止损）
        with self._lock:
            for t, ss in list(self._sessions.items()):
                if ss['username'] == u['username'] and t != token:
                    self._sessions.pop(t, None)
        self._change(u['username'], 'PASSWORD_CHANGE', u['username'])
        return True

    def reset_password(self, actor: str, username: str, new_pwd: str):
        u = self._user(username)
        if not u:
            raise AuthError('NO_USER', f'用户 {username} 不存在')
        bad = check_pwd_strength(new_pwd)
        if bad:
            raise AuthError('WEAK_PASSWORD', '口令不符合要求：' + '；'.join(bad))
        self._set_pwd(username, new_pwd, actor=actor, must_change=1)
        self._kill_sessions(username)
        self._change(actor, 'PASSWORD_RESET', username)
        return True

    def set_role(self, actor: str, username: str, role: str):
        u = self._user(username)
        if not u:
            raise AuthError('NO_USER', f'用户 {username} 不存在')
        if role not in self.roles:
            raise AuthError('BAD_ROLE', f'未知角色 {role}')
        # ★ 不能把最后一个管理员降级/禁用/删除 —— 否则系统再也没人能管
        if u['role'] == 'admin' and role != 'admin' and self._count_admins() <= 1:
            raise AuthError('LAST_ADMIN', '这是最后一个管理员，不能改角色')
        before = u['role']
        with self._lock:
            u['role'] = role
            u['updated_at'] = time.time()
            u['updated_by'] = actor
            self._save()
        self._change(actor, 'USER_ROLE', username, {'before': before, 'after': role})
        return True

    def set_enabled(self, actor: str, username: str, enabled: bool):
        u = self._user(username)
        if not u:
            raise AuthError('NO_USER', f'用户 {username} 不存在')
        if not enabled and u['role'] == 'admin' and self._count_admins() <= 1:
            raise AuthError('LAST_ADMIN', '这是最后一个管理员，不能禁用')
        before = bool(u.get('enabled', True))
        with self._lock:
            u['enabled'] = bool(enabled)
            u['updated_at'] = time.time()
            u['updated_by'] = actor
            self._save()
        if not enabled:
            self._kill_sessions(username)
        self._change(actor, 'USER_ENABLE', username,
                     {'before': before, 'after': bool(enabled)})
        return True

    def delete_user(self, actor: str, username: str):
        u = self._user(username)
        if not u:
            raise AuthError('NO_USER', f'用户 {username} 不存在')
        if u['role'] == 'admin' and self._count_admins() <= 1:
            raise AuthError('LAST_ADMIN', '这是最后一个管理员，不能删除')
        if username == actor:
            raise AuthError('SELF_DELETE', '不能删除当前登录的自己')
        with self._lock:
            self._users = [x for x in self._users if x['username'] != username]
            self._save()
        self._kill_sessions(username)
        self._change(actor, 'USER_DELETE', username, {'role': u['role']})
        return True

    # ---------------- 内部 ----------------
    def _user(self, username: str):
        if not username:
            return None
        with self._lock:
            for u in self._users:
                if u['username'] == username:
                    return u
        return None

    def _set_pwd(self, username: str, pwd: str, actor: str, must_change: int):
        salt, h = hash_password(pwd)
        with self._lock:
            for u in self._users:
                if u['username'] == username:
                    u['pwd_salt'] = salt
                    u['pwd_hash'] = h
                    u['must_change_pwd'] = int(must_change)
                    u['updated_at'] = time.time()
                    u['updated_by'] = actor
                    self._save()
                    return

    def _count_admins(self) -> int:
        with self._lock:
            return sum(1 for u in self._users
                       if u.get('role') == 'admin' and u.get('enabled', True))

    def _kill_sessions(self, username: str):
        with self._lock:
            for t, s in list(self._sessions.items()):
                if s['username'] == username:
                    self._sessions.pop(t, None)

    def _role_of(self, username: str) -> str:
        u = self._user(username)
        if u:
            return u.get('role') or ''
        return 'system' if username in ('system', 'offline-tool') else ''
