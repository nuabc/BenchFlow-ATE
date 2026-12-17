# -*- coding: utf-8 -*-
"""ATS922 审计日志 —— append-only + 链式校验

照 通用台架 `audit_log` 表结构（`ts / ts_iso / actor / actor_role / action / request_id /
location_no / reason / result / detail`）与 UI-001 §P8 规格实现。
差异：那套落 SQLite，本框架落 **JSONL**（追加一行一个 JSON），理由：
  ① 不引 SQL 依赖；② 追加写天然 append-only，不给出"改一行"的路径；
  ③ 现场能直接用记事本/Excel 打开看，事后核对不依赖本程序。

★ 三条纪律（照 通用台架 §P8）：
  1) **append-only** —— 本模块**只提供 append / read**，没有 update / delete；
  2) 界面**无删除/编辑按钮**，并明确标注"不可修改"；
  3) 导出 CSV 带上**链式校验列**（`prev_hash` / `row_hash` / `chain_ok`），便于事后
     核对完整性 —— 光有记录不够，还要能证明记录没被动过。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import threading
import time

__all__ = ['AuditLog']

#: 链式校验的起点（第一条的 prev_hash）
GENESIS = '0' * 64


class AuditLog(object):
    """追加型审计日志。线程安全。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)

    # ---------------- 写（唯一入口） ----------------
    def append(self, actor: str, action: str, target: str = '', result: str = 'OK',
               reason: str = '', detail=None, before=None, after=None,
               actor_role: str = '', request_id: str = '', ip: str = '') -> dict:
        """追加一条。**不存在修改/删除入口** —— 要改就再追一条（这正是审计该有的样子）。"""
        now = time.time()
        with self._lock:
            prev = self._last_hash()
            row = {
                'seq': self._next_seq(),
                'ts': round(now, 3),
                'ts_iso': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now)),
                'actor': actor or '',
                'actor_role': actor_role or '',
                'action': action or '',
                'target': target if isinstance(target, str) else json.dumps(target, ensure_ascii=False),
                'reason': reason or '',
                'result': result or '',
                'detail': detail if detail is not None else {},
                'before': before,
                'after': after,
                'request_id': request_id or '',
                'ip': ip or '',
                'prev_hash': prev,
            }
            row['row_hash'] = self._hash_row(row)
            line = json.dumps(row, ensure_ascii=False, sort_keys=True)
            with io.open(self.path, 'a', encoding='utf-8', newline='') as f:
                f.write(line + '\n')
                f.flush()
        return row

    # ---------------- 读 ----------------
    def read(self, limit: int = 500, actor: str = None, action: str = None,
             target: str = None, since: float = None, until: float = None,
             order: str = 'desc') -> list:
        rows = self._all()
        if actor:
            rows = [r for r in rows if r.get('actor') == actor]
        if action:
            rows = [r for r in rows if r.get('action') == action]
        if target:
            rows = [r for r in rows if target in (r.get('target') or '')]
        if since is not None:
            rows = [r for r in rows if float(r.get('ts') or 0) >= since]
        if until is not None:
            rows = [r for r in rows if float(r.get('ts') or 0) <= until]
        if order == 'desc':
            rows.reverse()
        return rows[:limit] if limit else rows

    def count(self) -> int:
        return len(self._all())

    def actions(self) -> list:
        """出现过的动作类型（供界面筛选下拉，不硬编码）"""
        return sorted({r.get('action') for r in self._all() if r.get('action')})

    def actors(self) -> list:
        return sorted({r.get('actor') for r in self._all() if r.get('actor')})

    # ---------------- 完整性 ----------------
    def verify_chain(self) -> dict:
        """逐行重算 row_hash 并核对 prev_hash —— 检出任何被改动/删除/插入的行。

        ★ 为什么必须做：一份"能改"的记录等于没有记录。链式校验让**事后篡改可见**：
          改一行 ⇒ 该行 row_hash 对不上；删一行 ⇒ 下一行 prev_hash 对不上。
          （不是密码学意义上的防篡改 —— 有写权限的人可以重算整条链；但它能挡住
           "随手改一个字"和"删掉一条不想让人看见的"，现场足够用，且不需要额外设施。）
        """
        rows = self._all()
        prev = GENESIS
        for i, r in enumerate(rows):
            if r.get('prev_hash') != prev:
                return {'ok': False, 'n': len(rows), 'bad_seq': r.get('seq'),
                        'why': f'第 {i + 1} 行 prev_hash 不匹配（可能被删除或插入了行）'}
            h = self._hash_row({k: v for k, v in r.items() if k != 'row_hash'})
            if h != r.get('row_hash'):
                return {'ok': False, 'n': len(rows), 'bad_seq': r.get('seq'),
                        'why': f'第 {i + 1} 行内容被改动（row_hash 不匹配）'}
            prev = r.get('row_hash')
        return {'ok': True, 'n': len(rows), 'bad_seq': None, 'why': ''}

    def to_csv(self, out_path: str) -> str:
        """导出 CSV（含链式校验列）。

        `chain_ok` 逐行标出该行在链上是否自洽 —— 导出的文件离开本机后
        仍能被核对，不必回连本程序。
        """
        rows = self._all()
        cols = ['seq', 'ts_iso', 'actor', 'actor_role', 'action', 'target',
                'before', 'after', 'reason', 'result', 'detail',
                'prev_hash', 'row_hash', 'chain_ok']
        prev = GENESIS
        os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)
        with io.open(out_path, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow(cols)
            for r in rows:
                self_ok = (r.get('prev_hash') == prev and
                           self._hash_row({k: v for k, v in r.items() if k != 'row_hash'})
                           == r.get('row_hash'))
                w.writerow([
                    r.get('seq'), r.get('ts_iso'), r.get('actor'), r.get('actor_role'),
                    r.get('action'), r.get('target'),
                    self._cell(r.get('before')), self._cell(r.get('after')),
                    r.get('reason'), r.get('result'), self._cell(r.get('detail')),
                    r.get('prev_hash'), r.get('row_hash'),
                    'OK' if self_ok else 'BROKEN',
                ])
                prev = r.get('row_hash')
        return out_path

    # ---------------- 内部 ----------------
    @staticmethod
    def _cell(v):
        if v is None:
            return ''
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False, sort_keys=True)
        return str(v)

    @staticmethod
    def _hash_row(row: dict) -> str:
        payload = json.dumps(row, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()

    def _all(self) -> list:
        if not os.path.isfile(self.path):
            return []
        out = []
        with io.open(self.path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:                            # noqa: BLE001
                    # 坏行**不能丢** —— 丢掉正好把"被破坏"这件事抹掉了。
                    # 保留成一个占位行，让 verify_chain 能报出来。
                    out.append({'seq': None, 'ts': 0, 'action': '(坏行)',
                                'ts_iso': '', 'actor': '', 'detail': {'raw': line[:200]},
                                'prev_hash': None, 'row_hash': None})
        return out

    def _next_seq(self) -> int:
        return len(self._all()) + 1

    def _last_hash(self) -> str:
        rows = self._all()
        for r in reversed(rows):
            if r.get('row_hash'):
                return r['row_hash']
        return GENESIS
