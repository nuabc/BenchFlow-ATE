# -*- coding: utf-8 -*-
"""ATS922 受试件（电池）登记 — 每个工位一份，P1/P2 同源。

★ 为什么必须"同源"：通用台架 UI-001 §P1 工位卡第①段与 §P2 顶部都要求显示"本工位电池"
  （序列号 / 电池构型 / 该构型对应的放电终止电压），且明确"P1 登记过的电池切到 P2
  即带入，不必重选"。若两个页面各存一份，现场会出现"卡片写 A 构型、详情页按 B 构型
  判终止电压"—— 显示与判定依据不一致，属于判定设备最不能容忍的错。

★ 序列号来源：一律操作员手动输入（"设备读回 SN"需求已撤销，硬件不支持）。
  ⇒ 本模块只做"记录 + 落盘 + 提供终止电压"，不碰任何寄存器，也不猜序列号。

★ 通用性：本模块不认识任何具体机型；构型清单与"构型 → 终止电压"映射由 profile 的
  阈值文件声明（`cmm_limits.amdt_options` / `discharge_stop_v_by_amdt`），换设备改配置。
"""
from __future__ import annotations

import io
import json
import os
import threading
import time

#: 序列号/件号长度上限（防手滑粘贴一整段文本进登记）。
#  ★★ 2026-10-08 由 **64 收紧到 20**（需求方口径：
#    「部件件号不用这么长的显示框，**一般 20 位就够了**」）。
#  ★ 为什么前端与后端要用**同一个数**：前端 `maxlength="20"` + `width:20ch` 管
#    **显示与输入**；后端这一条是**真源**（API 直接调用、脚本导入都绕过前端）。
#    两边不一致时会出现"界面能填、接口却拒"（或反之）—— 都属于"让界面说不成立的事"。
#  ★ 实测现场值都在 20 以内：`879028`(6) / `DEMO-SN-001`(13) / 标准试验台 泵件号 `974976`(6)。
MAX_SERIAL_LEN = 20


class BatteryRegistry:
    """受试件登记的落盘存储（线程安全，原子替换写）。

    ★★ 2026-10-08 新增 **档案隔离**（需求方实测指出）：
      ★ 缺陷形态：需求方切到 **标准试验台**（液压泵/马达试验台）后，P1 卡上仍显示
        **`DEMO-SN-001 / C/D/E / 终止值 5.0 V`** —— 那是**上一份档案（通用台架 电池设备）
        留下的登记**。而 `reload_profile` 的注释当时写着"**不重建登记 —— 那些与档案无关**"
        ⇒ **这个假设是错的**：登记是"**这台设备上的这一件受试件**"，
        换一台设备（电池 → 液压泵）它就**不适用**了。
        现场看到的是：一台泵的试验台上挂着电池的终止电压，
        **而操作员会把它当成这次试验的要求** —— 正是"界面说一件不成立的事"。
      ★ 处置：**登记按档案隔离**。记录里存 `profile`；读的时候**只认本档案的记录**
        （别的档案的记录**不删**，只是不生效 —— 换回去还在）。
      ★ 为什么不直接清库：那会**毁掉另一台设备已登记的受试件信息**（不可逆）。
        隔离是"不生效"，清除是"销毁证据"，两者代价完全不同。
    """

    def __init__(self, path: str, profile: str = ''):
        self.path = path
        #: 本实例所属档案名（空 = 不过滤，兼容旧调用）
        self.profile = str(profile or '')
        self._lock = threading.RLock()
        self._sessions: dict = {}
        self._load()

    def set_profile(self, profile: str):
        """换档案时**换隔离域**（`reload_profile` 调）。★ 不删任何数据，只换"认哪一批"。"""
        with self._lock:
            self.profile = str(profile or '')

    # ---------- 读 ----------
    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with io.open(self.path, encoding='utf-8') as f:
                data = json.load(f)
        except Exception:                                     # noqa: BLE001
            # 登记文件损坏不该让整个服务起不来；但也不能装作读过 —— 记空并留着文件
            self._sessions = {}
            return
        raw = data.get('sessions') if isinstance(data, dict) else None
        if isinstance(raw, dict):
            self._sessions = {str(k): dict(v) for k, v in raw.items()
                              if isinstance(v, dict)}

    def _in_scope(self, rec: dict) -> bool:
        """这条登记是不是**本档案**的。★ 旧记录没有 `profile` 字段 ⇒ 视为"未归档"。"""
        if not self.profile:
            return True
        return str((rec or {}).get('profile') or '') == self.profile

    def get(self, ch) -> dict:
        with self._lock:
            rec = self._sessions.get(str(ch)) or {}
            if rec and not self._in_scope(rec):
                return {}          # 别的档案的登记 ⇒ **不生效**（不删）
            return dict(rec)

    def all(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._sessions.items()
                    if self._in_scope(v)}

    # ---------- 写 ----------
    def register(self, ch, serial, amdt, stop_v, actor: str = '') -> dict:
        """登记/更新一个工位的受试件。

        ★ 序列号必填：设备读不回 SN，空序列号意味着"这批数据不知道是谁的"，
          报告与追溯都会失去意义 ⇒ 宁可不登记，也不落一条空 SN。
        """
        serial = str(serial or '').strip()
        if not serial:
            raise ValueError('序列号不能为空（设备不读回 SN，必须人工录入）')
        if len(serial) > MAX_SERIAL_LEN:
            raise ValueError(f'序列号过长（≤{MAX_SERIAL_LEN} 字符）')
        rec = {
            'serial': serial,
            'amdt': str(amdt or ''),
            'stop_v': stop_v,
            # ★ 记下这件受试件是在**哪份档案**（哪台设备）上登记的
            'profile': self.profile,
            'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'updated_by': str(actor or ''),
        }
        with self._lock:
            self._sessions[str(ch)] = rec
            self._save()
        return dict(rec)

    def clear(self, ch) -> bool:
        with self._lock:
            rec = self._sessions.get(str(ch)) or {}
            # ★ 2026-11-10 Gemini 体检：跨档案登记**不删**（与本类"隔离=不生效、
            #   清除=销毁证据"的口径一致）。UI 里清除按钮只在登记可见时渲染，
            #   此分支是给直调 API 的兜底。
            if not self._in_scope(rec):
                return False
            self._sessions.pop(str(ch), None)
            self._save()
        return True

    def _save(self):
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'sessions': self._sessions}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)


def resolve_stop_voltage(cmm: dict, amdt: str):
    """构型 → 放电终止电压。未声明的构型返回 None（不猜）。"""
    table = (cmm or {}).get('discharge_stop_v_by_amdt') or {}
    if isinstance(table, dict) and amdt in table:
        try:
            return float(table[amdt])
        except (TypeError, ValueError):
            return None
    return None


def amdt_options(cmm: dict) -> list:
    """可选构型清单（由 profile 声明，不硬编码）。"""
    opts = (cmm or {}).get('amdt_options')
    if isinstance(opts, list) and opts:
        return [str(o) for o in opts]
    table = (cmm or {}).get('discharge_stop_v_by_amdt') or {}
    return [str(k) for k in table] if isinstance(table, dict) else []