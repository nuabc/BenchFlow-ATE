# -*- coding: utf-8 -*-
"""ATS922 Web UI 服务器 — HTTP API

照 标准试验台 的 UIServer 设计，提供：

状态与趋势
  GET  /api/status                 全通道状态
  GET  /api/trend/{ch}             该通道历史缓冲（P2 曲线用）
  GET  /api/machine                机型信息

工序管理（P3 工序编辑）
  GET  /api/procedures             工序列表
  GET  /api/procedure/get          读一份工序的完整 JSON（编辑用）
  POST /api/procedure/save         保存工序 JSON
  POST /api/procedure/load         加载工序到执行器
  POST /api/procedure/new          新建（复制模板）
  POST /api/procedure/delete       删除

通道管理（P1 新建通道 / 传感器配置）
  GET  /api/channels               通道表
  POST /api/channels/save          保存通道表
  POST /api/channels/add           新增通道
  POST /api/channels/delete        删除通道

设备接入（P12 档案 = 一台设备；工位 = "哪个工位显示哪些通道"）
  GET  /api/profiles               档案列表 + 逐项校验摘要
  POST /api/profiles/new           从模板建新档案
  POST /api/profiles/save          改档案身份（合并写）
  POST /api/profiles/activate      记为当前档案（下次启动生效）
  GET  /api/profiles/channels      指定档案的通道定义
  POST /api/profiles/channels/save 保存指定档案的通道表
  POST /api/profiles/channels/copy 以已闭环档案为范例整表复制
  GET  /api/profiles/stations      指定档案的工位定义 + 可用通道清单
  POST /api/profiles/stations/save 保存工位定义（只改 stations 段；未知通道 fail-closed）

控制
  POST /ctl/{ch}/{action}          start/stop/pause/resume/advance/abort
  POST /api/start_all /stop_all

静态
  GET  /                            web/index.html
"""
from __future__ import annotations

import csv
import datetime
import io
import json
import os
import re
import shutil
import threading
import time
import traceback
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from typing import Optional
from urllib.parse import unquote

from framework.supervisor import ChannelSupervisor
from framework.audit import AuditLog
from framework.auth import Auth, AuthError, SAFE_ACTIONS, role_label
from framework.path_safety import confined_file
# ★★ 2026-10-11（第 28 轮完整审查）：配置写入前**先留快照**。
#   由来见 `framework/backup.py` 文件头 —— 阈值文件曾被覆盖且无备份。
from framework import backup as backup_tools
from framework.safety import THRESHOLD_SECTIONS
from framework.battery import (BatteryRegistry, amdt_options,
                               resolve_stop_voltage)
from framework.calibration import CalibrationLedger, DEFAULT_CAL_CFG
from framework import profiles as profile_tools
from framework import pkg_guard   # ★ docs/14 分发包守卫（分发版禁自动 seed admin）


# ============================================================================
#  ★★★ 动作表 —— 鉴权与审计的**唯一落点**
#
#  为什么是"一张表"而不是在每个端点里各写一遍：
#    逐个端点写 `require(...)` + `audit.append(...)`，只要漏一个端点，
#    那个动作就**既不鉴权也不留痕**，而且没有任何测试会报警（因为"没写"不报错）。
#    合成一张表之后，"漏登记"变成**结构上可见**的事：表里没有 ⇒ 直接拒绝
#    （fail-closed），新加端点忘了登记时是"这个功能用不了"，看得见、好修。
#
#  返回 (action, perm, target, safe)：
#    action —— 审计里的动作名；perm —— 需要的权限；target —— 审计里的"对象"；
#    safe   —— ★ True = **停机类动作**：免登录、免角色（照 auth.SAFE_ACTIONS 的
#              同一条红线：绝不能因为"要登录"把停机挡在门外）。
# ============================================================================

#: 单通道停机类动作（对应 auth.SAFE_ACTIONS，但这里用的是**路由里的原始词**）
SAFE_CTL_ACTIONS = {'stop', 'abort', 'void'}

#: ★★ K1（第 29 轮）：**允许 `safe=True`（免登录免角色）的全部动作**。
#:   ★ 为什么要有这一处"唯一声明"：`safe` 原本是每条路由**手写**的布尔值，
#:     `/api/profiles/reload` 就是其中**漏改**的一处（写了 True，而它会当场换掉运行中的
#:     档案、**拆掉全部执行器**）⇒ 任何匿名终端都能中止正在跑的充放电试验。
#:   ★ 修法：白名单成为**权威** —— `_policy_post()` 里强制
#:     `safe and (action in SAFE_ALLOWED_ACTIONS)`。
#:     ⇒ 将来新加端点若有人误写 `safe=True`，后果是"**这个动作需要登录**"
#:       （fail-closed：看得见、好修），而不再是"**匿名就能停设备**"（静默、危险）。
#:   ★ 只有**停机/急停**在名单里 —— 理由是"现场任何时候都必须能停下来"。
#:     要"先选一个新配置/新档案"才能做的动作**不是**停机类（那是配置决定）。
SAFE_ALLOWED_ACTIONS = ('RUN_STOP', 'RUN_ABORT', 'RUN_VOID', 'RUN_STOP_ALL')

#: ★★ **绝不允许** `safe=True` 的动作（穷举清单）：
#:   会拆执行器 / 改配置 / 改工序 / 改权限 / 删证据的，一律不许免登录。
#:   ★ 用途两层：① 测试拿它**逐条探测** `_policy_post`，确认无一能取到 safe=True；
#:     ② 将来新增同类端点时**把它加进这份清单** —— 加的那一刻测试就替你验一遍。
NEVER_SAFE_ACTIONS = (
    # 档案（机型真源）：换档案会拆全部执行器
    'PROFILE_RELOAD', 'PROFILE_SAVE', 'PROFILE_NEW', 'PROFILE_ACTIVATE',
    'PROFILE_CONFIG_COPY', 'STATIONS_SAVE',
    # 通道表 / 阈值 / 工序（硬件映射与判定真源）
    'CHANNEL_SAVE', 'CHANNEL_ADD', 'CHANNEL_DELETE', 'CHANNEL_COPY',
    'THRESHOLD_SAVE', 'PROC_SAVE', 'PROC_NEW', 'PROC_DELETE', 'PROC_LOAD',
    # 权限
    'USER_CREATE', 'USER_ROLE', 'USER_ENABLE', 'USER_DELETE', 'PASSWORD_RESET',
    'PASSWORD_CHANGE',
    # 其它有副作用的
    'REPORT_DELETE', 'REPORT_TEST', 'REPORT_CAL', 'CALIB_APPLY',
    'BATTERY_REGISTER', 'BATTERY_CLEAR', 'SIM_FAULT', 'ALARM_ACK', 'RUN_START_ALL',
    # 标定台账（WP1）：落账/回写通道表/承认到期告警，全部有副作用
    'CAL_COMMIT', 'CAL_ACK',
)


def _ts_local_to_epoch(s) -> float:
    """记录 CSV 时间戳（本地墙钟 `YYYY-MM-DD HH:MM:SS[.ffffff]`）→ epoch 秒。

    ★ 基准 = 本机本地时间（`time.mktime`），与内存 trend 的 `time.time()` 同源 ——
      文件回放与实时曲线必须落在**同一时间轴**上，这里若按 UTC 解析，
      整条曲线会整体偏一个时区差（+8h），回放就失去意义。
    """
    s = str(s or '').strip()
    for fmt in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S'):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            # ★ 2026-11-10 Gemini 体检 M1：`timetuple()` 会丢掉 microsecond ⇒
            #   回放曲线时间轴被截成整秒。手工补回微秒部分。
            return time.mktime(dt.timetuple()) + dt.microsecond / 1e6
        except ValueError:
            continue
    raise ValueError(f'时间戳无法解析：{s!r}')


# 档案文档静态路由 /help/<file>（T3 规程查看器 PDF 分支）：扩展名白名单 + Content-Type。
# ★ 白名单兼作访问边界：档案目录里的 channels.csv / profile.json / thresholds.json
#   全部不在名单内 ⇒ 不可能经此路由读出。
_HELP_DOC_EXT = {'.pdf', '.html', '.htm', '.txt', '.png', '.jpg'}
_HELP_DOC_CT = {
    '.pdf': 'application/pdf',
    '.html': 'text/html; charset=utf-8',
    '.htm': 'text/html; charset=utf-8',
    '.txt': 'text/plain; charset=utf-8',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
}


def _csv_duration_s(path: str, tail_chunk: int = 8192) -> float:
    """记录 CSV 的时长（秒）= 末数据行 ts − 首数据行 ts；读不到任何可解析时间戳 ⇒ 0。

    首数据行 = 第 3 行（L1 显示表头 + L2 机器表头，WP7 双表头契约）；
    末数据行从文件**尾部**读一个块（14h/9.7MB 是常态，不许整文件扫）。
    清单接口（/api/trend/files）对 M8 CH0 的 1368 个文件逐个调它，
    所以每文件的 I/O 必须是 O(1)：3 行 + 一个 8KB 尾块。
    """
    try:
        with open(path, 'rb') as f:
            for _ in range(2):
                if not f.readline():
                    return 0
            first = f.readline()
            if not first:
                return 0
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - tail_chunk))
            tail = f.read()
        first_ts = first.decode('utf-8-sig', 'replace').split(',', 1)[0].strip()
        tail_lines = [ln for ln in tail.decode('utf-8', 'replace').splitlines() if ln.strip()]
        if not tail_lines:
            return 0
        # 尾块第一行可能是被截断的半行 —— 但**最后一行**永远是完整行
        last_ts = tail_lines[-1].split(',', 1)[0].strip()
        t0 = _ts_local_to_epoch(first_ts)
        t1 = _ts_local_to_epoch(last_ts)
        if t1 < t0:
            return 0
        return round(t1 - t0, 1)
    except Exception:                                   # noqa: BLE001
        return 0


def _policy_post_raw(path: str, body: dict):
    """POST 路由 → (action, perm, target, safe)。**内部函数** —— 不经白名单强制。

    ★ 不要直接调它；调 `_policy_post()`（它会把 safe 压回白名单内）。"""
    # —— 运行控制（/ctl/{ch}/{action}）：单个通道 ——
    if path.startswith('/ctl/'):
        parts = path.split('/')
        ch = parts[2] if len(parts) > 2 else '?'
        act = (parts[3] if len(parts) > 3 else '?').lower()
        # ★ 这里必须是**路由里的原始词**（stop/abort/void）去对 SAFE 集合，
        #   不能用拼出来的审计动作名 RUN_STOP —— 两者对不上时，停机会被登录挡住
        #   （实测踩到：这恰恰是"要登录才能急停"的设计事故）。
        return (f'RUN_{act.upper()}', 'run.control', f'CH{ch}',
                act in SAFE_CTL_ACTIONS)
    # —— 运行控制：整机 ——
    if path == '/api/start_all':
        return ('RUN_START_ALL', 'run.control', 'ALL', False)
    if path == '/api/stop_all':
        return ('RUN_STOP_ALL', 'run.control', 'ALL', True)   # ★ 整机停止也免登录
    # —— 工序（测试定义） ——
    if path == '/api/procedure/load':
        ch = body.get('channel')
        return ('PROC_LOAD', 'procedure.load',
                f"{body.get('file', '')}[{body.get('index', 0)}]"
                + (f' → CH{ch}' if ch is not None else ' → 全部通道'), False)
    if path == '/api/procedure/save':
        return ('PROC_SAVE', 'procedure.edit',
                f"{body.get('file', '')}[{body.get('index', 0)}]", False)
    if path == '/api/procedure/new':
        return ('PROC_NEW', 'procedure.edit', str(body.get('id', '')), False)
    if path == '/api/procedure/delete':
        return ('PROC_DELETE', 'procedure.edit', str(body.get('file', '')), False)
    # —— 通道表（硬件映射真源） ——
    #  ★ target 提取必须对坏输入免疫：这里曾因 `'nope'.get` 抛 AttributeError，
    #    在**鉴权之前**就把整个请求打成 500 —— 比业务分支自己的校验更早死。
    #    规则：动作表里的提取只许用"取不到就给占位"的写法，不许假设载荷形状。
    if path == '/api/channels/save':
        rows = body.get('channels')
        n = len(rows) if isinstance(rows, (list, tuple, str)) else 0
        return ('CHANNEL_SAVE', 'channel.cfg', f'channels.csv（{n} 行）', False)
    if path == '/api/channels/add':
        c = body.get('channel')
        c = c if isinstance(c, dict) else {}
        return ('CHANNEL_ADD', 'channel.cfg', str(c.get('通道名', '<无效载荷>')), False)
    if path == '/api/channels/delete':
        return ('CHANNEL_DELETE', 'channel.cfg', str(body.get('name', '')), False)
    # —— 阈值（计量门槛） ——
    if path == '/api/thresholds/save':
        return ('THRESHOLD_SAVE', 'threshold.cfg', 'thresholds.json', False)
    # —— 报告 ——
    if path == '/api/report/generate':
        return ('REPORT_TEST', 'report.generate', f"CH{body.get('channel', 0)}", False)
    if path == '/api/report/cal':
        return ('REPORT_CAL', 'calib.cfg', str(body.get('channel', '')), False)
    if path == '/api/report/delete':
        return ('REPORT_DELETE', 'report.delete', str(body.get('file', '')), False)
    # —— 标定 ——
    if path == '/api/calibration/apply':
        return ('CALIB_APPLY', 'calib.cfg', str(body.get('channel', '')), False)
    # 标定台账（WP1）：commit = 台账+归档+通道表回写+提交式生效（一次显式确认全落）；
    # ack = 到期告警确认（写 ack.log，只许台账里有的记录，fail-closed）。
    if path == '/api/calibration/commit':
        return ('CAL_COMMIT', 'calib.cfg',
                f"{body.get('channel', '')}[{str(body.get('mode', ''))[:16]}]", False)
    if path == '/api/calibration/ack':
        return ('CAL_ACK', 'calib.cfg',
                str(body.get('cal_id') or body.get('channel') or ''), False)
    # —— 受试件登记（序列号人工录入；run.control 覆盖三种角色） ——
    if path == '/api/battery/register':
        return ('BATTERY_REGISTER', 'run.control',
                f"CH{body.get('channel', 0)} SN={str(body.get('serial', ''))[:32]}", False)
    if path == '/api/battery/clear':
        return ('BATTERY_CLEAR', 'run.control', f"CH{body.get('channel', 0)}", False)
    # —— 设备接入（档案是机型档案真源 ⇒ machine.cfg） ——
    if path == '/api/profiles/new':
        return ('PROFILE_NEW', 'machine.cfg', str(body.get('name', '')), False)
    if path == '/api/profiles/save':
        return ('PROFILE_SAVE', 'machine.cfg', str(body.get('name', '')), False)
    if path == '/api/profiles/activate':
        return ('PROFILE_ACTIVATE', 'machine.cfg', str(body.get('name', '')), False)
    # ★ 运行中换档案（载入→校验→应用）：**比"标记"权限更高** ——
    #   标记只影响下次启动，而这一条**当场换掉正在运行的设备档案**，
    #   会拆掉全部执行器。故单独一个动作名、单独立审计，不与标记混在一起。
    # ★★ 2026-10-08 修（Gemini 全项目扫描 + 回代码验真）：safe 由 **True 改为 False**。
    #   ★ 缺陷：`safe=True` 的语义是"**免登录、免角色**"（见本文件第 79/1352 行：
    #     「safe=True = 停机类动作：免登录、免角色，直接放行」）⇒
    #     该接口**任何匿名终端**都能调，而它会**当场换掉运行中的档案、拆掉全部执行器**
    #     ⇒ 正在跑的充放电测试被强制中止（本文件 158 行的注释自己就写了"会拆掉全部执行器"）。
    #   ★ 为什么它**不是**停机类动作：停机/急停免鉴权的**理由**是
    #     "现场任何时候都必须能停下来"；而 reload 要**先选一个新档案**，
    #     那是**配置决定**（需 `machine.cfg`），只是**恰好**会把运行停掉。
    #     把"能停"与"能换配置"混为一谈，等于把配置权匿名开放。
    #   ★ 反证（同一张表内的不一致）：**破坏性更强**的 reload 是 True，而
    #     **无害**的 `PROFILE_ACTIVATE`（只写个标记文件、下次启动才生效）却是 False
    #     —— 同类动作两个口径，说明这是**漏改**而不是有意设计。
    #   ★ 仍然免鉴权的停机类：`RUN_STOP_ALL`（整机停止）—— 那才是真正要保证"任何时候能停"的。
    if path == '/api/profiles/reload':
        return ('PROFILE_RELOAD', 'machine.cfg',
                f"{body.get('name', '')}（运行中应用）", False)
    # 通道定义是硬件映射真源 ⇒ channel.cfg（与运行档案的通道表同一档权限）
    if path == '/api/profiles/channels/save':
        return ('CHANNEL_SAVE', 'channel.cfg',
                f"{body.get('name', '')}/channels.csv", False)
    if path == '/api/profiles/channels/copy':
        return ('CHANNEL_COPY', 'channel.cfg',
                f"{body.get('from', '')} → {body.get('name', '')}/channels.csv", False)
    # 设备配置整份复制（阈值/计算/回路/工序/报告模板）—— 接入一台设备要能把配置一起带过来
    if path == '/api/profiles/config/copy':
        return ('PROFILE_CONFIG_COPY', 'machine.cfg',
                f"{body.get('from', '')} → {body.get('name', '')}/设备配置", False)
    # 模拟器故障注入（仅演示/自检用；**仅 simulated 驱动**，真实硬件一律拒绝）
    if path == '/api/sim/fault':
        return ('SIM_FAULT', 'diag.view',
                f"CH{body.get('channel', '')} → {body.get('mode', '')}", False)
    # 工位定义（P12：工位命名与"哪个工位显示哪些通道"属于机型档案内容）
    #   target 形如 `<档案名>/stations` —— 审计要能回答"改了哪台设备的工位"
    if path == '/api/profiles/stations/save':
        return ('STATIONS_SAVE', 'machine.cfg',
                f"{body.get('name', '')}/stations", False)
    # —— 设备接入 2.0（积木库 / devices.json 编译 / 硬件扫描与在线点测） ——
    if path == '/api/catalog/devices/save':
        return ('CATALOG_DEVICE_SAVE', 'machine.cfg',
                str(body.get('catalog_id', '')), False)
    if path == '/api/profiles/devices/preview':
        return ('DEVICES_PREVIEW', 'machine.cfg',
                f"{body.get('name', '')}/devices.json", False)
    if path == '/api/profiles/devices/save':
        return ('DEVICES_SAVE', 'machine.cfg',
                f"{body.get('name', '')}/devices.json", False)
    if path == '/api/hardware/scan_modbus':
        return ('HARDWARE_SCAN', 'machine.cfg',
                str(body.get('port', '')), False)
    if path == '/api/hardware/probe':
        _act = str(body.get('action', 'read') or 'read')
        _tgt = f"{_act}:{body.get('device_id', '')}"
        if _act == 'write':
            _tgt += f"={body.get('value', '')}"
        return ('HARDWARE_PROBE', 'machine.cfg', _tgt, False)
    # —— Phase 2：可视化测试流程编排 / CSV 导入 / 单步试跑 ——
    if path == '/api/profiles/procedures/save':
        _m = body.get('meta') if isinstance(body.get('meta'), dict) else {}
        return ('PROC_BUILDER_SAVE', 'machine.cfg',
                f"{body.get('name', '')}/{_m.get('procedure_id', '')}", False)
    if path == '/api/profiles/procedures/delete':
        return ('PROC_BUILDER_DELETE', 'machine.cfg',
                f"{body.get('name', '')}/{body.get('procedure_id', '')}", False)
    if path == '/api/profiles/procedures/import_csv':
        return ('PROC_BUILDER_IMPORT', 'machine.cfg',
                str(body.get('name', '')), False)
    if path == '/api/profiles/procedures/dry_run':
        _st = body.get('step') if isinstance(body.get('step'), dict) else {}
        return ('PROC_STEP_DRY_RUN', 'machine.cfg',
                f"{body.get('name', '')}/{_st.get('step_id', '')}({body.get('mode', 'simulated')})", False)
    # —— 商用白标与主题配置 ——
    if path == '/api/branding/save':
        return ('BRANDING_SAVE', 'machine.cfg',
                str(body.get('app_title', ''))[:40], False)
    # —— 报警确认 ——
    if path == '/api/alarm/ack':
        return ('ALARM_ACK', 'diag.view',
                str(body.get('id', body.get('channel', ''))), False)
    # —— 用户与口令 ——
    if path == '/api/users/create':
        return ('USER_CREATE', 'user.manage', str(body.get('username', '')), False)
    if path == '/api/users/role':
        return ('USER_ROLE', 'user.manage', str(body.get('username', '')), False)
    if path == '/api/users/enable':
        return ('USER_ENABLE', 'user.manage', str(body.get('username', '')), False)
    if path == '/api/users/delete':
        return ('USER_DELETE', 'user.manage', str(body.get('username', '')), False)
    if path == '/api/users/reset':
        return ('PASSWORD_RESET', 'user.manage', str(body.get('username', '')), False)
    if path == '/api/password':
        return ('PASSWORD_CHANGE', 'auth.pwd', '自己', False)
    # 登录/登出在 handler 里特殊处理（它们自己写审计）
    if path in ('/api/login', '/api/logout'):
        return None
    # ★ 未登记 ⇒ fail-closed：返回一个"谁都做不了"的动作，由调用方拒绝
    return ('UNREGISTERED', '__unregistered__', path, False)


def _policy_post(path: str, body: dict):
    """**唯一入口**：拿路由的动作/权限/对象/是否免登录。

    ★★ K1（第 29 轮）：**在这里强制白名单** —— 手写的 `safe=True` 只有在
      `SAFE_ALLOWED_ACTIONS` 里才生效，否则**压成 False**（fail-closed）。
      这样"新加端点时忘改安全标志"的后果变成"需要登录"（可见、可修），
      而不是"匿名可停设备"（静默、危险）。
    ★★ 注意：**`_policy_post_raw` 末尾的 `UNREGISTERED` 默认返回必须在 raw 里** ——
      第一版把它留在了本包装函数体内（在 `return out` 之后）⇒ 成了**死代码**
      ⇒ 未登记端点不再 fail-closed，而是掉进路由阶段返回 **404**
      （实测被 `HTTP：已登记/未登记 → 403/401` 两条用例抓到）。
    """
    out = _policy_post_raw(path, body)
    if not out:
        return out
    action, perm, target, safe = out
    if safe and action not in SAFE_ALLOWED_ACTIONS:
        return (action, perm, target, False)
    return out


def validate_thresholds_payload(data):
    """校验要落盘的阈值内容。返回 (ok, error)。

    ★ 为什么不能只判"是 dict"（真实数据损坏事故）：HTTP 客户端把未登录的
      401 响应 `{"error":...,"code":"NO_SESSION","need_login":true}` 直接回存，
      它既是合法 JSON 又是合法对象，却**没有任何限值段** —— 一旦落盘，
      安全判定会静默回退代码默认值（超温 60 ℃ / 超压 7.7 V 这些兜底常量），
      保护悄悄失效且测试全绿。⇒ 必须要求至少声明一个限值段。
    """
    if not isinstance(data, dict):
        return False, 'thresholds 必须是对象'
    if {'error', 'need_login', 'code'} & set(data):
        return False, 'thresholds 不能是接口错误响应（缺少限值段）'
    if not any(s in data for s in THRESHOLD_SECTIONS):
        return False, ('thresholds 缺少限值段（至少一个：' +
                       '/'.join(THRESHOLD_SECTIONS) + '）')
    return True, ''


def _policy_get(path: str):
    """GET 路由 → (perm) 或 None（None = 匿名可读）。

    ★ 读操作默认匿名：现场单机、只读不改变状态，且大屏看板免登录是有价值的。
      真正敏感的两个读取（审计、用户）单独要求登录。
    """
    if path in ('/api/audit', '/api/audit.csv'):
        return 'audit.export' if path.endswith('.csv') else 'audit.view'
    if path == '/api/users':
        return 'user.manage'
    if path in ('/api/diagnostics', '/api/logs'):
        return 'diag.view'
    if path == '/api/calibration/ledger':
        # 台账读侧：三种登录角色都可看（calib.view 与 calib.cfg 分档：
        #   看台账 ≠ 能落账/改容差，最小权限）
        return 'calib.view'
    if path in ('/api/profile', '/api/channels', '/api/reports'):
        return 'machine.cfg'
    # ★ 设备接入的三个读接口（档案列表 / 指定档案的通道表 / 工位定义）一律 machine.cfg：
    #   它们读出来的是机型档案真源（串口、寄存器映射、工位命名），与写同档。
    #   曾经只登记了 stations 而漏了 profiles / profiles.channels ⇒ 那两条匿名可读，
    #   等于把"整份机型档案 + 任意档案的寄存器映射"对外免登录开放（最小权限缺口）。
    if path in ('/api/profiles', '/api/profiles/channels', '/api/profiles/stations',
                '/api/profiles/devices', '/api/catalog/devices', '/api/hardware/ports',
                '/api/profiles/procedures', '/api/profiles/procedures/export_csv'):
        return 'machine.cfg'
    if path == '/api/thresholds':
        return 'threshold.cfg'
    return None


#: 这些动作的审计由 framework.auth 自己写（拿得到 before/after 与业务语义），
#: 动作表不要再重复记一遍 —— 同一件事两条记录会把"改了几次"数错。
_AUTH_SELF_AUDITED = {'PASSWORD_CHANGE', 'PASSWORD_RESET', 'USER_CREATE',
                      'USER_ROLE', 'USER_ENABLE', 'USER_DELETE'}


def _link_health(supervisor) -> dict:
    """汇总各工位的链路健康，供界面显示"为什么没数据"。

    ★ 为什么要单独汇总而不是让前端逐个查：
      链路状态是**设备级事实**（同一根蓝牙 485 上的所有工位一起掉），
      但驱动实例是**每工位一个**。前端拿不到驱动对象，也不该去拿 ——
      驱动只存在于采样线程里。所以由服务端把"当前每个工位的链路是什么样"
      压成一个可下发的快照（只含状态与文字，不含任何句柄/串口细节）。

    ★ 为什么"未知"是默认值而不是"在线"：
      没有执行器（工位还没开工）时**没有驱动实例**，此时说"在线"是编的。
      默认值必须是最保守的那个 —— 这也和界面"无效必画"的口径一致：
      不知道就画成不知道，不要画成正常。
    """
    out = {'known': False, 'offline': 0, 'online': 0, 'reasons': []}
    try:
        executors = getattr(supervisor, '_executors', None) or {}
    except Exception:                                         # noqa: BLE001
        return out
    for ch in sorted(executors):
        ex = executors[ch]
        drv = getattr(ex, 'driver', None)
        if drv is None or not hasattr(drv, 'is_online'):
            continue
        out['known'] = True
        try:
            online = bool(drv.is_online())
        except Exception:                                     # noqa: BLE001
            online = False
        if online:
            out['online'] += 1
            continue
        out['offline'] += 1
        reason = ''
        if hasattr(drv, 'degraded_reason'):
            try:
                reason = str(drv.degraded_reason() or '')
            except Exception:                                 # noqa: BLE001
                reason = ''
        if reason:
            out['reasons'].append({'channel': ch, 'reason': reason})
    return out


class _StrictHTTPServer(ThreadingMixIn, HTTPServer):
    """关闭端口复用 + 线程随主进程退出 + **并发上限**（第 29 轮，docs/09 #28）。

    ★ allow_reuse_address 必须关掉（实测踩过）：
      HTTPServer 默认 allow_reuse_address=1。在 **Windows 上 SO_REUSEADDR 的语义
      与 Linux 相反** —— 它允许第二个进程**同时绑定同一端口**，且第二个进程
      "看起来启动成功"。于是会出现最迷惑的一种现象：
      **你改了代码、重启了服务，但实际响应请求的还是那个没死的旧进程。**
      关掉之后端口被占会立刻报错退出，不会静默共存。
      （Windows 没有 Linux 的 TIME_WAIT 占用问题，关掉无副作用。）

    ★ daemon_threads=True 让 Ctrl-C 能干净退出，不留挂起的请求线程。

    ★★ #28（第 29 轮）：**并发上限**。
      ★ 缺口：`ThreadingMixIn` 原先是**无上限**的 —— 每个进来的连接开一个线程。
        慢请求/大请求（或前端 bug 反复重试）可以**无限**堆线程，
        把内存和调度吃光，而本机同时还在跑**采集与判定** —— 那是关掉测量，不只是卡界面。
      ★ 做法：用一个信号量把**同时处理中的请求**限住；满了就**立刻回 503**，
        而不是排长队。★ 为什么是"拒绝"而不是"排队"：
          ① 排队会让**响应时间无上限**增长（现场看到的是"点了没反应"，
             分不清是卡还是坏）；503 是**明确且可解释**的；
          ② 本项目对"静默劣化"是零容忍的 —— 503 会带上原因，看得见。
      ★ 上限取 `MAX_CONCURRENT_REQUESTS`（默认 24）：够 4~8 个页面正常用，
        又远小于"把机器拖垮"的量级。
    """
    allow_reuse_address = False
    daemon_threads = True

    #: 同时处理中的请求上限（超过即 503；见类注释的取舍说明）
    MAX_CONCURRENT_REQUESTS = 24
    #: 单连接**读超时**（秒）。★ 没有它，一个只连不发（或极慢发）的客户端
    #: 会**永久**占住一个线程 —— 少量这种连接就能把并发额度耗尽。
    request_timeout = 15.0

    def __init__(self, *a, **kw):
        self._slots = threading.BoundedSemaphore(self.MAX_CONCURRENT_REQUESTS)
        self.saturated_count = 0
        super().__init__(*a, **kw)

    def process_request_thread(self, request, client_address):
        # ★ 拿不到额度 ⇒ **不排队**，直接由下面走到 handler 里回 503。
        #   用一个标记把"超载"这件事**传进去**，而不是让连接悬着。
        got = self._slots.acquire(blocking=False)
        if not got:
            self.saturated_count += 1
        try:
            if not got:
                # 不回 503 就走不了正常 handler（它会去查路由）⇒ 这里直接写一个最小响应。
                # ★ 只写必需的头，且**不读**请求体（读体正是慢客户端能拖住我们的地方）。
                try:
                    request.settimeout(2.0)
                    body = (b'{"error":"\xe6\x9c\x8d\xe5\x8a\xa1\xe8\xbf\x87\xe8\xbd\xbd'
                            b'\xef\xbc\x9a\xe5\xb9\xb6\xe5\x8f\x91\xe4\xb8\x8a\xe9\x99\x90'
                            b'\xef\xbc\x8c\xe8\xaf\xb7\xe7\xa8\x8d\xe5\x90\x8e\xe9\x87\x8d'
                            b'\xe8\xaf\x95","code":"OVERLOADED"}')
                    request.sendall(
                        b'HTTP/1.1 503 Service Unavailable\r\n'
                        b'Content-Type: application/json; charset=utf-8\r\n'
                        b'Content-Length: ' + str(len(body)).encode() + b'\r\n'
                        b'Connection: close\r\n\r\n' + body)
                except OSError:
                    pass
                return
            return super().process_request_thread(request, client_address)
        finally:
            if got:
                try:
                    self._slots.release()
                except ValueError:
                    pass


class ATS922Server:
    """Web UI 服务器 — 包裹 ChannelSupervisor。"""

    def __init__(self, profile_dir: str, machine_id: str = 'M4',
                 web_dir: str = 'web', output_dir: str = 'logs',
                 port: int = 8080, driver_type: str = 'simulated',
                 host: str = '127.0.0.1', config_dir: str = 'config',
                 admin_password: str = None, sim_auto_ack: bool = False):
        self.port = port
        #: --sim-auto-ack（headless E2E）：透传给监督器/执行器。
        self.sim_auto_ack = sim_auto_ack
        #: 监听地址。默认回环 = 只有本机能访问（见 start() 的说明）
        self.host = host
        self.web_dir = web_dir
        self.profile_dir = profile_dir
        self.machine_id = machine_id
        self.driver_type = driver_type
        self.config_dir = config_dir
        self.sup = ChannelSupervisor(
            profile_dir=profile_dir,
            machine_id=machine_id,
            output_dir=output_dir,
            driver_type=driver_type,
            sim_auto_ack=sim_auto_ack,
        )
        self._procedures_dir = os.path.join(profile_dir, 'procedures')
        self._channels_csv = os.path.join(profile_dir, 'channels.csv')
        self._reports_tpl = os.path.join(profile_dir, 'reports')
        self._reports_dir = os.path.join(output_dir, 'reports')
        self._thresholds_file = os.path.join(profile_dir, 'thresholds.json')
        #: profiles 根目录（设备接入页在这里列/建档案）
        self.profiles_dir = os.path.dirname(os.path.normpath(profile_dir))
        self._output_dir = output_dir
        self._httpd: Optional[HTTPServer] = None

        # ---------- 受试件登记（P1 卡片① / P2 顶部同源） ----------
        # ★ 放 config/ 而不是 profile/：profile 是"机型档案"（可随产品版本走），
        #   登记是"这一件受试件是谁"的现场数据，混进档案会被覆盖/误提交。
        # ★★ 2026-10-08：登记**按档案隔离** —— 受试件是这台设备上的这一件，
        #   换设备（电池 → 液压泵）后旧登记**不适用**（需求方实测：切到 标准试验台 后
        #   卡上仍显示 通用台架 的电池终止电压 5.0 V）。
        self.batteries = BatteryRegistry(
            os.path.join(config_dir, 'battery_sessions.json'),
            profile=os.path.basename(os.path.normpath(profile_dir)))
        # 终止电压来源：构型 → 电压的映射由 profile 阈值文件声明，框架不硬编码。
        self.sup.stop_voltage_provider = self._stop_voltage_for_channel

        # ---------- 标定台账（WP1，对标 标准试验台 Calibration） ----------
        # ★ 台账落 config/calibration/（与受试件登记同级：现场数据，不进档案）；
        #   到期检查周期/临近窗口/有效期月数读 profile 的 calibration 段（R4）。
        # ★ 档案段里的 _note/_provenance 等下划线键会被 _load_calibration_cfg 过滤。
        self._cal_cfg = self._load_calibration_cfg()
        self.cal = CalibrationLedger(
            os.path.join(config_dir, 'calibration'),
            profile=os.path.basename(os.path.normpath(profile_dir)),
            cfg=self._cal_cfg)
        # ★ 2026-11-09 独立终审 F6：原为纯内存 dict ⇒ 重启后 GET ledger 的
        #   acked 与 ack.log 落盘流水分叉。现从台账侧旁路表 ack_map.json
        #   重建（ack.log 行是 标准试验台 同形三列、无目标列，格式已被
        #   e2e S1-16 钉死不可变；旁路表即等价读取函数，同目标取最新一条）。
        self._cal_ack: dict = dict(self.cal.read_ack_map())   # cal_id/通道名 → {'by','at'}
        self._cal_daemon: Optional[threading.Thread] = None
        self._cal_daemon_stop: Optional[threading.Event] = None

        # ---------- 件号↔工序映射（WP5，对标 标准试验台 PartNum 表） ----------
        # ★ 映射表是**档案内容**（profiles/<id>/part_numbers.json，设备差异走档案 R4）；
        #   **绑定**是现场数据（哪件受试件现在占着哪个工位），落 config/，按档案隔离。
        self._part_book_path = os.path.join(profile_dir, 'part_numbers.json')
        self._part_book: list = self._load_part_book()
        self._part_bindings: dict = {}
        self._part_bindings_path = os.path.join(config_dir, 'part_bindings.json')
        self._load_part_bindings()
        #: 开工墙钟时刻 {ch: 'YYYY-MM-DD HH:MM:SS'} —— 报告登记的 started_at 以此为准
        #   （报告文件名戳是"生成时刻"不是"开工时刻"，两者不能混：对账要以开工为准）。
        self._run_started_at: dict = {}
        # 报告登记簿（WP5，对标 标准试验台 WordReportList 5 列）：logs/reports/registry.jsonl
        self._reports_registry_path = os.path.join(output_dir, 'reports', 'registry.jsonl')

        # ---------- 审计与鉴权（照 通用台架：每个改变系统状态的动作都要留痕） ----------
        # 审计落 logs/audit/audit.jsonl（append-only + 链式校验），不混进运行 CSV 列表
        self.audit = AuditLog(os.path.join(output_dir, 'audit', 'audit.jsonl'))
        self._users_file = os.path.join(config_dir, 'users.json')
        #: profile 可选覆盖动作→角色矩阵（换站点换组织，不改 framework）
        _prof_perms = None
        _prof_p = os.path.join(profile_dir, 'profile.json')
        if os.path.isfile(_prof_p):
            try:
                with io.open(_prof_p, encoding='utf-8') as f:
                    _prof_perms = (json.load(f).get('auth') or {}).get('permissions')
            except Exception:                                # noqa: BLE001
                _prof_perms = None
        self.auth = Auth(self._users_file, audit=self.audit, permissions=_prof_perms)
        #: 首启生成的初始口令（只用于打印/落提示文件，用完即弃）
        #: `admin_password` 给了就用它（首次配置/自动化验证）；仍强制首登改密。
        #: ★ docs/14 分发包守卫：分发版（dist.json 存在）users.json 由厂商打包预置，
        #:   **禁止自动 seed admin**（纵深防御 —— main 入口已对空库拒启，这里是第二道）。
        _dist_root = os.path.dirname(os.path.abspath(self.config_dir))
        if pkg_guard.is_distribution(_dist_root):
            self.initial_password = None
        else:
            self.initial_password = self.auth.ensure_seed(password=admin_password)
        if self.initial_password:
            self._drop_initial_pwd_note()

    # ---------- 首启口令的交付 ----------
    def _drop_initial_pwd_note(self):
        """把初始口令写到 `config/INITIAL_PASSWORD.txt` 并打印。

        ★ 为什么允许落文件（而不是只打印）：现场装机的人看不到服务控制台，
          而这台机器必须有人能第一次登进去。通用台架 的做法也是"在旁边落一个说明文件"。
        ★ 为什么要自动删：首登改密成功后立刻删掉，口令不在盘上过夜。
        ★ 文件内容自带醒目说明，避免被人当成配置留下的默认口令。
        """
        path = os.path.join(self.config_dir, 'INITIAL_PASSWORD.txt')
        try:
            os.makedirs(self.config_dir, exist_ok=True)
            with io.open(path, 'w', encoding='utf-8') as f:
                f.write(
                    'BenchFlow ATE 首次启动临时口令\n'
                    '========================================\n'
                    '用户名：admin\n'
                    f'口令：  {self.initial_password}\n'
                    '----------------------------------------\n'
                    '★ 这是**一次性**口令：请立即登录并修改，改完本文件会被自动删除。\n'
                    '★ 本文件是明文口令，不要拷贝/外发；确认已改密后可手工删除。\n')
        except Exception:                                    # noqa: BLE001
            pass
        self._initial_pwd_path = path

    def _clear_initial_pwd_note(self):
        """首登改密成功 ⇒ 立刻删掉盘上的初始口令文件。

        ★ 必须在**发响应之前**调用：客户端收到 200 就会继续往下走（含测试断言），
          若删除放在响应之后，会出现"客户端看到 200 但文件还在"的竞态
          （实测踩到：断言稳定失败，而服务端日志显示删除其实成功了）。
        """
        p = getattr(self, '_initial_pwd_path', None) or \
            os.path.join(self.config_dir, 'INITIAL_PASSWORD.txt')
        try:
            if os.path.isfile(p):
                os.remove(p)
                self.audit.append(actor='system', action='INITIAL_PWD_FILE_CLEARED',
                                  target=p, result='OK',
                                  reason='管理员已完成首登改密')
        except Exception:                                    # noqa: BLE001
            pass

    # ---------- 标定台账（WP1）辅助 ----------

    def _load_calibration_cfg(self) -> dict:
        """读当前档案 profile.json 的 `calibration` 段（R4：设备差异走档案）。

        缺段/坏段 ⇒ 框架缺省值（fail-open 到缺省是安全的：缺省就是 标准试验台 口径）。
        只取三个数值键，`_note`/`_provenance` 等说明键自然被丢弃。
        """
        out = dict(DEFAULT_CAL_CFG)
        pj = os.path.join(self.profile_dir, 'profile.json')
        if os.path.isfile(pj):
            try:
                with io.open(pj, encoding='utf-8') as f:
                    sec = (json.load(f) or {}).get('calibration') or {}
                for k in ('warn_period_min', 'due_lead_days', 'due_months'):
                    v = sec.get(k)
                    if isinstance(v, (int, float)) and not isinstance(v, bool) \
                            and float(v) > 0:
                        out[k] = int(v)
            except (json.JSONDecodeError, OSError):
                pass   # 坏档案段 = 没写档案段，用缺省（校验层另有职责报档案错）
        return out

    # ---------- 件号↔工序映射（WP5）辅助 ----------

    def _load_part_book(self) -> list:
        """读档案的件号映射表（缺文件 = 空表，界面如实显示"未配置件号"）。"""
        if not os.path.isfile(self._part_book_path):
            return []
        try:
            with io.open(self._part_book_path, encoding='utf-8') as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            print(f'[WARN] 件号映射表 {self._part_book_path} 读取失败，按空表处理')
            return []
        if not isinstance(data, list):
            return []
        out = []
        for e in data:
            if not isinstance(e, dict):
                continue
            pn = str(e.get('part_number') or '').strip()
            pid = str(e.get('procedure_id') or '').strip()
            if not pn or not pid:
                continue   # 缺关键字段的行 = 不成立的映射，跳过而不是猜
            out.append({'part_number': pn, 'procedure_id': pid,
                        'description': str(e.get('description') or '')})
        return out

    def _load_part_bindings(self) -> dict:
        """件号绑定（现场数据，按档案隔离：文件名内嵌档案名）。"""
        self._part_bindings_path = os.path.join(
            self.config_dir,
            f'part_bindings_{os.path.basename(os.path.normpath(self.profile_dir))}.json')
        if not os.path.isfile(self._part_bindings_path):
            self._part_bindings = {}
            return
        try:
            with io.open(self._part_bindings_path, encoding='utf-8') as f:
                data = json.load(f)
            self._part_bindings = data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            print(f'[WARN] 件号绑定 {self._part_bindings_path} 读取失败，按空表处理')
            self._part_bindings = {}

    def _save_part_bindings(self):
        tmp = self._part_bindings_path + '.tmp'
        try:
            os.makedirs(self.config_dir, exist_ok=True)
            with io.open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self._part_bindings, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._part_bindings_path)
        except OSError as e:
            print(f'[WARN] 件号绑定写入失败：{e}')

    def _resolve_part_number(self, part: str):
        """件号 → 映射行（大小写不敏感精确匹配）。未知件号返回 None（fail-closed）。"""
        want = str(part or '').strip().lower()
        if not want:
            return None
        for e in self._part_book:
            if e['part_number'].lower() == want:
                return e
        return None

    def _find_procedure(self, procedure_id: str):
        """在档案 procedures/ 目录里找 procedure_id → (json 路径, 下标)；找不到 None。"""
        if not os.path.isdir(self._procedures_dir):
            return None
        for fn in sorted(os.listdir(self._procedures_dir)):
            if not fn.endswith('.json'):
                continue
            fp = os.path.join(self._procedures_dir, fn)
            try:
                with io.open(fp, encoding='utf-8') as f:
                    procs = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(procs, list):
                continue
            for i, p in enumerate(procs):
                if isinstance(p, dict) \
                        and (p.get('meta') or {}).get('procedure_id') == procedure_id:
                    return (fp, i)
        return None

    # ---------- 报告登记簿（WP5，对标 标准试验台 WordReportList 5 列） ----------

    def _record_report(self, kind: str, report_file: str, *, procedure_id: str = '',
                       doc_number: str = '', doc_rev: str = '',
                       part_number: str = '', started_at: str = '',
                       verdict: str = ''):
        """每生成一份报告就追加一行 `logs/reports/registry.jsonl`。

        ★ 为什么要登记簿：标准试验台 的 WordReportList 让"哪份报告、哪次运行、
          哪份文件、什么结论"事后能一一对上；没有它，reports/ 里几十份 HTML
          与运行记录**无法对账**（WordReportList 5 列：IDReport|AgendaPath|
          IDSched|IDPartNum|WordReport 的 通用台架 同构版）。
        ★ 失败不阻断报告生成（登记簿坏了不该让报告出不来），但**必须可见**。
        """
        row = {'report_file': report_file, 'kind': kind,
               'procedure_id': procedure_id, 'doc_number': doc_number,
               'doc_rev': doc_rev, 'part_number': part_number,
               'started_at': started_at, 'verdict': verdict,
               'generated_at': datetime.datetime.now().isoformat(timespec='seconds')}
        try:
            os.makedirs(os.path.dirname(self._reports_registry_path), exist_ok=True)
            with io.open(self._reports_registry_path, 'a', encoding='utf-8') as f:
                f.write(json.dumps(row, ensure_ascii=False) + '\n')
        except OSError as e:
            print(f'[WARN] 报告登记簿写入失败（报告本身已生成）：{e}')

    # ---------- 提交式生效（WP1）：标定结果立即刷进运行中执行器 ----------

    def _apply_channel_cal_fields(self, channel_name: str, updates: dict, actor: str):
        """把标定字段写回 channels.csv（只动该通道的行）并**立即刷新内存**。

        :param updates: {CSV 列名: 值} —— **只在字典里出现的列**会被改写
          （没出现的列保持原值：as_found 处置没给仪表信息时，**不许**把已有的
          身份列清成空）。
        ★ 提交式生效（与 标准试验台 的关键差异）：标准试验台 的校准结果要"退出模块"
          才生效；这里写盘与内存刷新是**同一个动作的两步** —— 若只写盘不刷新，
          正在跑的判定用的还是旧容差，"改了但没生效"比不改更危险
          （操作员以为新容差在管，实际旧值在管）。
          ★ 2026-11-09 独立终审 F4：内存刷新失败（如 channels.csv 回读异常）
          **不再静默吞掉**（原 except 分支 fresh={} ⇒ CSV 已新容差、执行器旧
          容差、无日志、commit 仍 200）——记 warning 日志并抛 ValueError，
          端点转 409 显式上报（与既有 409 分支同口径），提示重启服务。
        ★ 快照在 `_write_channels_to` 内部做（本模块由来即"阈值被覆盖无备份"事故）。
        ★ 行身份 = 通道名（同一通道名 M4/M8 各一行，两行都盖）。
        """
        rows = self._read_channels()
        hit = 0
        for r in rows:
            if r.get('通道名') == channel_name:
                for col, v in updates.items():
                    r[col] = '' if v is None else str(v)
                hit += 1
        if not hit:
            raise ValueError(f'通道 {channel_name} 不在通道表里，拒绝回写')
        self._write_channels(rows, actor)
        # ---- 内存刷新：judge 判定读的是执行器手里的 Channel 对象 ----
        from framework.channel import load_channels
        try:
            fresh = load_channels(self._channels_csv)
        except Exception as e:                                  # noqa: BLE001
            # ★ 2026-11-09 独立终审 F4：写盘已成功（CSV 是新容差），内存回读
            #   失败 ⇒ "CSV 已新容差、执行器旧容差"的静默分叉。不再吞掉：
            #   记 warning 留痕 + 抛 ValueError 让端点转 409 显式上报。
            print(f'[CAL] 通道表内存刷新失败（CSV 已回写，运行中执行器仍在用'
                  f'旧容差，需重启服务）：{e}')
            raise ValueError(
                f'通道表内存刷新失败：{e} —— 台账与 CSV 已落账，请重启服务使新容差生效')
        new_ch = fresh.get(channel_name)
        for ex in self.sup._executors.values():
            live = ex.channels
            if channel_name in live and new_ch is not None:
                cur = live[channel_name]
                cur.tol_type = new_ch.tol_type
                cur.tol_value = new_ch.tol_value
                cur.cal_days = new_ch.cal_days
                cur.serial_num = new_ch.serial_num
                cur.model_num = new_ch.model_num
                cur.manufacturer = new_ch.manufacturer
        return hit

    # ---------- 到期检查守护（WP1：开机查一次 + 每 warn_period_min 一次） ----------

    def _cal_daemon_loop(self):
        stop = self._cal_daemon_stop
        interval = max(1, int(getattr(self.cal, 'warn_period_min', 60))) * 60
        while not stop.wait(interval):
            try:
                self.cal.refresh_due()
            except Exception as e:                           # noqa: BLE001
                print(f'[CAL-DUE] 到期检查异常（下轮重试）：{e}')

    # ---------- 历史记录文件回放（WP3） ----------

    def _list_trend_files(self, ch, limit: int = 200):
        """logs/ 下 CH*.csv 清单（ch=None ⇒ 全部；ch=N ⇒ 仅 CH{n}_*）。

        ★ 按 mtime **从新到旧**排序、截断 `limit` 条（M8 CH0 在档 1368 个文件，
          前端 select 不能全量拉）。
        ★ 每项附 `duration_s`（末行 ts − 首行 ts，秒；读不到 = 0）：只读
          3 行表头 + 8KB 尾块，O(1) I/O/文件，1368 文件也可承受。
        """
        files = []
        if os.path.isdir(self._output_dir):
            for fn in os.listdir(self._output_dir):
                if not fn.startswith('CH') or not re.search(r'\.csv(\.\d+)?$', fn):
                    continue
                if ch is not None and not fn.startswith(f'CH{ch}_'):
                    continue
                p = os.path.join(self._output_dir, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                files.append({'file': fn, 'size': st.st_size, 'mtime': st.st_mtime,
                              'duration_s': _csv_duration_s(p)})
        files.sort(key=lambda x: (x['mtime'], x['file']), reverse=True)
        return {'files': files[:max(0, limit)]}

    def _trend_file_series(self, ch: int, fname: str, t_from=None, t_to=None) -> dict:
        """解析 logs/ 下的 CH* 记录 CSV → 该通道列组的时间序列。

        ★ 格式实证（logs/CH3_std-charge_*.csv，4.9 万行/14h 实测）：
          第 1 行人看表头（`AI CH3 CELL VOLT` 带空格），**第 2 行机器表头**
          （canonical 名，与内存 trend 同源）⇒ 解析用第 2 行。
        ★ 文件含**本站全部通道**的列（CH3 文件也有 CH0-2 的列）⇒
          用 `ch` 选 `_CH{ch}_` 列组，**不按 channel_id 过滤行**。
        ★ 时间戳是本地墙钟（`2026-10-06 23:43:28.379`）⇒ 本地解析为 epoch，
          与内存 trend 的 `time.time()` 同基准 —— 实时曲线与回放才能对齐同一时间轴。
        ★ 返回点形与内存 trend 一致 `{t, v:{短键:值}}`（P9 前端 `p.v[key]` 直读，
          短键口径同 `_push_trend`：通道名第 2 个下划线后）。
        ★ >10000 点 ⇒ 等距抽稀到 ≤10000（前端 P9 同款抽稀口径），响应带 `downsampled`。
        :raises ValueError: 文件名/路径/列组/时间窗任一不合法（路由层转 400）。
        """
        try:
            if re.match(r'^CH\d+_[A-Za-z0-9_.-]+\.csv\.\d+$', str(fname or '')) and '..' not in str(fname):
                root_real = os.path.realpath(self._output_dir)
                cand = os.path.realpath(os.path.join(root_real, fname))
                if os.path.dirname(cand) != root_real:
                    raise ValueError('路径越界')
                fpath = cand
            else:
                fpath = confined_file(self._output_dir, fname, '.csv')
        except ValueError as e:
            raise ValueError(f'文件名无效：{e}') from e
        if not os.path.isfile(fpath):
            raise ValueError(f'文件不存在：{fname}')
        if not fname.startswith(f'CH{ch}_'):
            raise ValueError(f'文件 {fname} 不属于通道 CH{ch}（列组选择与文件不匹配）')
        try:
            with io.open(fpath, 'r', encoding='utf-8-sig', newline='') as f:
                lines = f.read().splitlines()
        except (OSError, UnicodeDecodeError) as e:
            raise ValueError(f'文件读取失败：{e}') from e
        if len(lines) < 3:
            raise ValueError('记录文件少于 1 行数据，无可回放')
        header = [c.strip() for c in lines[1].split(',')]
        _meta_cols = {'timestamp', 'channel_id', 'procedure_id', 'paragraph_num',
                      'test_point_id', 'step_order', 'result'}
        has_own_ai = any(
            (name.startswith(f'AI_CH{ch}_') or name.startswith(f'CE_CH{ch}_'))
            for name in header
        )
        if has_own_ai:
            cols = [(i, name.split('_', 2)[-1]) for i, name in enumerate(header)
                    if f'_CH{ch}_' in name and not name.startswith('_')]
        else:
            # 单工位跨通道号设备（如 标准试验台：工位 0 含 AI_CH9/19/32…，无 AI_CH0_*）取全部数据列
            cols = [(i, (name.split('_', 2)[-1] if name.count('_') >= 2 else name))
                    for i, name in enumerate(header)
                    if name and not name.startswith('_')
                    and name.split('<', 1)[0].lower() not in _meta_cols]
        if not cols:
            raise ValueError(f'文件里没有通道 CH{ch} 的数据列')
        t_lo = _ts_local_to_epoch(t_from) if t_from else None
        t_hi = _ts_local_to_epoch(t_to) if t_to else None
        points = []
        for ln in lines[2:]:
            if not ln.strip():
                continue
            cells = ln.split(',')
            try:
                t = _ts_local_to_epoch(cells[0])
            except (ValueError, IndexError):
                continue   # 坏时间戳行跳过（整文件不废：记录是逐拍追加的，尾部半行属常态）
            if t_lo is not None and t < t_lo:
                continue
            if t_hi is not None and t > t_hi:
                continue
            v = {}
            for i, key in cols:
                if i >= len(cells):
                    break
                try:
                    v[key] = round(float(cells[i].strip()), 4)
                except ValueError:
                    pass
            if v:
                points.append({'t': round(t, 3), 'v': v})
        downsampled = False
        if len(points) > 10000:
            stride = (len(points) + 9999) // 10000
            points = points[::stride]
            downsampled = True
        return {'channel': ch, 'file': fname, 'points': points,
                'count': len(points), 'downsampled': downsampled}

    # ---------- 报告 ----------
    @staticmethod
    def cal_equipment_warning(due: str) -> str:
        """标准器已过期 → 返回提示文本（空串 = 未过期或日期不可解析）。

        ★ 不阻断录入，但必须让操作员看到：用超期标准器测出的数据
          不能作为"合格"判定依据，事后看报告时这是唯一的线索。
        """
        if not due:
            return ''
        try:
            d = datetime.datetime.strptime(due, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return ''
        today = datetime.date.today()
        if d < today:
            return f'标准器已于 {due} 到期（已超期 {(today - d).days} 天），该测量结果不应作为合格判定依据'
        if (d - today).days <= 30:
            return f'标准器将于 {due} 到期（剩余 {(d - today).days} 天），请留意'
        return ''

    def generate_cal_report(self, payload: dict) -> Optional[str]:
        """生成校准报告 HTML。payload: {channel, points, operator, cal_equipment_id, cal_equipment_due}

        ★ 计量可追溯闸门（验收标准 8「计量可追溯」）：
          校准报告必须能回答"用哪台标准器、它当时在不在有效期内"。
          缺这两项的记录在计量体系里是**不可追溯**的 —— 所以直接拒绝生成，
          而不是产出一份"格式完整、实际无据可查"的报告（那比没有更危险）。
        """
        eq = (payload.get('cal_equipment_id') or '').strip()
        due = (payload.get('cal_equipment_due') or '').strip()
        if not eq:
            raise ValueError('缺少标准器编号：没有它这份校准记录不可追溯，拒绝生成报告')
        if not due:
            raise ValueError('缺少标准器到期日：无法证明测量时标准器在有效期内，拒绝生成报告')
        if not re.match(r'^\d{4}-\d{2}-\d{2}$', due):
            raise ValueError(f'标准器到期日格式应为 YYYY-MM-DD，收到 {due!r}')
        if not payload.get('points'):
            raise ValueError('没有标定点数据，拒绝生成报告')

        # ★ 规范化标定点：模板是 `p.stimulus` / `p.as_found` 这样**直接取键**的写法，
        #   缺键会抛 Jinja UndefinedError，整份报告 500。UI 目前总会带全 5 个字段，
        #   但接口不能把"调用方永远带全字段"当契约 —— 缺的字段该渲染成"—"。
        norm = []
        for p in payload['points']:
            if not isinstance(p, dict):
                raise ValueError(f'标定点必须是对象，收到 {type(p).__name__}')
            norm.append({k: p.get(k) for k in
                         ('stimulus', 'measured', 'as_found', 'deviation', 'passed')})
        if not any(p['measured'] is not None for p in norm):
            raise ValueError('所有标定点都缺实测值，报告将无有效数据，拒绝生成')

        from framework.channel import load_channels_for_machine
        chs = load_channels_for_machine(self._channels_csv, self.machine_id)
        ch = chs.get(payload.get('channel', ''))
        if not ch:
            return None
        from framework.recorder import Reporter
        rp = Reporter(self._reports_tpl)
        chd = {'name': ch.name, 'description': ch.description, 'unit': ch.unit,
               'low_range': ch.low_range, 'high_range': ch.high_range,
               'model_num': ch.model_num, 'serial_num': ch.serial_num,
               'manufacturer': ch.manufacturer,
               'tol_type': ch.tol_type, 'tol_value': ch.tol_value,
               'cal_days': ch.cal_days}
        ts = time.strftime('%Y%m%d_%H%M%S')
        fname = f'CAL_{ch.name}_{ts}.html'
        out = os.path.join(self._reports_dir, fname)
        rp.generate_cal_report(chd, norm,
                               operator=payload.get('operator', ''),
                               cal_equipment_id=eq,
                               cal_equipment_due=due,
                               output_path=out)
        # ★ WP5 报告登记簿：每份报告一行，reports/ 与运行记录从此能对账。
        #   标定不是"跑工序"，procedure 三列留空是**事实**（没有就不填，不编）。
        _passed = [p['passed'] for p in norm if p['passed'] is not None]
        _verdict = ('PASS' if _passed and all(_passed)
                    else 'FAIL' if any(v is False for v in _passed)
                    else 'UNKNOWN')
        self._record_report('cal', fname,
                            part_number='', started_at='', verdict=_verdict)
        return fname

    def generate_test_report(self, channel_index: int) -> Optional[str]:
        """用某个通道的判定结果生成测试报告 HTML。"""
        ex = self.sup._executors.get(channel_index)
        if not ex or not ex._procedure:
            return None
        rep = ex._judge_report
        if not rep.items:
            return None
        from framework.recorder import Reporter
        rp = Reporter(self._reports_tpl)
        proc = {
            'meta': {'procedure_id': ex._procedure.procedure_id,
                     'description': ex._procedure.description,
                     'doc_number': ex._procedure.doc_number,
                     'doc_rev': ex._procedure.doc_rev,
                     'equipment': ex._procedure.equipment},
            'mode': ex._procedure.mode,
        }
        ts = time.strftime('%Y%m%d_%H%M%S')
        fname = f'CH{channel_index}_{ex._procedure.procedure_id}_{ts}.html'
        out = os.path.join(self._reports_dir, fname)
        # ★★ 2026-10-08（照 标准试验台 §3.4）：报告里补上"**测试点实测值**"表 ——
        #   需求方口径是"用于测试时候保存测试数据"，而在此之前抓取值**只进了屏幕**，
        #   报告/CSV 里仍然只有逐拍记录 ⇒ 关掉页面就查不到"这一步当时抓到多少"。
        #   ★ 没抓到值的测试点也照样列出来（缺值本身就是要看的信息）。
        cap_rows = ex.capture_report_rows() if hasattr(ex, 'capture_report_rows') else []
        # ★★ 2026-10-08（需求方口径）：报告里"参数"一栏显示**人看名**，不显示通道名。
        #   ★ 用**已建立好的**短名（通道描述去掉 `CH{n}`，口径同 P1 读数格），
        #     **不另造词**；契约通道名仍在（副标识 + 列标题），可追溯。
        #   ★ 为什么在这里补而不是改 JudgeReport：`_judge_report` 存的是**判定台账**
        #     （只认契约通道名，那是判定依据的身份）；显示名属于**呈现层**的事，
        #     不该把呈现信息写进台账 —— 分层不乱。
        _items = []
        for _it in rep.items:
            _d = dict(_it)
            _ch = ex.channels.get(_it.get('channel') or '')
            _d['label'] = _ch.short_label if _ch is not None else (_it.get('channel') or '')
            _d['desc'] = _ch.description if _ch is not None else ''
            _items.append(_d)
        _rcells = (ex._calc.report_cells if getattr(ex, '_calc', None) is not None else {})
        rp.generate_test_report(proc, _items, out, capture_rows=cap_rows,
                                report_cells=_rcells)
        # ★ WP5 报告登记簿：5 列口径 = 报告文件/工序/文件号/件号/结论
        #   started_at 取**开工墙钟**（_run_started_at，API 开工时记下）；
        #   外部开工/重启前开工 ⇒ 空串（未知就是未知，不拿生成时刻冒充开工时刻）。
        self._record_report(
            'test', fname,
            procedure_id=ex._procedure.procedure_id or '',
            doc_number=ex._procedure.doc_number or '',
            doc_rev=ex._procedure.doc_rev or '',
            part_number=(self._part_bindings.get(str(channel_index)) or {}).get('part_number', ''),
            started_at=self._run_started_at.get(channel_index, ''),
            verdict=getattr(rep, 'overall', ''))
        return fname

    # ---------- 受试件登记（P1/P2 同源） ----------
    def thresholds_cfg(self) -> dict:
        """读 profile 阈值文件（读不到就给空 dict，不猜值）。"""
        if not os.path.isfile(self._thresholds_file):
            return {}
        try:
            with io.open(self._thresholds_file, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:                                     # noqa: BLE001
            return {}

    def battery_options(self) -> dict:
        """构型清单与"构型 → 终止电压"映射：全部来自 profile 声明。"""
        cmm = self.thresholds_cfg().get('cmm_limits') or {}
        return {
            'amdt_options': amdt_options(cmm),
            'stop_v_by_amdt': dict(cmm.get('discharge_stop_v_by_amdt') or {}),
            'default_amdt': str(cmm.get('amdt') or ''),
            'default_stop_v': cmm.get('discharge_stop_v'),
        }

    def _stop_voltage_for_channel(self, ch):
        """Supervisor 的终止电压来源：本工位登记构型 → 电压。未登记给 None。"""
        rec = self.batteries.get(ch)
        if not rec:
            return None
        stop_v = rec.get('stop_v')
        if stop_v is not None:
            return stop_v
        cmm = self.thresholds_cfg().get('cmm_limits') or {}
        return resolve_stop_voltage(cmm, rec.get('amdt'))

    def list_reports(self) -> list:
        out = []
        if os.path.isdir(self._reports_dir):
            for f in sorted(os.listdir(self._reports_dir), reverse=True):
                if f.endswith('.html'):
                    p = os.path.join(self._reports_dir, f)
                    out.append({'file': f, 'size': os.path.getsize(p),
                                'mtime': os.path.getmtime(p),
                                'kind': 'CAL' if f.startswith('CAL_') else 'TEST'})
        return out

    # ---------- 通道表读写 ----------
    def _read_channels(self) -> list[dict]:
        if not os.path.isfile(self._channels_csv):
            return []
        with io.open(self._channels_csv, encoding='utf-8-sig') as f:
            return list(csv.DictReader(f))

    def _write_channels(self, rows: list[dict], actor: str = ''):
        """写回**运行档案**的通道表（等价于 _write_channels_to(self._channels_csv)）。

        ★ 2026-10-08：ctor 透传下去做**修改痕迹盖章**（见 _write_channels_to）。
        """
        self._write_channels_to(self._channels_csv, rows, actor)

    # ---------- 通道表读写（指定档案）：设备接入用 ----------
    def channels_csv_of(self, profile_name: str) -> str:
        """指定档案的通道表路径（严格限制在 profiles 目录内）。"""
        safe = profile_tools.validate_name(profile_name)
        root = os.path.realpath(self.profiles_dir)
        target = os.path.realpath(os.path.join(root, safe, 'channels.csv'))
        if os.path.dirname(target) != os.path.join(root, safe):
            raise ValueError('通道表路径越界')
        return target

    def read_channels_of(self, profile_name: str) -> list:
        path = self.channels_csv_of(profile_name)
        if not os.path.isfile(path):
            return []
        with io.open(path, encoding='utf-8-sig') as f:
            return list(csv.DictReader(f))

    def channel_columns_of(self, profile_name: str) -> list:
        """表头列（供界面动态渲染，**不在前端写死列名**）。"""
        path = self.channels_csv_of(profile_name)
        if not os.path.isfile(path):
            return []
        with io.open(path, encoding='utf-8-sig') as f:
            return next(csv.reader(f), [])

    def write_channels_of(self, profile_name: str, rows: list, actor: str = ''):
        path = self.channels_csv_of(profile_name)
        # ★ 档案不存在/没有通道表时要干净报错：直接写会 FileNotFoundError 抛穿成 500，
        #   前端只看到"内部错误"，不知道是自己选错了档案。
        if not os.path.isfile(path):
            raise ValueError(f'档案 {profile_name} 没有通道表（先建档案或先复制范例）')
        self._write_channels_to(path, rows, actor)

    def _write_channels_to(self, path: str, rows: list[dict], actor: str = ''):
        """写回指定通道表。★ 两道校验，与 _write_procedure 对齐。

        为什么必须校验（实测教训）：
          - 前端若把 `channels` 传成字符串，`r.get(...)` 直接 AttributeError，
            异常抛穿 BaseHTTPRequestHandler ⇒ **连接被断**，前端只看到"网络错误"，
            根本不知道是载荷类型错。必须在这里挡住，换成 400 + 明确原因。
          - 空表一律拒绝：通道表是 349/68 行的硬件映射真源，被写成空表等于
            整台设备失去通道定义，且 CSV 没有版本控制可回滚。

        ★★ 2026-10-08 新增（**落实 R6 / 对标 标准试验台 缺陷 D49**）：**修改痕迹盖章**。
          ★ 缺陷形态（标准试验台 的实证）：它的通道配置**没有任何修改痕迹字段**
            （`.hdwr` 三段全无 `ModifiedDate`/`ModifiedUser`，而同一台设备的
            Agenda 库**有** `PLModifiedDate`/`PLModifiedUser`）⇒
            **无法追溯"谁何时改了哪条通道"**。
          ★ 我们这边原本同病：`channels.csv` 26 列里没有任何时间/人字段。
          ★ 处置：表头若含 `修改时间`/`修改人` 两列，则**只给"真的变了"的行**盖章
            （与磁盘上的旧行逐字段比对；新行也算变了）。
            ⇒ 不改的行**保持原值**（不会把"没动过"写成"刚改过"），
              没改过的历史行**留空**（未知就是未知，不编一个时间）。
        """
        if rows is None:
            raise ValueError('通道数据为空（null），拒绝写入')
        if not isinstance(rows, list):
            raise ValueError(
                f'通道数据必须是数组，收到 {type(rows).__name__}；'
                f'正确形态：[{{"通道名": "...", ...}}, ...]')
        bad = [i for i, r in enumerate(rows) if not isinstance(r, dict)]
        if bad:
            raise ValueError(
                f'第 {bad[:5]} 行不是对象（收到 {type(rows[bad[0]]).__name__}），拒绝写入')
        if not rows:
            # 允许留空表吗？不允许 —— 见上面 docstring
            raise ValueError('拒绝把通道表写成空表（会丢失全部通道定义）')
        # 保留原表头顺序
        with io.open(path, encoding='utf-8-sig') as f:
            header = next(csv.reader(f))
        # ---- 修改痕迹盖章（只盖"真的变了"的行）----
        _TRACE = ('修改时间', '修改人')
        if any(k in header for k in _TRACE):
            try:
                with io.open(path, encoding='utf-8-sig') as f:
                    old = {str(r.get('通道名') or ''): r for r in csv.DictReader(f)}
            except Exception:                                 # noqa: BLE001
                old = {}
            _now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            for r in rows:
                nm = str(r.get('通道名') or '')
                prev = old.get(nm)
                if prev is None:
                    changed = True                            # 新行
                else:
                    changed = any(
                        str(r.get(k, '') or '') != str(prev.get(k, '') or '')
                        for k in header if k not in _TRACE)
                if changed:
                    if '修改时间' in header:
                        r['修改时间'] = _now
                    if '修改人' in header:
                        r['修改人'] = actor or '（未记录）'
        # ★★ 写**之前**先留快照（本模块的由来：阈值文件曾被覆盖且无备份）
        backup_tools.snapshot(path, reason='channels')
        tmp = path + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8', newline='') as f:
            w = csv.DictWriter(f, fieldnames=header, extrasaction='ignore')
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, '') for k in header})
        os.replace(tmp, path)

    # ---------- 工序读写 ----------
    def _read_procedure(self, fname: str, index: int) -> Optional[dict]:
        p = confined_file(self._procedures_dir, fname, '.json')
        if not os.path.isfile(p):
            return None
        with io.open(p, encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, list):
            return d[index] if 0 <= index < len(d) else None
        return d

    def _write_procedure(self, fname: str, index: int, data: dict):
        """写回工序。★ 必须校验 data 是 dict —— 传数组进去会把文件写成嵌套数组。

        （实测教训：一次误把整个工序数组当单条写回 index=2，文件被写坏成
          {"0":{...},"1":{...},"2":[{...},{...},{...}]}，随后 load_procedures 崩溃。）
        """
        if not isinstance(data, dict):
            raise ValueError(
                f'_write_procedure 只接受 dict，收到 {type(data).__name__}；'
                f'传数组会破坏文件结构')
        if not data.get('meta') and 'paragraphs' not in data:
            raise ValueError('工序缺少 meta 与 paragraphs，拒绝写入（疑似数据不全）')
        p = confined_file(self._procedures_dir, fname, '.json')
        if os.path.isfile(p):
            with io.open(p, encoding='utf-8') as f:
                orig = json.load(f)
            if isinstance(orig, list):
                if 0 <= index < len(orig):
                    orig[index] = data
                else:
                    orig.append(data)
                out = orig
            else:
                out = data
        else:
            out = [data]
        # ★ 写盘前自检：结果必须是 {array of dict} 或 {dict}
        if isinstance(out, list):
            bad = [i for i, x in enumerate(out) if not isinstance(x, dict)]
            if bad:
                raise ValueError(f'写入自检失败：索引 {bad} 不是 dict，已中止（文件未改动）')
        tmp = p + '.tmp'
        # ★★ 写**之前**先留快照
        backup_tools.snapshot(p, reason='procedure')
        with io.open(tmp, 'w', encoding='utf-8') as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)

    # ---------- 服务器 ----------
    # ---------- 载入 → 校验 → 应用（P12「设备接入」用） ----------
    def reload_profile(self, name: str, machine_id: str = None) -> dict:
        """把**另一份档案**装载进这个正在运行的实例（载入 → 校验 → 应用）。

        ★★ 2026-10-08 接上这条链（需求方口径：「载入 profile → 校验 → 应用和 reload」）。
        ★ 原先的缺口：P12 的「标记为当前档案」只写 `config/active_profile`，
          而**全工程没有一处读它** —— 界面说"下次启动生效"，
          而 `src/main.py` 的默认值永远是 `demo-dc-bench`。
          ⇒ 界面在说一件**不成立**的事（"声明≠实现"的又一例），
            且发生在操作员**据此相信设备已经切过去**的位置上。
          现已两端都接上：启动器读标记（见 `src/main.py`），
          本方法提供**运行中不重启**就换档案的能力。
        ★ 边界（三条，都是 fail-closed）：
          ① **有通道在作业/暂停 ⇒ 拒绝**。换档案要拆掉全部执行器，
             正在合着继电器的设备上做这件事是安全事故。
          ② **档案校验不过 ⇒ 拒绝**（复用 `validate_profile`）。
          ③ 档案不存在 ⇒ 拒绝。
        ★ 成功时的动作：重建 `ChannelSupervisor`（新档案的通道表/阈值/计算/回路），
          并刷新所有由档案派生的路径（通道表/工序/报告模板/阈值）。
          **不重建** HTTP 服务、审计、鉴权 —— 那些与档案无关；
          重建它们会踢掉在线用户、丢失会话。
           ★★ 2026-10-08 更正：**受试件登记要跟着换档案**（原先这条注释写的是
             登记也与档案无关 —— **那是错的**）。登记是这台设备上的这一件受试件，
             换设备后旧登记**不适用**（需求方实测：切到 标准试验台 后卡上仍显示
             通用台架 的电池终止电压 5.0 V）。现由 self.batteries.set_profile() 换隔离域，
             **不删数据**（换回去还在）。
        ★ 为什么整份 `ChannelSupervisor` 重建而不是"就地改属性"：
          监督器在 `__init__` 里就把档案读成了 `num_channels`/`hardware`/
          `machine_resolved` 等一串状态，就地改极容易漏掉某一项
          ⇒ 表现为"换了一半"（通道数是新的、阈值还是旧的），
          而这种半新半旧**不会报错**。整体重建是唯一能保证一致的做法。
        """
        safe = profile_tools.validate_name(name)
        target = os.path.join(self.profiles_dir, safe)
        if not os.path.isdir(target):
            raise ValueError(f'档案 {safe} 不存在')

        # ① 作业中拒绝（先查，避免白拆）
        busy = []
        for ch, st in (self.sup.get_all_status() or {}).items():
            if st.get('state') in ('RUNNING', 'PAUSED'):
                busy.append(ch)
        if busy:
            raise ValueError(
                f'有 {len(busy)} 个工位正在作业/暂停（CH'
                + '、CH'.join(str(c) for c in busy[:5]) + '…），拒绝换档案。'
                f'请先停止全部工位 —— 换档案会拆掉全部执行器')

        # ② 校验（fail-closed：不通过的档案不许被应用）
        report = profile_tools.validate_profile(target)
        if not report['ok']:
            bad = '; '.join(c['id'] + ': ' + c['detail']
                            for c in report['checks'] if c['level'] == 'error' and not c['ok'])
            raise ValueError('档案校验未通过，拒绝应用 —— ' + bad)

        # ③ 定机型：没给就用档案的 default_machine
        mid = machine_id
        if not mid:
            try:
                with io.open(os.path.join(target, 'profile.json'), encoding='utf-8') as f:
                    mid = str((json.load(f) or {}).get('default_machine') or '') or None
            except Exception:                                 # noqa: BLE001
                mid = None
        mid = mid or self.machine_id

        # ④ 先**建新监督器**，成功了再拆旧的（2026-10-08 修，C9：可回滚）
        #   ★★ 改之前的顺序是"先拆旧的、再建新的" ⇒ 中间有个**无保护窗口**：
        #     新档案若在建监督器时抛异常（阈值文件在校验之后、建之前被改坏；
        #     磁盘满；profile.json 结构异常…），旧的那个**已经被 stop_all() 停了**
        #     ⇒ 实例处于"两个都没有"的状态，**所有工位都不可用，只能重启服务**。
        #   ★ 现在把顺序倒过来：**新建成功才拆旧的**。
        #     建失败 ⇒ 直接抛错返回，`self.sup` 仍是原来那个、旧的**根本没被动过**
        #     ⇒ 实例继续用旧档案跑，操作员只看到一条"换档案失败"，设备不中断。
        #   ★ 这是"回滚"最省事也最可靠的做法：**不需要undo，因为还没做任何改动**。
        new_sup = ChannelSupervisor(
            profile_dir=target, machine_id=mid,
            output_dir=self._output_dir, driver_type=self.driver_type,
            sim_auto_ack=self.sim_auto_ack)

        # ⑤ 新监督器已就绪 ⇒ 现在才拆旧的
        old_sup = self.sup
        try:
            old_sup.stop_all()
        except Exception:                                     # noqa: BLE001
            pass
        try:
            old_sup.stop_monitor()
        except Exception:                                     # noqa: BLE001
            pass

        # ⑥ 换路径 + 挂上新监督器（到这一步已经没有会失败的操做了）
        self.profile_dir = target
        self.machine_id = mid
        self.sup = new_sup
        self.sup.stop_voltage_provider = self._stop_voltage_for_channel
        # 派生路径一并刷新（漏一个就会出现"通道是新的、工序还是旧的"）
        self._procedures_dir = os.path.join(target, 'procedures')
        self._channels_csv = os.path.join(target, 'channels.csv')
        self._reports_tpl = os.path.join(target, 'reports')
        self._thresholds_file = os.path.join(target, 'thresholds.json')
        # WP1/WP5 派生状态跟着换档案（漏一个就是"通道表是新的、台账配置还是旧的"）：
        #   台账数据本身在 config/calibration/（与档案无关，**不重建数据**，
        #   只换配置段与档案侧的件号表）；件号绑定按档案隔离（换回 通用台架 还在）。
        self._cal_cfg = self._load_calibration_cfg()
        self.cal.warn_period_min = max(1, self._cal_cfg.get('warn_period_min',
                                                            self.cal.warn_period_min))
        self.cal.due_lead_days = self._cal_cfg.get('due_lead_days', self.cal.due_lead_days)
        self.cal.due_months = self._cal_cfg.get('due_months', self.cal.due_months)
        self._part_book_path = os.path.join(target, 'part_numbers.json')
        self._part_book = self._load_part_book()
        self._load_part_bindings()
        # ★★ 2026-10-08 新增（需求方实测：切到 标准试验台 后卡上仍显示 通用台架 的电池终止电压）：
        #   **受试件登记也要跟着换档案** —— 它**不是**"与档案无关"的东西：
        #   登记是"**这台设备上的这一件受试件**"（序列号/构型/终止电压），
        #   换设备（电池 → 液压泵）后旧登记**不适用**。
        #   ★ 只换"认哪一批"（`set_profile`），**不删数据** ——
        #     换回 通用台架 时那两条登记还在。
        #   ★ 本行原先**漏了**（上面注释还写着"不重建登记 —— 那些与档案无关"），
        #     于是出现"液压泵台架上挂着电池终止电压 5.0 V"这种**让界面说不成立的事**。
        try:
            self.batteries.set_profile(os.path.basename(os.path.normpath(target)))
            # ★ 2026-11-10 Gemini 体检 M4：cal 的 profile 隔离域标识同换 ——
            #   当前无消费者（死字段），但"半新半旧"正是本方法注释警告过的
            #   最坏形态；未来一旦有代码读它，陈旧值就是陷阱。一行保持一致。
            self.cal.profile = os.path.basename(os.path.normpath(target))
        except Exception:                                     # noqa: BLE001
            pass
        # ⑥ 监视轮询按新档案的形态重启（试验台=watch_all，电池设备=缺省）
        try:
            self.sup.start_monitor()
        except Exception:                                     # noqa: BLE001
            pass
        return {'name': safe, 'machine_id': mid,
                'channels': self.sup.num_channels,
                'monitor_watch_all': self.sup.monitor_watch_all,
                'resolved': self.sup.machine_resolved,
                'unresolved_fields': list(self.sup.unresolved_fields),
                'validation': report}

    def start(self):
        server = self

        class _LiveSup:
            """**每次访问都取当前监督器**的转发器（换档案后必须换到新的那个）。

            ★★ 2026-10-08 修（接「载入→校验→应用」时抓到的真实缺陷）：
              `start()` 里原先写的是 `supervisor = self.sup` —— **一次绑定，永不更新**。
              而 `start()` 内部的 HTTP Handler 闭包引用的就是这个局部名。
              ⇒ 换档案时 `self.sup` 换成了新对象，**而所有请求处理器仍然拿着旧的那个**：
                实测现象：换成 349 通道的 标准试验台 之后，
                `/api/status` 依然返回 **4 条通道**（旧 通用台架 的），
                界面看起来"换成功了"（顶部 profile 名变了，因为那个读的是文件），
                但**读数、工位、开工全部还在旧档案上**。
              ⇒ 这是最坏的一类缺陷：**换了一半、且不报错**。
            ★ 为什么不逐个改那 28 处引用：改一遍要动 28 行、且**将来新增一处
              又会踩同一个坑**；转发器让"取当前值"成为**默认行为**，
              结构上不可能再写错。
            ★ `__getattr__` 只在属性不存在时触发，故这里**不定义**任何同名属性。
            """
            def __getattr__(self, k):
                return getattr(server.sup, k)

        supervisor = _LiveSup()
        # ★ 先把日志接上（幂等）。
        #   为什么必须在这里：全工程的 error/critical 报警点（写命令失败、关断失败、
        #   安全联锁）此前**没有任何 handler**，只走 Python 的 lastResort ⇒
        #   仅 stderr、无时间戳、不落盘。以服务方式运行时
        #   **安全联锁的 critical 完全不可见，事后也无从追查**。
        #   ★ `output_dir` **就是**日志根（调用方传的是 `<root>/logs`），
        #     不能再拼一层 `logs` —— 自测踩到：拼错之后日志写到 `logs/logs/` 下，
        #     而运维按约定去 `logs/` 找，看到的是"什么都没记"。
        #   ★ 属性名是 `_output_dir`（本类既有命名），写错成 `output_dir` 时
        #     `AttributeError` 会被下面的 `except` 吞掉 —— 表现为"日志只有 stderr
        #     没有文件"，而且**悄无声息**。自测就是被这个绊住的：
        #     所以这里的 except 必须**留下痕迹**，不能纯静默。
        try:
            from framework import logging_setup
            logging_setup.setup(log_dir=self._output_dir)
        except Exception as exc:                              # noqa: BLE001
            # 日志配不上也要能起服务，但**必须让人知道没配上**
            import sys as _sys
            print(f'[warn] 日志文件出口未启用（将只有 stderr）：{exc}',
                  file=_sys.stderr)

        # ★★ 未开工只读轮询（2026-10-08 建 标准试验台 档案时补的通用能力）。
        #   ★ 缺口的现场表现：服务起来、档案全部合规、界面不再报警，
        #     但**所有读数格都是 `—`** —— 因为只有"开工"才会采样。
        #     通用台架 上没人察觉（操作员本来就要先开工）；
        #     标准试验台 有 349 个通道、9 个工位，要在监视态看任何一路都得先开工 ⇒ 不可用。
        #   ★ 依据不是我发明的，是参照端已有的客户口径（见 `ChannelSupervisor.start_monitor`）。
        #   ★ 失败不阻断服务：这是"锦上添花"，起不来最多是回到原来的行为。
        try:
            supervisor.start_monitor()
        except Exception as exc:                              # noqa: BLE001
            import sys as _sys
            print(f'[warn] 未开工只读轮询未启动（读数需开工后才可见）：{exc}',
                  file=_sys.stderr)

        class Handler(BaseHTTPRequestHandler):
            # ★★ #28（第 29 轮）：**单连接读超时**。
            #   ★ 没有它：一个只连不发（或极慢发头/体的）客户端会**永久**占住一个线程
            #     —— 少量这种连接就能把上面的并发额度耗尽（那正是并发上限想防的事，
            #     但光有上限、没有超时，额度会被**慢性**耗掉而看不出原因）。
            #   ★ 15 秒足够任何正常请求（本机回环、JSON 接口、最大 1 MiB 体），
            #     而超时后 `socketserver` 会关掉该连接 ⇒ 线程释放。
            timeout = 15.0

            def setup(self):
                # ★★ #28：超时**由服务端对象提供**（`_StrictHTTPServer.request_timeout`），
                #   而不是写死在 Handler 里 —— 写死的话**对抗测试只能干等 15 秒**，
                #   实际上等于没法测（于是这条"加固"永远得不到验证）。
                super().setup()
                try:
                    self.connection.settimeout(
                        float(getattr(self.server, 'request_timeout', 15.0)))
                except Exception:                              # noqa: BLE001
                    pass

            def log_message(self, format, *args):
                pass
            def _json(self, data, status=200):
                # ★ 记下最后一次响应：审计要写 result=OK/FAIL，靠它判定，
                #   不必让每个端点自己回报"我成功了没有"（那样必然漏）。
                self._last_status = status
                self._last_body = data
                # ★ 写操作**先把响应缓存**，等审计落盘后再发（见 _serve_post 的 flush）。
                #   原因：原先响应先发、审计后写 ⇒ "接口返回成功"不保证"审计已落"，
                #   紧接着查审计会看不到自己刚做的动作（实测踩到：同一秒内的
                #   停机 + 查审计读不到该行）。审计是这台设备的证据链，顺序必须反过来。
                deferred = getattr(self, '_post_deferred', None)
                if deferred is not None:
                    deferred.append((status, data))
                    return
                self._write_json(data, status)

            def _write_json(self, data, status=200):
                body = json.dumps(data, ensure_ascii=False, default=str).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict:
                raw_length = self.headers.get('Content-Length', '0')
                try:
                    n = int(raw_length)
                except (TypeError, ValueError):
                    raise ValueError('Content-Length 无效')
                if n < 0 or n > 1024 * 1024:
                    raise ValueError('请求体超过 1 MiB 限制')
                if n == 0:
                    return {}
                try:
                    data = json.loads(self.rfile.read(n))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise ValueError('请求体必须是有效 JSON') from exc
                if not isinstance(data, dict):
                    raise ValueError('请求 JSON 顶层必须是对象')
                return data

            def _token(self) -> str:
                """取会话令牌。支持 `X-ATS-Token` 头（推荐）与 `Authorization: Bearer`。"""
                t = self.headers.get('X-ATS-Token') or ''
                if not t:
                    a = self.headers.get('Authorization') or ''
                    if a.lower().startswith('bearer '):
                        t = a[7:]
                return t.strip()

            def _client_ip(self) -> str:
                try:
                    return self.client_address[0]
                except Exception:                            # noqa: BLE001
                    return ''

            def _public_session(self, sess):
                """会话 → 可下发给前端的最小信息（**不含令牌本身**）。

                `permissions` 按当前角色算好一并下发：前端据此禁用按钮，
                但**服务端仍然逐次校验** —— 前端置灰只是体验，不是安全边界。
                """
                if not sess:
                    return None
                role = sess.get('role') or ''
                return {
                    'username': sess.get('username'),
                    'role': role,
                    'role_label': role_label(role),
                    'must_change_pwd': int(sess.get('must_change_pwd') or 0),
                    'issued_at': sess.get('issued_at'),
                    'permissions': sorted(k for k, v in server.auth.permissions.items()
                                          if role in v),
                }

            def _download(self, fpath: str, ctype: str = 'application/octet-stream'):
                """把磁盘上的文件作为下载返回（用于审计 CSV 等）。"""
                try:
                    with open(fpath, 'rb') as f:
                        raw = f.read()
                except Exception:                            # noqa: BLE001
                    self._json({'error': f'文件读取失败: {os.path.basename(fpath)}'}, 500)
                    return
                self.send_response(200)
                self.send_header('Content-Type', f'{ctype}; charset=utf-8')
                self.send_header('Content-Disposition',
                                 f'attachment; filename="{os.path.basename(fpath)}"')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _query(self) -> dict:
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                return {k: v[0] for k, v in q.items()}

            #: 取整型参数的哨兵：调用方用 `if v is _BAD: return` 提前退出
            _BAD = object()

            def _int_param(self, src: dict, key: str, default: int = 0):
                """从请求体/查询串取整型参数。

                取不到或不合法时**已经回过 400**，并返回 `_BAD`，调用方必须
                `if v is self._BAD: return`。
                ★ 为什么单独抽出来：`int(body.get('channel', 0))` 这种写法在
                  参数非法时会抛 ValueError，一路冒到最外层兜底变成 **500** ——
                  明明是"用户传错了"，却报成"服务器内部错误"，误导排查方向。
                """
                v = src.get(key, default)
                if v is None or v == '':
                    return default
                if isinstance(v, bool):
                    self._json({'error': f'{key} 必须是整数，收到布尔值'}, 400)
                    return self._BAD
                try:
                    return int(v)
                except (TypeError, ValueError):
                    self._json({'error': f'{key} 必须是整数，收到 {v!r}'}, 400)
                    return self._BAD

            # ============ GET ============
            def do_GET(self):
                """★ 最外层兜底：任何未预期异常都转成 JSON 500，绝不抛穿。

                抛穿的后果（实测）：socketserver 打印堆栈并**直接断开连接**，
                前端 fetch 只能拿到"网络错误"，看不出真因，排查成本极高。
                所以每个入口都必须自己把异常接住。
                """
                try:
                    self._do_GET_impl()
                except Exception as e:
                    traceback.print_exc()
                    try:
                        self._json({'error': f'内部错误: {type(e).__name__}: {e}'}, 500)
                    except Exception:
                        pass

            def _do_GET_impl(self):
                path = self.path.split('?')[0]
                # ★ 读操作默认匿名（现场单机、只读不改变状态，大屏看板免登录有价值）；
                #   真正敏感的少数读取（审计 / 用户）走 _policy_get 单独要求权限。
                perm = _policy_get(path)
                if perm:
                    sess0 = server.auth.who(self._token())
                    try:
                        server.auth.require(sess0, perm)
                    except AuthError as e:
                        self._json({'error': e.message, 'code': e.code,
                                    'need_login': e.code == 'NO_SESSION'},
                                   401 if e.code == 'NO_SESSION' else 403)
                        return
                if path == '/':
                    self._serve_file('index.html')
                elif path == '/api/status':
                    # ★ 受试件登记并进每个通道：P1 卡片①段与 P2 顶部消费同一份数据
                    #   （照 UI-001「P1 登记过的电池切到 P2 即带入，不必重选」）。
                    #   登记是"这件受试件是谁"，不属于测量值，因此与实时值分开成键。
                    batt = server.batteries.all()
                    chans = {}
                    # ★★ 第 29 轮（裁定 2「缺安全限值：默认不拒绝开工，但必须可见」）：
                    #   逐通道的 `safety_config_notes` 早就在各通道载荷里了，
                    #   但那是**细看才看得到**的字段；这里再给一个**聚合数字**，
                    #   让界面/任何消费者能一眼回答"这份档案总共缺几条安全限值"。
                    #   ★ 为什么不拒绝开工：见 `docs/11-待裁定项的裁定记录.md` 裁定 2 ——
                    #     "没写限值"多数是配置待补（限值本身也只作候选值），
                    #     为它停掉整台设备，代价远大于收益；真正危险的是**静默**。
                    _st = supervisor.get_all_status()
                    _notes_total = 0
                    _notes_uniq = set()
                    for _v in _st.values():
                        for _n in (_v.get('safety_config_notes') or []):
                            _notes_total += 1
                            if isinstance(_n, dict):
                                _notes_uniq.add(_n.get('key') or str(_n))
                    for k, v in _st.items():
                        item = dict(v)
                        item['battery'] = dict(batt.get(str(k)) or {})
                        chans[str(k)] = item
                    # 标定到期告警（WP1 状态位）：overdue/warning 才下发，空表 = 无告警
                    self._json({'channels': chans, 'timestamp': time.time(),
                                'safety_notes_total': _notes_total,
                                'safety_notes_keys': sorted(_notes_uniq),
                                'cal_warnings': server.cal.due_status()['warnings']})
                elif path == '/api/battery':
                    self._json({'sessions': server.batteries.all(),
                                'part_bindings': server._part_bindings,
                                **server.battery_options()})
                elif path == '/api/profiles':
                    # 设备接入页：列全部档案 + 校验摘要（模板也列，但标记出来）
                    profs_dir = server.profiles_dir
                    active = ''
                    ap = os.path.join(server.config_dir, 'active_profile')
                    if os.path.isfile(ap):
                        try:
                            with io.open(ap, encoding='utf-8') as f:
                                active = str((json.load(f) or {}).get('active_profile') or '')
                        except Exception:                     # noqa: BLE001
                            active = ''
                    self._json({'profiles': profile_tools.list_profiles(profs_dir),
                                'active': active,
                                'current': os.path.basename(
                                    os.path.normpath(server.profile_dir)),
                                # ★★ 2026-10-08 由服务端下发通道数上限（模拟 标准试验台 时补）。
                                #   ★ 缺陷：前端写死 `max="256"`、后端也写死 256 ⇒
                                #     **349 通道的 标准试验台 根本建不出来**。
                                #   ★ 两处各写一个数字必然漂移，所以只留后端一份，
                                #     前端拿它渲染 `max` 与提示文案。
                                'max_channels': profile_tools.MAX_CHANNELS,
                                'name_rule': '小写字母/数字开头，含 . _ -，长度 2–41'})
                elif path == '/api/profiles/channels':
                    # 指定档案的**通道定义**（列名由表头动态给出，前端不写死列）
                    q = self._query()
                    name = str(q.get('name') or '')
                    if not name:
                        self._json({'error': '缺少 name（档案名）'}, 400)
                        return
                    try:
                        rows = server.read_channels_of(name)
                        cols = server.channel_columns_of(name)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'name': name, 'rows': rows, 'columns': cols,
                                'count': len(rows)})
                elif path == '/api/profiles/stations':
                    # P12 工位定义：该档案的工位段 + **可用通道清单**。
                    #   ★ 通道清单来自该档案自己的 channels.csv ⇒ 前端只渲染"这个档案
                    #     真有的通道"，界面里没有"手输通道名"的入口，服务端还会
                    #     fail-closed 再拒一次（未知通道不许进档案）。
                    q = self._query()
                    name = str(q.get('name') or '')
                    if not name:
                        self._json({'error': '缺少 name（档案名）'}, 400)
                        return
                    try:
                        data = profile_tools.read_stations(server.profiles_dir, name)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json(data)
                elif path == '/api/catalog/devices':
                    from framework import device_compiler as _dc
                    repo_cat = _dc.default_catalog_dir(
                        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                    proj_cat = os.path.join(
                        os.path.dirname(os.path.abspath(server.profiles_dir)),
                        'catalog', 'devices')
                    merged = {}
                    for it in _dc.list_catalog(repo_cat):
                        merged[it['catalog_id']] = it
                    if os.path.realpath(proj_cat) != os.path.realpath(repo_cat):
                        for it in _dc.list_catalog(proj_cat):
                            merged[it['catalog_id']] = it
                    items = sorted(merged.values(),
                                   key=lambda x: (str(x.get('category', 'zzz')),
                                                  str(x.get('display_name', ''))))
                    self._json({'items': items, 'protocols': list(_dc.SUPPORTED_PROTOCOLS)})
                elif path == '/api/hardware/ports':
                    from framework.driver_multibus import list_serial_ports
                    self._json({'ports': list_serial_ports()})
                elif path == '/api/branding':
                    bp = os.path.join(server.config_dir, 'branding.json')
                    cfg = {
                        'app_title': 'BenchFlow ATE 测控平台',
                        'brand_name': 'BenchFlow',
                        'report_header': '',
                        'default_theme': 'dark',
                    }
                    if os.path.isfile(bp):
                        try:
                            with io.open(bp, encoding='utf-8') as f:
                                saved = json.load(f) or {}
                            if isinstance(saved, dict):
                                for k in ('app_title', 'brand_name', 'report_header', 'default_theme'):
                                    if k in saved and saved[k] is not None:
                                        cfg[k] = str(saved[k])
                        except Exception:                     # noqa: BLE001
                            pass
                    self._json(cfg)
                elif path == '/api/profiles/devices':
                    from framework import device_compiler as _dc
                    q = self._query()
                    name = str(q.get('name') or '')
                    if not name:
                        self._json({'error': '缺少 name（档案名）'}, 400)
                        return
                    try:
                        pdir = profile_tools._profile_dir(server.profiles_dir, name)
                        if not os.path.isdir(pdir):
                            raise ValueError(f'档案 {name} 不存在')
                        dcfg = _dc.read_devices_config(pdir)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'name': name, **dcfg})
                elif path == '/api/profiles/procedures':
                    from framework import procedure_builder as _pb
                    q = self._query()
                    name = str(q.get('name') or '')
                    if not name:
                        self._json({'error': '缺少 name（档案名）'}, 400)
                        return
                    try:
                        pdir = profile_tools._profile_dir(server.profiles_dir, name)
                        if not os.path.isdir(pdir):
                            raise ValueError(f'档案 {name} 不存在')
                        data = _pb.list_profile_procedures(pdir)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'name': name, **data})
                elif path == '/api/profiles/procedures/export_csv':
                    from framework import procedure_builder as _pb
                    q = self._query()
                    name = str(q.get('name') or '')
                    pid = str(q.get('procedure_id') or '').strip()
                    is_tpl = str(q.get('template') or '') in ('1', 'true', 'yes')
                    try:
                        if is_tpl:
                            sample = [{
                                'step_id': '1-1', 'group': '上电空载',
                                'msg': '[ ATS ] 主电源上电并检查空载电压',
                                'duration_s': 3, 'stability_s': 0, 'pause': False,
                                'until': 'ALWAYS',
                                'actions': [{'channel': 'DO_CH0_RLY1_K1', 'value': 1}],
                                'checks': [{'channel': 'AI_CH0_PSU1_VOLT', 'low_lim': 27.5, 'high_lim': 28.5, 'nominal': 28.0}],
                                'on_pass_jump': '', 'on_fail_jump': '',
                            }]
                            csv_text = _pb.steps_to_csv(sample)
                            fname = 'procedure_template.csv'
                        else:
                            if not name:
                                raise ValueError('缺少 name（档案名）')
                            pdir = profile_tools._profile_dir(server.profiles_dir, name)
                            if not os.path.isdir(pdir):
                                raise ValueError(f'档案 {name} 不存在')
                            data = _pb.list_profile_procedures(pdir)
                            procs = data['procedures']
                            target_proc = None
                            if pid:
                                for pr in procs:
                                    if str((pr.get('meta') or {}).get('procedure_id') or '') == pid:
                                        target_proc = pr
                                        break
                            elif procs:
                                target_proc = procs[0]
                            if not target_proc:
                                raise ValueError(f'未找到工序 {pid or "(空)"}')
                            csv_text = _pb.steps_to_csv(target_proc['steps'])
                            safe_pid = str((target_proc.get('meta') or {}).get('procedure_id') or 'proc')
                            fname = f'{name}_{safe_pid}.csv'
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    raw_bytes = csv_text.encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/csv; charset=utf-8')
                    self.send_header('Content-Disposition', f'attachment; filename="{fname}"')
                    self.send_header('Content-Length', str(len(raw_bytes)))
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                elif path == '/api/trend/file':
                    # 历史记录文件回放（WP3）：ch 选列组、file 必须 logs/ 内 CH* CSV。
                    # 参数校验失败 → 400（含路径越界：confined_file 拒绝 ../ 与外目录）。
                    q = self._query()
                    ch = self._int_param(q, 'ch', 0)
                    if ch is self._BAD:
                        return
                    file = str(q.get('file') or '').strip()
                    if not file:
                        self._json({'error': '缺少 file 参数（logs/ 下的 CH* 记录文件名）'}, 400)
                        return
                    try:
                        data = server._trend_file_series(
                            ch, file, q.get('t_from'), q.get('t_to'))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json(data)
                elif path == '/api/trend/files':
                    # 该通道的历史 CSV 清单（P9 文件选择器用；ch 缺省 = 全部 CH* 文件）
                    # 可选 limit：从最新起截断（缺省 200；M8 CH0 有 1368 个在档文件，
                    # 全量进 <select> 太重）。非法/缺省 → 200。
                    q = self._query()
                    ch = self._int_param(q, 'ch', None)
                    if ch is self._BAD:
                        return
                    lim_raw = q.get('limit')
                    try:
                        limit = int(str(lim_raw).strip()) if str(lim_raw or '').strip() else 200
                    except ValueError:
                        limit = 200
                    if limit < 1:
                        limit = 200
                    self._json(server._list_trend_files(ch, limit=limit))
                elif path.startswith('/api/trend/'):
                    ch = self._int_param({'ch': path.rsplit('/', 1)[-1]}, 'ch', 0)
                    if ch is self._BAD:
                        return
                    ex = supervisor._executors.get(ch)
                    self._json({'channel': ch, 'points': ex.trend if ex else []})
                elif path == '/api/calibration/ledger':
                    # 台账读侧（calib.view，登录即可看；落账/改容差要 calib.cfg）
                    self._json({'rows': server.cal.list_rows(),
                                'points': server.cal.list_points(),
                                'due': server.cal.due_status(),
                                'config': server._cal_cfg,
                                'acked': server._cal_ack,
                                'ack_log': server.cal.read_ack_log()})
                elif path == '/api/part_numbers':
                    # 件号映射表 + 当前绑定（?q= 过滤；表与绑定都不含敏感信息，
                    # 与 /api/battery 同为匿名可读的现场数据）
                    q = self._query()
                    want = str(q.get('q') or '').strip().lower()
                    entries = server._part_book
                    if want:
                        entries = [e for e in entries
                                   if want in e['part_number'].lower()
                                   or want in e['description'].lower()]
                    self._json({'entries': entries,
                                'bindings': server._part_bindings})
                elif path == '/api/machine':
                    # 工位命名（location_map: {通道号: 工位名}）。缺省为空 ⇒ 界面显示
                    # "映射待确认"水印，但**读数照常显示** —— 命名不是数据可信性判据。
                    lm = {}
                    pj = os.path.join(server.profile_dir, 'profile.json')
                    if os.path.isfile(pj):
                        try:
                            with io.open(pj, encoding='utf-8') as f:
                                lm = (json.load(f) or {}).get('location_map') or {}
                        except Exception:                     # noqa: BLE001
                            lm = {}
                    self._json({
                        'machine_id': supervisor.machine_id,
                        'channels': supervisor.num_channels,
                        'hardware': supervisor.hardware,
                        'driver': server.driver_type,
                        # ★ 链路健康（标准试验台 对标 P0）：断链时把**原因**一起下发，
                        #   否则界面只能显示一个没有解释的空白/0 值，操作员无从判断
                        #   是"电池没接"还是"蓝牙掉了"。这一项是"声明的能力被真正
                        #   承接"的落点 —— `is_online()`/`degraded_reason()` 在此之前
                        #   全工程**零调用者**（同 LoopBank.update_all() 的老毛病）。
                        'link': _link_health(supervisor),
                        'location_map': dict(lm) if isinstance(lm, dict) else {},
                        # 采集周期：KPI 行要显示的口径（来自运行配置，不是估的）
                        'sample_interval_s': supervisor.sample_interval_s,
                        # ★ 照 通用台架 §3.1「未闭环降级」：机型档案没查到就明说，
                        #   不能让界面以为一切正常（曾经 --machine M8 静默拿到 M4 的通道数）。
                        'resolved': supervisor.machine_resolved,
                        'unresolved_fields': list(supervisor.unresolved_fields),
                    })
                elif path == '/api/procedures':
                    procs = []
                    pdir = server._procedures_dir
                    if os.path.isdir(pdir):
                        for f in sorted(os.listdir(pdir)):
                            if not f.endswith('.json'):
                                continue
                            with io.open(os.path.join(pdir, f), encoding='utf-8') as fh:
                                d = json.load(fh)
                            items = d if isinstance(d, list) else [d]
                            for idx, item in enumerate(items):
                                meta = item.get('meta', {})
                                procs.append({
                                    'file': f, 'index': idx,
                                    'id': meta.get('procedure_id', f),
                                    'name': meta.get('description', meta.get('procedure_id', f)),
                                    'mode': item.get('mode', 'AUTO'),
                                    'steps': sum(len(p.get('test_points', []))
                                                 for p in item.get('paragraphs', [])),
                                })
                    self._json({'procedures': procs})
                elif path == '/api/procedure/get':
                    q = self._query()
                    idx = self._int_param(q, 'index', 0)
                    if idx is self._BAD:
                        return
                    try:
                        d = server._read_procedure(q.get('file', ''), idx)
                    except ValueError as e:
                        # ★ 2026-11-10 Gemini 体检 M3：非法文件名（含无扩展名/
                        #   路径穿越）原先冒泡成 500 —— 这是客户端传参错，报 400。
                        self._json({'error': str(e)}, 400)
                        return
                    if d is None:
                        self._json({'error': 'procedure not found'}, 404)
                    else:
                        self._json(d)
                elif path == '/api/channels':
                    # ★★ L13（第 29 轮）：**可选分页与筛选**。
                    #   ★ 缺口：这一条原来**无条件返回全表**（标准试验台 档案 349 行），
                    #     前端为了看一眼就要收全表 ⇒ 长档案下首屏偏重。
                    #   ★ 处置：支持 `?limit=&offset=&q=`（`q` 在通道名/描述/别名里模糊匹配），
                    #     并把 `total` 一起下发（前端才能做"第 N / 共 M"）。
                    #   ★ **默认行为完全不变**（不带参数就是全表）——
                    #     现有 P4 调用点不受影响，避免"为了优化把在用的东西改坏"。
                    _rows = server._read_channels()
                    # ★ 2026-11-10 Gemini 体检 M2：改走 `self._query()`（parse_qs
                    #   自带 URL 解码）—— 原先手切 `?q=%E7%94%B5%E5%8E%8B` 不解码，
                    #   中文关键字搜索**静默失配**（搜"电压"返回 0 条但不报错）。
                    _q = self._query()
                    _total = len(_rows)
                    _page = list(_rows)
                    _kw = (_q.get('q') or '').strip().lower()
                    if _kw:
                        def _hit(r):
                            return _kw in ' '.join(
                                str(r.get(k) or '') for k in
                                ('通道名', '描述', '原通道名', '别名')).lower()
                        _page = [r for r in _page if _hit(r)]
                    _off = 0
                    try:
                        _off = max(0, int(_q.get('offset', 0)))
                    except (TypeError, ValueError):
                        _off = 0
                    _lim = None
                    try:
                        if _q.get('limit'):
                            _lim = max(1, int(_q['limit']))
                    except (TypeError, ValueError):
                        _lim = None
                    _matched = len(_page)          # ★ 筛选后、分页前 —— 前端要它做"共 M 条"
                    if _off:
                        _page = _page[_off:]
                    if _lim is not None:
                        _page = _page[:_lim]
                    self._json({'channels': _page,
                                'total': _total,
                                'matched': _matched,
                                'offset': _off,
                                'limit': _lim,
                                'csv_path': server._channels_csv})
                elif path == '/api/ui':
                    # ★ 最小只读：只出"显示段"（ui）与档案名，供**免登录看板**首屏渲染。
                    #   机型档案整体（串口/通道映射/硬件）仍受 machine.cfg 保护 ——
                    #   不能为了首页好看把整份机型档案匿名开放。
                    p = os.path.join(server.profile_dir, 'profile.json')
                    ui_cfg, name, stations = None, '', []
                    nomenclature = None
                    # ★★ 2026-10-08 修（Gemini 扫描 + 验真）：`display_channels` **必须在这里
                    #   就初始化**。原实现只在 `if os.path.isfile(p)` 的 try 块**内部**赋值 ⇒
                    #   ① `profile.json` 不存在；或 ② 读取/解析抛异常（`except` 只把
                    #   `ui_cfg` 置 None）时，它**从未被赋值** ⇒ 下面 `self._json({...
                    #   'display_channels': display_channels})` 抛 **NameError** ⇒
                    #   **整个免登录看板 500**，现场连"哪台设备"都看不到。
                    #   ★ 这正是"降级路径没走通"的形态：坏档案本该优雅退化成"空看板"，
                    #     结果变成整页崩。免登录看板是开机第一眼要看的，不能崩。
                    display_channels = []
                    # 全表条数（与 `display_channels` 一起下发，供核对收敛幅度）
                    display_total = 0
                    # ★★ L11：同上 —— **必须在 try 之外初始化**。
                    #   ★ 这跟 `display_channels` 当初踩的是**同一个坑**：只在
                    #     `if os.path.isfile(p)` 的 try 里赋值 ⇒ 档案缺失/解析异常时
                    #     下面的 `self._json({...'display_source': _display_source})`
                    #     抛 NameError ⇒ **整个免登录看板 500**（降级路径没走通）。
                    _display_source = 'all'

                    if os.path.isfile(p):
                        try:
                            with io.open(p, encoding='utf-8') as f:
                                prof = json.load(f)
                            if isinstance(prof, dict):
                                ui_cfg = prof.get('ui')
                                name = str(prof.get('profile_name') or '')
                                # ★★ 受试件称谓（"被测物叫什么"）随看板一起下发。
                                #   ★ 为什么必须由档案给：P1 卡片原先**写死**「电池」，
                                #     那是 通用台架（电池设备）的语境；载入 标准试验台
                                #     （液压泵马达试验台）后卡上照样写「电池」，
                                #     而它测的是泵/马达部件 —— 现场一眼就不对，
                                #     更糟的是会诱导操作员把件号填进"电池序列号"。
                                #   ★ 只出**称谓词**，不含任何设备数据，免登录可下发。
                                _n = prof.get('nomenclature')
                                nomenclature = _n if isinstance(_n, dict) else None
                                # 工位定义（哪个工位显示哪些通道）属于**显示配置**，随看板
                                # 一起下发：大屏免登录也要能按工位分组渲染。
                                # ★ 只出"工位名 + 通道名"，不出寄存器地址/串口
                                #   （那些在 channels.csv / profile.hardware，仍受 machine.cfg）。
                                raw = prof.get('stations')
                                stations = raw if isinstance(raw, list) else []
                                # P12 是 P1 工位通道构成的唯一来源。P4 channels.csv 提供这些通道的
                                # 显示定义；只下发显示白名单字段，不把寄存器地址/串口暴露给免登录看板。
                                allowed = ('通道名', '描述', '通道类型', '类型序号', '工程单位',
                                           '量程下限', '量程上限', '精度')
                                # ★★ 2026-10-08 新增（第二十四轮）：**只下发工位声明用到的通道**。
                                #   ★ 为什么要收敛：P1 的读数格**只**来自
                                #     `stations[].channels`（P12 是工位通道构成的唯一来源），
                                #     而这里原先下发**全表**。标准试验台 实测：全表 349 条，
                                #     工位只声明 17 条 ⇒ **332 条（95%）从来没被 P1 用到**，
                                #     白传 75 KB（每次打开看板都传一遍）。
                                #   ★ 为什么安全：`display_channels` 是 **P1 专用**
                                #     （实测：P4/P6/P8 都走 `/api/channels` 拿**全表**，
                                #      不受这里影响；P4 还要能编辑全表，所以不能动那条路）。
                                #   ★ 为什么**不是**静默丢数据：
                                #     ① 全表仍在 `/api/channels` 上，一条没少；
                                #     ② 本字段的语义就是"P1 要显示的通道"，
                                #        而 P1 只显示工位声明的那些 ⇒ 收敛后**语义更准**；
                                #     ③ 响应里给出 `display_channels_total`，
                                #        收敛幅度**可核对**（不是悄悄少发）。
                                #   ★ 兜底：工位**没声明任何通道**时（档案刚建/工位为空），
                                #     保持**全量**下发 —— 那时 P1 走的是"未分配通道"引导，
                                #     前端仍需全表来解析名字。
                                _rows_all = server._read_channels()
                                _want = set()
                                for _st in stations:
                                    if isinstance(_st, dict):
                                        for _n in (_st.get('channels') or []):
                                            _want.add(str(_n))
                                # ★★ L11（第 29 轮）：**"工位声明随程序变"**。
                                #   ★ 缺口：`stations[].channels` 是一份**固定**清单
                                #     （demo-bench 现在是"已导入那一个程序引用到的 17 条通道"的并集）。
                                #     而 标准试验台 的真实形态是**一份 Agenda 程序测一套部件**——
                                #     换程序就该换掉 P1 上要看的量。固定清单会让换程序后
                                #     P1 仍然显示**上一个程序**关心的通道（或反过来，必需的看不到）。
                                #   ★ 修法：工位可选声明 `program_channels: {"<程序文件名或 procedure_id>": [通道名…]}`；
                                #     **当前实际载入的程序**命中哪一条就用哪一条，否则回落到 `channels`。
                                #     ⇒ 数据由导入器按程序算出来即可（不必人工重复维护），
                                #       而**没有**声明时行为与从前**逐字相同**（零回归）。
                                #   ★ 为什么不自动"从程序里反推通道"：那样 P1 显示什么就
                                #     完全由程序内容决定，操作员**看不到**"这一步该盯哪几个量"
                                #     这份人工判断（它是工艺知识，不是能从 JSON 里读出来的）。
                                _live = set()
                                try:
                                    for _v in (server.sup.get_all_status() or {}).values():
                                        _pid = str((_v or {}).get('procedure') or '').strip()
                                        if _pid:
                                            _live.add(_pid)
                                except Exception:                  # noqa: BLE001
                                    _live = set()
                                _prog_want, _prog_src = set(), ''
                                if _live:
                                    for _st in stations:
                                        _pc = (_st or {}).get('program_channels') \
                                            if isinstance(_st, dict) else None
                                        if not isinstance(_pc, dict):
                                            continue
                                        for _k, _names in _pc.items():
                                            if str(_k) in _live:
                                                _prog_src = str(_k)
                                                for _n in (_names or []):
                                                    _prog_want.add(str(_n))
                                # ★ 来源**如实下发**（"用了哪一层"要能核对，不静默换口径）
                                _display_source = ('program' if _prog_src
                                                   else ('station' if _want else 'all'))
                                if _prog_want:
                                    _want = _prog_want
                                _rows = ([r for r in _rows_all
                                          if str(r.get('通道名') or '') in _want]
                                         if _want else _rows_all)
                                display_channels = [
                                    {k: row.get(k, '') for k in allowed}
                                    for row in _rows
                                ]
                                display_total = len(_rows_all)
                        except Exception:                     # noqa: BLE001
                            ui_cfg = None
                    self._json({'ui': ui_cfg, 'profile_name': name,
                                'stations': stations,
                                # 受试件称谓（None ⇒ 前端用框架默认"被测件/序列号/构型"）
                                'nomenclature': nomenclature,
                                'display_channels': display_channels,
                                # 全表条数：收敛幅度可核对（见上面的说明）
                                'display_channels_total': display_total,
                                # ★★ L11：这批显示通道**来自哪一层**（program/station/all）——
                                #   换程序后"P1 为什么变了"要能一眼回答，不静默换口径
                                'display_source': _display_source})
                elif path == '/api/profile':
                    p = os.path.join(server.profile_dir, 'profile.json')
                    if os.path.isfile(p):
                        with io.open(p, encoding='utf-8') as f:
                            self._json(json.load(f))
                    else:
                        self._json({'error': 'profile.json not found'}, 404)
                # ---------- 报告（P5） ----------
                elif path == '/api/reports':
                    self._json({'reports': server.list_reports(),
                                'dir': server._reports_dir})
                elif path == '/api/thresholds':
                    if os.path.isfile(server._thresholds_file):
                        with io.open(server._thresholds_file, encoding='utf-8') as f:
                            self._json(json.load(f))
                    else:
                        self._json({})
                # ---------- 诊断（P7） ----------
                elif path == '/api/diagnostics':
                    sup = supervisor
                    chans = {}
                    for c, ex in sup._executors.items():
                        st = ex.get_status()
                        chans[str(c)] = {
                            'state': st['state'],
                            'error': st['error'],
                            'safety_level': ex._safety.highest_level,
                            'safety_events': ex._safety_events[-5:],
                            'judge_summary': ex._judge_report.summary(),
                            'judge_items': ex._judge_report.items[-30:],
                            'values': ex._last_values,
                            'calc_values': ex._calc_values,
                            'calc_dangling': st['calc_dangling'],
                            'stop_note': st['stop_note'],
                            'step_params': st['step_params'],
                            'paragraph': st['paragraph'],
                            'test_point': st['test_point'],
                            'msg': st['msg'],
                            'loops': (ex._loops.status_all(ex._last_values)
                                      if ex._loops else []),
                            'csv_file': ex._recorder.filepath if ex._recorder else '',
                        }
                    self._json({'channels': chans,
                                'driver': server.driver_type,
                                'machine': sup.machine_id,
                                'profile_dir': server.profile_dir})
                # ---------- 日志（P8） ----------
                elif path == '/api/logs':
                    d = server._output_dir
                    files = []
                    if os.path.isdir(d):
                        for f in sorted(os.listdir(d), reverse=True)[:200]:
                            p = os.path.join(d, f)
                            if os.path.isfile(p):
                                files.append({'file': f, 'size': os.path.getsize(p),
                                              'mtime': os.path.getmtime(p)})
                    self._json({'logs': files, 'dir': d})
                # ---------- 会话与鉴权 ----------
                # 免登录：前端要靠它知道"我要不要弹登录"以及"我的角色能做什么"。
                # 只下发角色/权限矩阵，**不含任何口令**（见 Auth.bootstrap_info）。
                elif path == '/api/session':
                    sess = server.auth.who(self._token())
                    self._json({'session': self._public_session(sess),
                                'bootstrap': server.auth.bootstrap_info()})
                # ---------- 审计日志（P10，照 通用台架 §P8） ----------
                elif path == '/api/audit':
                    q = self._query()
                    # ★★ 2026-10-08 修（Gemini 扫描 + 验真）：`_int_param` 的 `_BAD` 必须先判。
                    #   ★ 原写法 `limit=self._int_param(q,'limit',500) or 500` ——
                    #     `_BAD` 是个**真值对象**，`or` **不会**把它换成 500 ⇒
                    #     `_BAD` 被当成 limit 传进 `audit.read()` ⇒ TypeError ⇒ **500**。
                    #   ★ 更糟的是 `_int_param` 在非法入参时**已经回过 400**，紧接着又走
                    #     500 兜底 ⇒ 一次请求**两个响应**；日志里显示"服务器内部错误"，
                    #     把排查方向引偏（明明是用户传错参数，不是服务坏了）。
                    #   ★ 本文件另有 9 处都规规矩矩写了 `if x is self._BAD: return`
                    #     （1098/1156/1554/1571/1578/1602/1667/1893/1926）⇒ 这里是**漏改**。
                    _lim = self._int_param(q, 'limit', 500)
                    if _lim is self._BAD:
                        return
                    rows = server.audit.read(
                        limit=_lim,
                        actor=q.get('actor') or None,
                        action=q.get('action') or None,
                        target=q.get('target') or None)
                    self._json({
                        'rows': rows,
                        'count': server.audit.count(),
                        'actions': server.audit.actions(),
                        'actors': server.audit.actors(),
                        'chain': server.audit.verify_chain(),
                        'path': server.audit.path,
                        # 照 §P8：界面无删除/编辑入口，且**明确标注不可修改**
                        'append_only': True,
                    })
                elif path == '/api/audit.csv':
                    out = os.path.join(server._output_dir, 'audit',
                                       'audit_%s.csv' % time.strftime('%Y%m%d_%H%M%S'))
                    server.audit.to_csv(out)
                    self._download(out, 'text/csv')
                    server.audit.append(actor=(server.auth.who(self._token()) or {})
                                        .get('username') or 'anonymous',
                                        action='AUDIT_EXPORT', target=os.path.basename(out),
                                        ip=self._client_ip())
                # ---------- 用户与角色 ----------
                elif path == '/api/users':
                    self._json({'users': server.auth.list_users(),
                                'roles': list(server.auth.roles),
                                'role_labels': server.auth.bootstrap_info()['role_labels'],
                                'permissions': server.auth.bootstrap_info()['permissions']})
                elif path.startswith('/help/'):
                    # 档案文档（T3 规程查看器 PDF 分支，WP2 前端 fail-soft 探测）：
                    # 服务**当前已装载档案**目录（profile 启动时 pin，reload 后跟随，
                    # 路径参数里不带档案名）。未命中 404 = 前端"未附带文档"的正常分支。
                    self._serve_help_doc(path[6:])
                elif path.startswith('/reports/cal/'):
                    # 标定归档 HTML（WP1：config/calibration/reports/，不覆盖的历史证据）
                    self._serve_from(server.cal.reports_dir, path[13:])
                elif path.startswith('/reports/'):
                    self._serve_from(server._reports_dir, path[9:])
                elif path.startswith('/web/'):
                    self._serve_file(path[5:])
                else:
                    self._json({'error': 'not found', 'path': path}, 404)

            # ============ POST ============
            def do_POST(self):
                """★ 最外层兜底（同 do_GET）。业务分派见 _serve_post。"""
                try:
                    self._serve_post()
                except Exception as e:
                    traceback.print_exc()
                    # 兜底错误要**立即**回，不能留在延迟缓冲里（那里可能永远等不到 flush）
                    self._post_deferred = None
                    try:
                        self._json({'error': f'内部错误: {type(e).__name__}: {e}'}, 500)
                    except Exception:
                        pass

            def _serve_post(self):
                """先鉴权、再动作、后审计 —— 唯一落点，所有写操作都从这里过。

                ★ 顺序：
                  ① `require` 必须在**业务动作之前**（否则动作已做完才拒绝，等于没拦）；
                  ② 审计必须在**动作之后**（要写真实结果 OK / FAIL / DENIED）；
                  ③ 拒绝也要留痕（"谁试图做了什么但被拒"本身就是审计要回答的问题）。
                """
                path = self.path.split('?')[0]
                stop_route = path == '/api/stop_all' or (
                    path.startswith('/ctl/') and path.split('/')[3:4] in (['stop'], ['abort'], ['void']))
                try:
                    body = self._body()
                except ValueError as exc:
                    if not stop_route:
                        self._json({'error': str(exc)}, 400)
                        return
                    body = {}
                sess = server.auth.who(self._token())
                pol = _policy_post(path, body)

                if pol:
                    action, perm, target, safe = pol
                    # ★ safe=True = 停机类：**免登录、免角色**，直接放行。
                    #   这一条必须在 require 之前判断，而且不能靠"把动作名拼成
                    #   SAFE_ACTIONS 里的词"来碰运气 —— 两者命名本就不同。
                    if not safe:
                        try:
                            server.auth.require(sess, perm, action=action)
                        except AuthError as e:
                            code = 401 if e.code == 'NO_SESSION' else 403
                            self._json({'error': e.message, 'code': e.code,
                                        'need_login': e.code == 'NO_SESSION'}, code)
                            server.audit.append(
                                actor=(sess or {}).get('username') or 'anonymous',
                                actor_role=(sess or {}).get('role', ''),
                                action=action, target=str(target), result='DENIED',
                                reason=f'{e.code}: {e.message}', ip=self._client_ip())
                            return

                self._last_status = 200
                self._last_body = None
                # ★ 写操作期间缓存响应：审计必须**先落盘、后回成功**。
                #   顺序反了会让"接口说成功、审计里没有"成为可能（实测踩到）。
                self._post_deferred = []
                try:
                    self._do_POST_impl(path, body)

                    if pol:
                        action, perm, target, _safe = pol
                        # 这几个动作由 framework.auth 自己写审计（它拿得到 before/after
                        # 细节与"最后一个管理员"这类业务语义）—— 动作表不要重复记一遍。
                        if action not in _AUTH_SELF_AUDITED:
                            st = int(self._last_status or 200)
                            ok = 200 <= st < 400
                            err = ''
                            if not ok and isinstance(self._last_body, dict):
                                err = str(self._last_body.get('error', ''))[:200]
                            # detail 里**故意不带大对象**（通道表/工序全文/阈值全文）：
                            # 审计要的是"谁对什么做了什么"，不是把整份数据再存一遍。
                            server.audit.append(
                                actor=(sess or {}).get('username') or 'anonymous',
                                actor_role=(sess or {}).get('role', ''),
                                action=action, target=str(target),
                                result='OK' if ok else 'FAIL',
                                reason=str(body.get('reason', '') or ''),
                                detail={'status': st, 'error': err,
                                        'params': {k: v for k, v in body.items()
                                                   if k not in ('channels', 'data', 'thresholds',
                                                                'procedure', 'points', 'value',
                                                                'stations')}},
                                ip=self._client_ip())
                finally:
                    pending = self._post_deferred
                    self._post_deferred = None
                    for _st, _data in (pending or []):
                        self._write_json(_data, _st)

            def _do_POST_impl(self, path, body):

                # === 会话（登录/登出/改自己的口令）===
                # ★ 这三条在动作表里是 None ⇒ 免鉴权，它们自己写审计。
                if path == '/api/login':
                    try:
                        s = server.auth.login(str(body.get('username', '')),
                                              str(body.get('password', '')),
                                              ip=self._client_ip())
                    except AuthError as e:
                        self._json({'error': e.message, 'code': e.code}, 401)
                        return
                    self._json({'ok': True, **s,
                                'permissions': sorted(
                                    k for k, v in server.auth.permissions.items()
                                    if s['role'] in v)})
                    return
                if path == '/api/logout':
                    server.auth.logout(self._token())
                    self._json({'ok': True})
                    return
                if path == '/api/password':
                    # ★ 不能引用 _serve_post 里的 `sess` —— 那是另一个作用域的局部变量，
                    #   在这里引用会 UnboundLocalError；而响应已经发出，异常会被外层
                    #   静默吞掉 ⇒ 表面上 200、实际后续步骤没执行（实测踩到）。
                    me = server.auth.who(self._token())
                    try:
                        server.auth.change_password(self._token(),
                                                    str(body.get('old', '')),
                                                    str(body.get('new', '')))
                    except AuthError as e:
                        self._json({'error': e.message, 'code': e.code}, 400)
                        return
                    # 管理员完成首登改密 ⇒ 盘上的初始口令文件立刻删掉。
                    # ★ 必须在 _json **之前**：响应一发出去，客户端就继续往下走了。
                    if me and me.get('username') == 'admin':
                        server._clear_initial_pwd_note()
                    self._json({'ok': True})
                    return

                # === 用户管理（仅 admin，动作表已保证）===
                if path.startswith('/api/users/'):
                    sess = server.auth.who(self._token())
                    actor = (sess or {}).get('username') or ''
                    sub = path.rsplit('/', 1)[-1]
                    try:
                        if sub == 'create':
                            server.auth.create_user(
                                actor, str(body.get('username', '')),
                                str(body.get('password', '')),
                                str(body.get('role', 'user')),
                                body.get('display_name'))
                        elif sub == 'role':
                            server.auth.set_role(actor, str(body.get('username', '')),
                                                 str(body.get('role', '')))
                        elif sub == 'enable':
                            server.auth.set_enabled(actor, str(body.get('username', '')),
                                                    bool(body.get('enabled')))
                        elif sub == 'delete':
                            server.auth.delete_user(actor, str(body.get('username', '')))
                        elif sub == 'reset':
                            server.auth.reset_password(actor, str(body.get('username', '')),
                                                       str(body.get('password', '')))
                        else:
                            self._json({'error': f'未知用户操作: {sub}'}, 400)
                            return
                    except AuthError as e:
                        self._json({'error': e.message, 'code': e.code}, 400)
                        return
                    self._json({'ok': True, 'users': server.auth.list_users()})
                    return

                # === 报警确认 ===
                if path == '/api/alarm/ack':
                    aid = str(body.get('id', ''))
                    note = str(body.get('note', ''))
                    acked = getattr(server, '_alarm_acks', None)
                    if acked is None:
                        acked = server._alarm_acks = {}
                    sess = server.auth.who(self._token())
                    acked[aid] = {'by': (sess or {}).get('username') or 'anonymous',
                                  'at': time.time(), 'note': note}
                    self._json({'ok': True, 'acked': len(acked)})
                    return

                # --- 控制 ---
                # ★ 所有控制动作都要 try/except 兜住：抛穿的异常会被 socketserver
                #   打印堆栈并**直接断开连接**，前端只能看到"网络错误"，
                #   而真实原因往往是可解释的业务前置条件（最典型：没加载工序就 start）。
                if path.startswith('/ctl/'):
                    parts = path.split('/')
                    if len(parts) < 4:
                        self._json({'error': 'bad path'}, 400)
                        return
                    try:
                        ch, action = int(parts[2]), parts[3]
                    except ValueError:
                        self._json({'error': f'通道号非法: {parts[2]}'}, 400)
                        return
                    try:
                        if action == 'start':
                            # ★ 2026-11-10（J：P2 选定工步启动）：body 可带
                            #   {"index": 0 基下标} ⇒ 本次运行直接从该步开始。
                            #   坏参 ⇒ 400（对照 seek 先例）；下标越界由执行器抛
                            #   ValueError ⇒ 落到下方 except 409 如实回报，不带着错下标开工。
                            _idx = None
                            if body.get('index') is not None:
                                try:
                                    _idx = int(body['index'])
                                except (TypeError, ValueError):
                                    self._json({'error': f'index 必须是整数，收到: {body.get("index")!r}'}, 400)
                                    return
                            supervisor.start_channel(ch, from_index=_idx)
                            # ★ WP5 报告登记簿的 started_at = **开工墙钟**（不是报告生成时刻）。
                            #   只在真的转 RUNNING 时记（start 失败/没载工序不会走到这行）。
                            #   resume 不重记 —— 续跑还是同一次运行。
                            _ex = supervisor._executors.get(ch)
                            if _ex is not None and _ex.state == 'RUNNING':
                                server._run_started_at[ch] = \
                                    datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                        elif action == 'stop':
                            supervisor.stop_channel(ch)
                        elif action == 'pause':
                            supervisor.pause_channel(ch)
                        elif action == 'resume':
                            supervisor.resume_channel(ch)
                        elif action == 'advance':
                            # ★ 2026-11-09（审计 H1）：推进**只在 PAUSED 生效**；未推进
                            #   如实回 advanced=false+原因（对照 capture 的 409 先例：
                            #   不假装成功），前端不再对自动步/未开工谎报"已推进"。
                            _adv = supervisor.advance_channel(ch)
                            self._json({'ok': True, 'advanced': _adv['advanced'],
                                        'reason': _adv['reason']})
                            return
                        elif action == 'seek':
                            # ★ 2026-11-10（J：P2 选步 + 点「下一步」抓当前数据）：
                            #   body {"index": 0 基下标}。跳转前原子抓取被离开步的实测值。
                            #   前置不满足/越界 ⇒ 409 + 原因（对照 capture 的 409 先例）；
                            #   坏参 ⇒ 400。
                            _idx = body.get('index')
                            try:
                                _idx = int(_idx)
                            except (TypeError, ValueError):
                                self._json({'error': f'index 必须是整数，收到: {_idx!r}'}, 400)
                                return
                            _sk = supervisor.seek_channel(ch, _idx)
                            if not _sk.get('ok'):
                                self._json({'error': _sk.get('error', '跳转失败')}, 409)
                                return
                            _cap = _sk.get('captured') or {}
                            self._json({'ok': True, 'from': _sk['from'],
                                        'to': _sk['to'],
                                        'captured': {k: (v or {}).get('value')
                                                     for k, v in _cap.items()}})
                            return
                        elif action == 'capture':
                            # ★ 手动抓取本步实测值（照 标准试验台 Loop-4）。
                            #   ★ 不受理时**如实 409**，不假装成功 ——
                            #     "抓了但空的"记录比没有更糟（报告会缺值而无人察觉）。
                            if not supervisor.capture_channel(ch):
                                self._json({'error': '当前没有可抓取的测试点'
                                                     '（未开工 / 未载工序 / 通道不存在）'}, 409)
                                return
                        elif action == 'abort':
                            supervisor.abort_channel(ch, body.get('reason', ''))
                        else:
                            self._json({'error': f'unknown action: {action}'}, 400)
                            return
                    except Exception as e:
                        self._json({'error': f'{action} 失败：{e}'}, 409)
                        return
                    self._json({'ok': True})

                elif path == '/api/start_all':
                    try:
                        supervisor.start_all()
                    except Exception as e:
                        self._json({'error': f'启动失败：{e}（提示：先在 P3 为通道加载工序）'}, 409)
                        return
                    # ★ WP5：整站开工同样记开工墙钟（只对真转 RUNNING 的通道）
                    _now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    for _ch, _ex in supervisor._executors.items():
                        if _ex.state == 'RUNNING':
                            server._run_started_at[_ch] = _now
                    self._json({'ok': True})
                elif path == '/api/stop_all':
                    try:
                        supervisor.stop_all()
                    except Exception as e:
                        self._json({'error': f'停止失败：{e}'}, 409)
                        return
                    self._json({'ok': True})

                # --- 工序 ---
                elif path == '/api/procedure/load':
                    f = body.get('file', '')
                    idx = self._int_param(body, 'index', 0)
                    if idx is self._BAD:
                        return
                    # ★ 可选 channel：给了就只加载该通道（P1 卡上的「载工序」），
                    #   不给就全通道。**不另开第二条加载路径** —— 两处漂移是反复踩的坑。
                    ch = body.get('channel')
                    try:
                        full = confined_file(server._procedures_dir, f, '.json')
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    if not os.path.isfile(full):
                        self._json({'error': f'not found: {f}'}, 404)
                        return
                    try:
                        if ch is None:
                            supervisor.load_procedure_for_all(full, idx)
                        else:
                            ci = self._int_param(body, 'channel', 0)
                            if ci is self._BAD:
                                return
                            supervisor.load_procedure_for_channel(full, idx, ci)
                    except RuntimeError as e:
                        self._json({'error': str(e)}, 409)
                        return
                    except (ValueError, IndexError) as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'loaded': f, 'index': idx, 'channel': ch})
                elif path == '/api/procedure/save':
                    f, data = body.get('file', ''), body.get('data')
                    idx = self._int_param(body, 'index', 0)
                    if idx is self._BAD:
                        return
                    if not f or not data:
                        self._json({'error': 'file and data required'}, 400)
                        return
                    if not isinstance(data, dict):
                        self._json({'error': f'data 必须是工序对象(dict)，收到 {type(data).__name__}。'
                                             f'（传数组会写坏文件，已拒绝）'}, 400)
                        return
                    try:
                        server._write_procedure(f, idx, data)
                        self._json({'ok': True, 'file': f, 'index': idx})
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                elif path == '/api/procedure/new':
                    new_id = body.get('id', 'new-procedure')
                    try:
                        fname = confined_file(server._procedures_dir, str(new_id) + '.json', '.json')
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    src = body.get('copy_from')
                    if src:
                        cidx = self._int_param(src, 'index', 0)
                        if cidx is self._BAD:
                            return
                        d = server._read_procedure(src.get('file'), cidx)
                        if d is None:
                            self._json({'error': 'source not found'}, 404); return
                        d = json.loads(json.dumps(d))  # deepcopy
                        d.setdefault('meta', {})['procedure_id'] = new_id
                    else:
                        d = {'meta': {'procedure_id': new_id, 'equipment': supervisor.machine_id,
                                      'description': new_id},
                             'mode': 'AUTO', 'parameter_links': {}, 'paragraphs': []}
                    fname = os.path.basename(fname)
                    server._write_procedure(fname, 0, d)
                    self._json({'ok': True, 'file': fname})
                elif path == '/api/procedure/delete':
                    f = body.get('file', '')
                    try:
                        p = confined_file(server._procedures_dir, f, '.json')
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    if os.path.isfile(p):
                        os.remove(p); self._json({'ok': True})
                    else:
                        self._json({'error': 'not found'}, 404)

                # --- 通道 ---
                elif path == '/api/channels/save':
                    rows = body.get('channels', [])
                    if not isinstance(rows, list):
                        self._json({'error': f'channels 必须是数组，收到 {type(rows).__name__}'}, 400)
                        return
                    try:
                        server._write_channels(
                            rows, (server.auth.who(self._token()) or {}).get('username', ''))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'count': len(rows)})
                elif path == '/api/channels/add':
                    ch = body.get('channel', {})
                    if not isinstance(ch, dict):
                        self._json({'error': f'channel 必须是对象，收到 {type(ch).__name__}'}, 400)
                        return
                    rows = server._read_channels()
                    rows.append(ch)
                    try:
                        server._write_channels(
                            rows, (server.auth.who(self._token()) or {}).get('username', ''))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'count': len(rows)})
                elif path == '/api/channels/delete':
                    name = body.get('name', '')
                    rows = [r for r in server._read_channels() if r.get('通道名') != name]
                    try:
                        server._write_channels(
                            rows, (server.auth.who(self._token()) or {}).get('username', ''))
                    except ValueError as e:
                        # 典型：要删的是最后一个通道 → 拒绝写成空表
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'count': len(rows)})

                # --- 报告（P5） ---
                elif path == '/api/report/generate':
                    ci = self._int_param(body, 'channel', 0)
                    if ci is self._BAD:
                        return
                    fn = server.generate_test_report(ci)
                    if fn:
                        self._json({'ok': True, 'file': fn, 'url': '/reports/' + fn})
                    else:
                        self._json({'error': '该通道暂无判定数据（先跑一次测试）'}, 400)
                elif path == '/api/report/cal':
                    try:
                        fn = server.generate_cal_report(body)
                    except ValueError as e:
                        # 计量可追溯闸门未过（缺标准器信息 / 无标定点）
                        self._json({'error': str(e)}, 400)
                        return
                    if not fn:
                        self._json({'error': '通道不存在或参数缺失'}, 400)
                        return
                    resp = {'ok': True, 'file': fn, 'url': '/reports/' + fn}
                    warn = server.cal_equipment_warning(
                        (body.get('cal_equipment_due') or '').strip())
                    if warn:
                        resp['warning'] = warn
                    self._json(resp)
                elif path == '/api/report/delete':
                    f = body.get('file', '')
                    try:
                        p = confined_file(server._reports_dir, f, '.html')
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    if os.path.isfile(p):
                        os.remove(p)
                        self._json({'ok': True})
                    else:
                        self._json({'error': 'not found'}, 404)

                # --- 阈值配置（P8 的一部分） ---
                elif path == '/api/thresholds/save':
                    data = body.get('thresholds')
                    ok, why = validate_thresholds_payload(data)
                    if not ok:
                        self._json({'error': why}, 400)
                        return
                    # ★★ 就是历史上**被覆盖且无备份**的那一个（docs/04 第十三轮 #26）
                    backup_tools.snapshot(server._thresholds_file, reason='thresholds')
                    tmp = server._thresholds_file + '.tmp'
                    with io.open(tmp, 'w', encoding='utf-8') as f:
                        json.dump(data, f, ensure_ascii=False, indent=2)
                    os.replace(tmp, server._thresholds_file)
                    # ★ 2026-11-10 Gemini 体检 H2（如实上报，不谎报已生效）：
                    #   运行中的执行器只在构造时装载一次阈值/安全限值（executor
                    #   __init__）⇒ 本保存**不影响正在跑的工位**。热切安全限值属
                    #   安全语义变更，是否支持运行中重载留需求方裁定；当前口径 =
                    #   明确告诉操作员何时生效，界面不得假装已切换。
                    self._json({'ok': True,
                                 'note': '已保存。运行中的工位沿用旧限值，'
                                         '重启服务或热切档案后生效。'})

                # --- 设备接入（新设备档案） ---
                elif path == '/api/profiles/new':
                    try:
                        target = profile_tools.create_profile(
                            server.profiles_dir,
                            body.get('name'), body.get('description', ''),
                            body.get('machine_id', 'M1'), body.get('channels', 1),
                            body.get('profile_name', ''))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    rep = profile_tools.validate_profile(target)
                    self._json({'ok': True, 'name': os.path.basename(target),
                                'path': target, 'validation': rep})

                elif path == '/api/profiles/save':
                    try:
                        prof = profile_tools.save_identity(
                            server.profiles_dir, body.get('name'), body)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    target = os.path.join(server.profiles_dir,
                                          profile_tools.validate_name(body.get('name')))
                    self._json({'ok': True, 'profile': prof,
                                'validation': profile_tools.validate_profile(target)})

                elif path == '/api/profiles/reload':
                    # ★★ 载入 → 校验 → 应用（运行中生效，不需重启）。
                    #   与 `/activate` 的分工：
                    #     activate = 写标记（**下次启动**用哪份）
                    #     reload   = **现在**就换过去（同时写标记，保持一致）
                    try:
                        res = server.reload_profile(body.get('name'),
                                                    body.get('machine_id'))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    except Exception as e:                    # noqa: BLE001
                        self._json({'error': f'换档案失败：{e}'}, 500)
                        return
                    # 标记一并写上：否则"现在切过去了、重启又回来"，
                    # 操作员会以为切换没生效（比不做更迷惑）。
                    note = ''
                    try:
                        profile_tools.write_active(server.profiles_dir,
                                                   server.config_dir, res['name'])
                    except ValueError as e:
                        note = f'（注意：已运行中切换，但**标记未写入**，重启会回到原档案：{e}）'
                    except Exception as e:                    # noqa: BLE001
                        # ★★ 2026-10-08 修（Gemini 扫描 + 验真）：这里必须捕 **Exception**。
                        #   ★ 原实现只捕 `ValueError` ⇒ 写标记文件时的 **OSError**
                        #     （磁盘满 / 无权限 / 目录被占）会一路冒到最外层 ⇒ 返回 **500**。
                        #   ★ 而此刻**档案已经在内存里换完了**（上面的 `reload_profile`
                        #     已经拆掉旧执行器、建好新执行器）⇒ 操作员看到 500 会认为
                        #     "切换失败"，实际系统已经切过去了 —— **界面在说一件不成立的事**，
                        #     这是本项目最忌讳的形态（与"审计先回响应后落盘"同一类）。
                        #   ★ 正确做法：写标记失败**只降级成 note**（如实告诉操作员
                        #     "已切过去、但重启会回到原档案"），不改变"切换已成功"这个事实。
                        note = (f'（注意：已运行中切换，但**标记未写入**，'
                                f'重启会回到原档案：{type(e).__name__}: {e}）')
                    self._json({'ok': True, **res, 'note': note})

                elif path == '/api/profiles/activate':
                    try:
                        name = profile_tools.write_active(
                            server.profiles_dir, server.config_dir, body.get('name'))
                    except ValueError as e:
                        # ★ fail-closed：校验不过的档案不许被标成"当前档案"
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'active': name,
                                'note': '已记为当前档案；运行中的实例不换档案，'
                                        '下次启动生效'})

                # --- 通道定义（设备接入：按 通用台架 这类已闭环档案做范例） ---
                elif path == '/api/profiles/channels/save':
                    name = str(body.get('name') or '')
                    rows = body.get('channels')
                    if not isinstance(rows, list):
                        self._json({'error': f'channels 必须是数组，收到 '
                                             f'{type(rows).__name__}'}, 400)
                        return
                    try:
                        server.write_channels_of(
                            name, rows, (server.auth.who(self._token()) or {}).get('username', ''))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'name': name, 'count': len(rows)})

                elif path == '/api/profiles/channels/copy':
                    # ★ 以已闭环档案为**范例**：整表复制到目标档案，供逐条核对修改。
                    #   框架只搬运，不判断这些寄存器/系数对本设备是否成立 ——
                    #   界面必须提示"必须按本设备资料核对"，不能让人以为复制完就能用。
                    name = str(body.get('name') or '')
                    src = str(body.get('from') or '')
                    if not src:
                        self._json({'error': '缺少 from（范例档案名）'}, 400)
                        return
                    try:
                        rows = server.read_channels_of(src)
                        if not rows:
                            self._json({'error': f'范例档案 {src} 没有通道数据行'}, 400)
                            return
                        server.write_channels_of(
                            name, rows, (server.auth.who(self._token()) or {}).get('username', ''))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'name': name, 'from': src,
                                'count': len(rows),
                                'warning': '寄存器地址/系数等全部按范例档案原样复制，'
                                           '必须逐条按本设备资料核对后才能使用'})

                # --- 设备配置整份复制（P12：接入一台设备要把阈值/计算/回路/工序一起带过来） ---
                elif path == '/api/profiles/config/copy':
                    name = str(body.get('name') or '')
                    src = str(body.get('from') or '')
                    if not src:
                        self._json({'error': '缺少 from（范例档案名）'}, 400)
                        return
                    try:
                        res = profile_tools.copy_device_config(server.profiles_dir,
                                                               name, src)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, **res})

                # --- 模拟器故障注入（演示/自检：把每个工位令牌色都造出来看） ---
                elif path == '/api/sim/fault':
                    # ★★ 安全边界（这条比功能重要）：**只在 simulated 驱动下允许**。
                    #    真机上一旦能被远程"注入故障"，就等于给现场埋了个假数据开关 ——
                    #    所以这里 fail-closed：非模拟驱动一律 400，且说明原因。
                    drv = str(getattr(server, 'driver_type', '') or '')
                    if drv != 'simulated':
                        self._json({'error': f'当前驱动为 {drv or "未知"}，'
                                             '故障注入只在 simulated（模拟器）下可用'}, 400)
                        return
                    ch = body.get('channel')
                    mode = str(body.get('mode') or '')
                    try:
                        ch = int(ch)
                    except (TypeError, ValueError):
                        self._json({'error': 'channel 必须是整数'}, 400)
                        return
                    ex = (server.sup._executors or {}).get(ch)
                    if ex is None:
                        self._json({'error': f'CH{ch} 不存在'}, 400)
                        return
                    d = getattr(ex, '_driver', None)
                    if d is None:
                        self._json({'error': f'CH{ch} 还没有驱动实例'}, 400)
                        return
                    try:
                        if mode == 'offline':
                            d.set_offline()
                        elif mode == 'online':
                            d.set_online()
                        elif mode == 'value':
                            name = str(body.get('name') or '')
                            if not name:
                                self._json({'error': 'mode=value 需要 name（通道名）'}, 400)
                                return
                            d.set_value(name, body.get('value'))
                        else:
                            self._json({'error': 'mode 只支持 offline/online/value'}, 400)
                            return
                    except Exception as exc:                       # noqa: BLE001
                        self._json({'error': f'注入失败：{exc}'}, 400)
                        return
                    self._json({'ok': True, 'channel': ch, 'mode': mode})

                # --- 工位定义（P12：拖拽定义"哪个工位显示哪些通道"） ---
                elif path == '/api/profiles/stations/save':
                    # ★ 校验不过 ⇒ 400 且**一个字节都不写**：未知通道名会被拒（fail-closed），
                    #   工位 id 重复/名称为空/档案名穿越同样被拒。前端把 error 原样显示出来
                    #   —— 这类错误必须是"看得见、可修"的，不能静默放过。
                    name = str(body.get('name') or '')
                    try:
                        res = profile_tools.save_stations(
                            server.profiles_dir, name, body.get('stations'))
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'name': name, 'count': res['count']})

                # --- 设备接入 2.0：积木库 / devices.json 预览与编译 / 硬件发现与在线点测 ---
                elif path == '/api/catalog/devices/save':
                    from framework import device_compiler as _dc
                    proj_cat = os.path.join(
                        os.path.dirname(os.path.abspath(server.profiles_dir)),
                        'catalog', 'devices')
                    try:
                        saved = _dc.save_catalog_device(proj_cat, body)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'item': saved})

                elif path in ('/api/profiles/devices/preview', '/api/profiles/devices/save'):
                    from framework import device_compiler as _dc
                    name = str(body.get('name') or '')
                    if not name:
                        self._json({'error': '缺少 name（档案名）'}, 400)
                        return
                    repo_cat = _dc.default_catalog_dir(
                        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                    proj_cat = os.path.join(
                        os.path.dirname(os.path.abspath(server.profiles_dir)),
                        'catalog', 'devices')
                    cat_dirs = [repo_cat]
                    if os.path.realpath(proj_cat) != os.path.realpath(repo_cat):
                        cat_dirs.append(proj_cat)
                    dcfg = {
                        'schema_version': int(body.get('schema_version', 2) or 2),
                        'buses': body.get('buses') if isinstance(body.get('buses'), list) else [],
                        'devices': body.get('devices') if isinstance(body.get('devices'), list) else [],
                    }
                    try:
                        pdir = profile_tools._profile_dir(server.profiles_dir, name)
                        if not os.path.isdir(pdir):
                            raise ValueError(f'档案 {name} 不存在')
                        if path.endswith('/preview'):
                            res = _dc.compile_devices_preview(pdir, dcfg, cat_dirs)
                            self._json({'name': name, 'ok': res['ok'],
                                        'validation': res['validation'],
                                        'diff': res.get('diff', {}),
                                        'polls_count': len(res.get('polls', [])),
                                        'generated_count': res.get('generated_count', 0)})
                        else:
                            compile_now = bool(body.get('compile', True))
                            res = _dc.save_and_compile_devices(
                                pdir, dcfg, cat_dirs, compile_now=compile_now)
                            self._json({'name': name, **res,
                                        'validation': profile_tools.validate_profile(pdir)})
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return

                elif path == '/api/hardware/scan_modbus':
                    from framework.driver_multibus import scan_modbus_rtu
                    busy = [c for c, s in (supervisor.get_all_status() or {}).items()
                            if s.get('state') in ('RUNNING', 'PAUSED')]
                    if busy:
                        self._json({'error': f'工位 CH{busy[0]} 正在作业/暂停，禁止扫描串口以免抢占总线'}, 409)
                        return
                    port = str(body.get('port') or '').strip()
                    if not port:
                        self._json({'error': '缺少串口名 port（如 COM3）'}, 400)
                        return
                    try:
                        res = scan_modbus_rtu(
                            port=port,
                            baudrate=int(body.get('baudrate', 9600) or 9600),
                            parity=str(body.get('parity', 'N') or 'N'),
                            start_slave=int(body.get('start_slave', 1) or 1),
                            end_slave=int(body.get('end_slave', 16) or 16),
                            timeout_s=float(body.get('timeout_s', 0.15) or 0.15),
                        )
                    except (ValueError, Exception) as e:
                        self._json({'error': f'扫描失败：{e}'}, 400)
                        return
                    self._json({'ok': True, **res})

                elif path == '/api/hardware/probe':
                    from framework.driver_multibus import probe_device_channel
                    bus_cfg = body.get('bus') if isinstance(body.get('bus'), dict) else {}
                    dev_cfg = body.get('device') if isinstance(body.get('device'), dict) else {}
                    ch_cfg = body.get('channel') if isinstance(body.get('channel'), dict) else {}
                    is_sim = (str(dev_cfg.get('mode', 'live') or 'live').lower() == 'simulated'
                              or str(bus_cfg.get('protocol', '') or '').lower() in ('simulated', 'sim'))
                    if not is_sim:
                        busy = [c for c, s in (supervisor.get_all_status() or {}).items()
                                if s.get('state') in ('RUNNING', 'PAUSED')]
                        if busy:
                            self._json({'error': f'工位 CH{busy[0]} 正在作业/暂停，禁止真实硬件在线点测'}, 409)
                            return
                    try:
                        res = probe_device_channel(
                            bus_cfg=bus_cfg,
                            dev_cfg=dev_cfg,
                            ch_cfg=ch_cfg,
                            action=str(body.get('action', 'read') or 'read'),
                            value=body.get('value'),
                            pulse_ms=int(body.get('pulse_ms', 0) or 0),
                            confirm_write=bool(body.get('confirm_write', False)),
                        )
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json(res)

                # --- Phase 2：可视化测试流程编排 / CSV 导入 / 单步试跑 ---
                elif path == '/api/profiles/procedures/import_csv':
                    from framework import procedure_builder as _pb
                    csv_text = str(body.get('csv_text') or '')
                    try:
                        steps = _pb.csv_to_steps(csv_text)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'ok': True, 'steps': steps, 'count': len(steps)})

                elif path == '/api/profiles/procedures/save':
                    from framework import procedure_builder as _pb
                    name = str(body.get('name') or '')
                    if not name:
                        self._json({'error': '缺少 name（档案名）'}, 400)
                        return
                    try:
                        pdir = profile_tools._profile_dir(server.profiles_dir, name)
                        if not os.path.isdir(pdir):
                            raise ValueError(f'档案 {name} 不存在')
                        res = _pb.save_profile_procedure(
                            pdir,
                            meta=body.get('meta') or {},
                            steps=body.get('steps') or [],
                            mode=str(body.get('mode') or 'AUTO'),
                        )
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'name': name, **res,
                                'validation': profile_tools.validate_profile(pdir)})

                elif path == '/api/profiles/procedures/delete':
                    from framework import procedure_builder as _pb
                    name = str(body.get('name') or '')
                    pid = str(body.get('procedure_id') or '')
                    if not name or not pid:
                        self._json({'error': '缺少 name 或 procedure_id'}, 400)
                        return
                    try:
                        pdir = profile_tools._profile_dir(server.profiles_dir, name)
                        if not os.path.isdir(pdir):
                            raise ValueError(f'档案 {name} 不存在')
                        res = _pb.delete_profile_procedure(pdir, pid)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json({'name': name, **res})

                elif path == '/api/profiles/procedures/dry_run':
                    from framework import procedure_builder as _pb
                    name = str(body.get('name') or '')
                    mode = str(body.get('mode') or 'simulated').lower()
                    if not name:
                        self._json({'error': '缺少 name（档案名）'}, 400)
                        return
                    if mode == 'live':
                        if body.get('auto_safe') is False:
                            self._json({'error': '真机单步试跑禁止关闭安全态自动复位（auto_safe 必须为 true）'}, 400)
                            return
                        busy = [c for c, s in (supervisor.get_all_status() or {}).items()
                                if s.get('state') in ('RUNNING', 'PAUSED')]
                        if busy:
                            self._json({'error': f'工位 CH{busy[0]} 正在作业/暂停，禁止真机单步试跑'}, 409)
                            return
                    try:
                        pdir = profile_tools._profile_dir(server.profiles_dir, name)
                        if not os.path.isdir(pdir):
                            raise ValueError(f'档案 {name} 不存在')
                        res = _pb.dry_run_step(
                            pdir,
                            step=body.get('step') or {},
                            mode=mode,
                            confirm_write=bool(body.get('confirm_write', False)),
                            settle_ms=int(body.get('settle_ms', 100) or 0),
                            auto_safe=True if mode == 'live' else bool(body.get('auto_safe', True)),
                        )
                    except (ValueError, Exception) as e:
                        self._json({'error': str(e)}, 400)
                        return
                    self._json(res)

                elif path == '/api/branding/save':
                    from framework import backup as _bk
                    app_title = str(body.get('app_title') or '').strip()[:80] or 'BenchFlow ATE 测控平台'
                    brand_name = str(body.get('brand_name') or '').strip()[:32] or 'BenchFlow'
                    report_header = str(body.get('report_header') or '').strip()[:120]
                    default_theme = str(body.get('default_theme') or 'dark').strip().lower()
                    if default_theme not in ('dark', 'light'):
                        self._json({'error': 'default_theme 仅允许 dark / light'}, 400)
                        return
                    cfg = {
                        'app_title': app_title,
                        'brand_name': brand_name,
                        'report_header': report_header,
                        'default_theme': default_theme,
                    }
                    os.makedirs(server.config_dir, exist_ok=True)
                    bp = os.path.join(server.config_dir, 'branding.json')
                    tmp = bp + '.tmp'
                    with io.open(tmp, 'w', encoding='utf-8') as f:
                        json.dump(cfg, f, ensure_ascii=False, indent=2)
                    if os.path.isfile(bp):
                        _bk.snapshot(bp, reason='branding')
                    os.replace(tmp, bp)
                    self._json({'ok': True, **cfg})

                # --- 受试件登记（P1 卡片① / P2 顶部同源） ---
                elif path == '/api/battery/register':
                    ch = self._int_param(body, 'channel', 0)
                    if ch is self._BAD:
                        return
                    if ch < 0 or ch >= supervisor.num_channels:
                        self._json({'error': f'通道 {ch} 超出范围（0..'
                                             f'{supervisor.num_channels - 1}）'}, 400)
                        return
                    opts = server.battery_options()
                    amdt = str(body.get('amdt') or opts.get('default_amdt') or '')
                    # ★ 构型必须在 profile 声明过：没声明的构型算不出终止电压，
                    #   若放行就会退化成"构型写了但判定依据没变"的假配置。
                    if opts['amdt_options'] and amdt not in opts['amdt_options']:
                        self._json({'error': f'未知电池构型 {amdt}（可选：'
                                             f'{opts["amdt_options"]}）'}, 400)
                        return
                    stop_v = resolve_stop_voltage(server.thresholds_cfg().get('cmm_limits')
                                                  or {}, amdt)
                    if stop_v is None:
                        self._json({'error': f'构型 {amdt} 没有声明放电终止电压'
                                             f'（profile 的 cmm_limits.'
                                             f'discharge_stop_v_by_amdt）'}, 400)
                        return
                    actor = (server.auth.who(self._token()) or {}).get('username', '')
                    # --- 件号绑定（WP5，可选字段）：件号↔工序自动映射 ---
                    # ★ fail-closed 且**在登记动作之前**：给了件号但档案件号表里没有
                    #   ⇒ 拒绝整单，且**不许产生任何副作用**（电池不能已登记、
                    #   终止电压已切换、而响应却是 400 —— 半生效比不生效危险）。
                    #   宁可不登记，不能"件号没对上、工序还是上一件的"（测错件比不测危险）。
                    part = str(body.get('part_number') or '').strip()
                    entry = None
                    if part:
                        entry = server._resolve_part_number(part)
                        if not entry:
                            self._json({'error': f'未知件号 {part}：档案件号表'
                                                 f'（part_numbers.json）里没有，拒绝登记'},
                                        400)
                            return
                    try:
                        rec = server.batteries.register(ch, body.get('serial'), amdt,
                                                       stop_v, actor=actor)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    supervisor.apply_stop_voltage(ch, stop_v)
                    resp = {'ok': True, **rec}
                    if entry:
                        server._part_bindings[str(ch)] = {
                            'part_number': part,
                            'procedure_id': entry['procedure_id'],
                            'serial': str(body.get('serial') or ''),
                            'updated_at': datetime.datetime.now().isoformat(timespec='seconds'),
                            'updated_by': actor,
                        }
                        server._save_part_bindings()
                        resp['part_number'] = part
                        resp['procedure_id'] = entry['procedure_id']
                        # 空闲工位（非 RUNNING/PAUSED）且还没载工序 ⇒ 自动载入对应工序
                        # ★ 执行器是**懒创建**的：没动过的工位没有执行器实例，
                        #   必须 _get_or_create（只查 _executors 会"查无此人"而漏载入）
                        proc_loaded = False
                        ex = supervisor._get_or_create_executor(ch)
                        if ex is not None and ex.state not in ('RUNNING', 'PAUSED') \
                                and not getattr(ex, '_procedure', None):
                            found = server._find_procedure(entry['procedure_id'])
                            if found is None:
                                resp['note'] = (f'件号存在，但工序 '
                                                f'{entry["procedure_id"]} 不在档案 '
                                                f'procedures/ 里（映射表与工序集不同步）')
                            else:
                                try:
                                    supervisor.load_procedure_for_channel(
                                        found[0], found[1], ch)
                                    proc_loaded = True
                                except Exception as e:  # noqa: BLE001
                                    resp['note'] = f'工序自动载入失败：{e}'
                        resp['procedure_loaded'] = proc_loaded
                    self._json(resp)

                elif path == '/api/battery/clear':
                    ch = self._int_param(body, 'channel', 0)
                    if ch is self._BAD:
                        return
                    if ch < 0 or ch >= supervisor.num_channels:
                        self._json({'error': f'通道 {ch} 超出范围'}, 400)
                        return
                    # ★ 2026-11-10 Gemini 体检：clear 返回 False = 跨档案登记
                    #   （本档案下不可见、不可删）⇒ 如实 409，不得再往下
                    #   apply_stop_voltage / 清件号（那是对**本档案**的副作用）。
                    existed = server.batteries.clear(ch)
                    if not existed:
                        self._json({'ok': False,
                                    'error': '本档案下该通道没有登记可清除'
                                              '（跨档案登记不删）'}, 409)
                        return
                    # 清登记 ⇒ 终止电压回到机型配置默认（不能留着上一件受试件的值）
                    supervisor.apply_stop_voltage(ch, None)
                    # ★ 件号绑定一并清（WP5）：清登记还留着件号，
                    #   下一件受试件上来会"带着上一件的工序"开工 —— 测错件。
                    if str(ch) in server._part_bindings:
                        del server._part_bindings[str(ch)]
                        server._save_part_bindings()
                    self._json({'ok': True})

                # --- 标定（P6） ---
                elif path == '/api/calibration/apply':
                    # 把校准结果写回 channels.csv 的 CAL 字段
                    rows = server._read_channels()
                    chname = body.get('channel', '')
                    hit = 0
                    for r in rows:
                        if r.get('通道名') == chname:
                            for k_src, k_dst in (('model_num', '仪表型号'),
                                                 ('serial_num', '序列号'),
                                                 ('manufacturer', '制造商'),
                                                 ('tol_type', '容差类型'),
                                                 ('tol_value', '容差值'),
                                                 ('cal_days', '校准周期天')):
                                if body.get(k_src) is not None:
                                    r[k_dst] = str(body[k_src])
                            hit += 1
                    if hit:
                        server._write_channels(
                            rows, (server.auth.who(self._token()) or {}).get('username', ''))
                        self._json({'ok': True, 'updated': hit})
                    else:
                        self._json({'error': f'通道 {chname} 不存在'}, 404)

                # --- 标定台账（WP1）：P6 ⑤ 步处置，提交式生效 ---
                # 载荷：{channel, mode: as_found|new|verify_only,
                #        primary_standard:{serial,model,due},
                #        points:[{stimulus,measured,as_found},...],
                #        tolerance:{type,value}（mode=new 必填）,
                #        instrument:{model,serial,manufacturer,grade,cal_tolerance},
                #        cal_date}
                # 动作链（★ 2026-11-09 独立终审 F7：旧口径"同一拍完成，不存在
                # '改了没生效'的中间态"为过度承诺——与 409 分支矛盾 ⇒ 改如实口径）：
                #   **台账落账为准**；归档 HTML 在台账行登记**之后**才渲染落盘
                #   （F3：台账闸门 400 拒绝时 reports/ 不留孤儿 HTML）；通道表
                #   回写 / 执行器内存刷新失败**显式 409 上报，不静默**。
                #   顺序：预检（通道存在/机型装载/点位归一）→ 台账+点位落盘
                #   → 归档 HTML（不覆盖）→ 通道表回写（非 verify_only）
                #   → 运行中执行器内存刷新（新容差立即参与判定）。
                elif path == '/api/calibration/commit':
                    chname = str(body.get('channel') or '').strip()
                    if not chname:
                        self._json({'error': '缺少 channel'}, 400)
                        return
                    rows = server._read_channels()
                    chrow = next((r for r in rows if r.get('通道名') == chname), None)
                    if not chrow:
                        self._json({'error': f'通道 {chname} 不存在'}, 404)
                        return
                    operator = (server.auth.who(self._token()) or {}).get('username', '')
                    # ① 先算归档名（不覆盖：重名加后缀）—— 只**预留名字**，不建文件
                    name = server.cal.next_report_name(chname,
                                                       str((body.get('instrument') or {}).get('serial') or ''))
                    # 预检（无副作用、不建文件）：机型装载 + 点位归一
                    try:
                        from framework.channel import load_channels_for_machine
                        chs = load_channels_for_machine(server._channels_csv, server.machine_id)
                        ch = chs.get(chname)
                        if not ch:
                            self._json({'error': f'通道 {chname} 未装载（通道表与机型不匹配）'}, 400)
                            return
                        norm_pts = []
                        for p in body.get('points') or []:
                            if not isinstance(p, dict):
                                raise ValueError(f'标定点必须是对象，收到 {type(p).__name__}')
                            norm_pts.append({k: p.get(k) for k in
                                             ('stimulus', 'measured', 'as_found',
                                              'deviation', 'passed')})
                        if not norm_pts:
                            raise ValueError('没有标定点数据，拒绝落账')
                    except ValueError as e:
                        self._json({'error': f'归档报告渲染失败：{e}'}, 400)
                        return
                    # ② 台账 + 点位落盘（fail-closed 闸门在 ledger.commit 内）
                    # ★ 2026-11-09 独立终审 F3：归档 HTML 挪到台账行登记**之后**
                    #   渲染落盘 —— 原顺序先渲染：400 台账闸门拒绝后 reports/ 留
                    #   孤儿 HTML（无台账行引用）。被拒路径此时只预留了名字、
                    #   未创建任何文件 ⇒ 无需清理。
                    try:
                        row = server.cal.commit(
                            channel=chrow, operator=operator,
                            primary_standard=body.get('primary_standard') or {},
                            points=body.get('points') or [],
                            mode=str(body.get('mode') or 'as_found'),
                            tolerance=body.get('tolerance'),
                            instrument=body.get('instrument'),
                            cal_date=body.get('cal_date'),
                            report_file=name)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    # ③ 归档 HTML 渲染 + 落盘（台账行已登记；渲染失败 = 显式 409）
                    try:
                        from framework.recorder import Reporter
                        rp = Reporter(server._reports_tpl)
                        chd = {'name': ch.name, 'description': ch.description,
                               'unit': ch.unit, 'low_range': ch.low_range,
                               'high_range': ch.high_range,
                               'model_num': ch.model_num, 'serial_num': ch.serial_num,
                               'manufacturer': ch.manufacturer,
                               'tol_type': ch.tol_type, 'tol_value': ch.tol_value,
                               'cal_days': ch.cal_days}
                        ps = body.get('primary_standard') or {}
                        rp.generate_cal_report(
                            chd, norm_pts, operator=operator,
                            cal_equipment_id=str(ps.get('serial') or ''),
                            cal_equipment_due=str(ps.get('due') or ''),
                            output_path=server.cal.report_path(name))
                    except ValueError as e:
                        # 失败路径保证不留文件：若已建名且留下半成品，清理之
                        try:
                            _p = server.cal.report_path(name)
                            if os.path.isfile(_p):
                                os.remove(_p)
                        except OSError:
                            pass
                        self._json(
                            {'error': f'台账已落账，但归档报告渲染失败：{e}'}, 409)
                        return
                    # ②b 报告登记簿（WP5）：归档名 + 点位结论，与 /api/report/cal 同钩子
                    #   （commit 自己渲染归档、不走 generate_cal_report，钩子不能漏在这里）
                    _pts = (server.cal.list_points(row['cal_id']) or [{}])[0].get('points') or []
                    _passed = [p['passed'] for p in _pts if p.get('passed') is not None]
                    _verdict = ('PASS' if _passed and all(_passed)
                                else 'FAIL' if any(v is False for v in _passed)
                                else 'UNKNOWN')
                    server._record_report('cal', name,
                                          part_number='', started_at='',
                                          verdict=_verdict)
                    # ③ 通道表回写（verify_only = 只验证不调整，一列不写）
                    #   只写"载荷里给了值"的列 —— 没给的保持原值（见 helper 说明）。
                    written = 0
                    mode = row['mode']
                    if mode != 'verify_only':
                        inst = body.get('instrument') or {}
                        updates = {}
                        for col, key in (('仪表型号', 'model'), ('序列号', 'serial'),
                                         ('制造商', 'manufacturer'),
                                         # 标定 5 列里的"仪表格级/校准允差"（B8：0/68 填写的那两列）
                                         ('仪表格级', 'grade'),
                                         ('校准允差', 'cal_tolerance')):
                            if inst.get(key) not in (None, ''):
                                updates[col] = inst.get(key)
                        if mode == 'new':
                            tol = body.get('tolerance') or {}
                            if tol.get('type') not in (None, ''):
                                updates['容差类型'] = tol.get('type')
                            if tol.get('value') is not None:
                                updates['容差值'] = tol.get('value')
                            if tol.get('cal_days') is not None:
                                updates['校准周期天'] = tol.get('cal_days')
                        if updates:
                            try:
                                written = server._apply_channel_cal_fields(
                                    chname, updates, operator)
                            except ValueError as e:
                                self._json(
                                    {'error': f'台账已落，但通道表回写失败：{e}'}, 409)
                                return
                    self._json({'ok': True, 'cal_id': row['cal_id'],
                                'mode': mode, 'next_due': row['next_due'],
                                'report_file': name,
                                'report_url': f'/reports/cal/{name}',
                                'channels_written': written})

                # --- 标定到期告警确认（ack，CalWarnings.txt 同形三列） ---
                elif path == '/api/calibration/ack':
                    target = str(body.get('cal_id') or body.get('channel') or '').strip()
                    actor = (server.auth.who(self._token()) or {}).get('username', '')
                    try:
                        line = server.cal.acknowledge(target, actor)
                    except ValueError as e:
                        self._json({'error': str(e)}, 400)
                        return
                    now = datetime.datetime.now().isoformat(timespec='seconds')
                    server._cal_ack[target] = {'by': actor, 'at': now}
                    self._json({'ok': True, 'ack_line': line})

                else:
                    self._json({'error': 'not found', 'path': path}, 404)

            # ============ 静态文件 ============
            def _serve_help_doc(self, name):
                """/help/<file>：当前档案目录下的扁平文档（T3 规程查看器）。

                顺序 = 语义：
                  ① 扩展名白名单（.pdf/.html/.htm/.txt/.png/.jpg）之外 → **400**
                     （白名单兼访问边界：档案里的 .json/.csv 一律读不出）；
                  ② 圈定校验：先走 confined_file（/reports/cal 既有做法）；
                     它被拒的**唯一**情形是 stem 含 CJK（confined_file 命名约定
                     只许 ASCII）⇒ 回退等价圈定：单一路径元素（禁目录/..）+
                     realpath commonpath 必须在档案目录内 —— 安全边界完全相同，
                     只放宽"命名约定"（现场规程文档是中文名的常态，R3 不臆造
                     命名规则，但路由不能对中文文件先天失明）；
                  ③ 文件不存在 → **404**（前端 fail-soft 探测依赖此语义）。
                匿名可读（与 /reports/cal 同档：帮助文档是现场参考资料）。
                """
                # 前端 encodeURIComponent（中文文件名 → %XX 序列）⇒ 先解码再查
                name = unquote(str(name or '').strip())
                ext = os.path.splitext(name)[1].lower()
                if ext not in _HELP_DOC_EXT:
                    self._json({'error': f'不支持的文档扩展名 {ext or "（空）"}'
                                         f'（白名单：pdf/html/htm/txt/png/jpg）'}, 400)
                    return
                try:
                    fpath = confined_file(server.profile_dir, name, ext)
                except ValueError:
                    if not name or name in ('.', '..') or '/' in name or '\\' in name:
                        self._json({'error': '文件名不得包含目录'}, 400)
                        return
                    base = os.path.realpath(server.profile_dir)
                    fpath = os.path.realpath(os.path.join(base, name))
                    if os.path.commonpath((base, fpath)) != base:
                        self._json({'error': '文件路径越界'}, 400)
                        return
                if not os.path.isfile(fpath):
                    self.send_response(404)
                    self.end_headers()
                    return
                with open(fpath, 'rb') as f:
                    body = f.read()
                self.send_response(200)
                self.send_header('Content-Type', _HELP_DOC_CT[ext])
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _serve_from(self, base_dir, fname):
                """从指定目录服务文件（用于 /reports/ 等非 web 目录）"""
                try:
                    fpath = confined_file(base_dir, fname, '.html')
                except ValueError:
                    self.send_response(404); self.end_headers(); return
                if not os.path.isfile(fpath):
                    self.send_response(404); self.end_headers(); return
                ext = os.path.splitext(fpath)[1].lower()
                ct = {'.html': 'text/html', '.htm': 'text/html', '.css': 'text/css',
                      '.js': 'application/javascript', '.json': 'application/json',
                      '.png': 'image/png', '.csv': 'text/csv'}.get(ext, 'application/octet-stream')
                with open(fpath, 'rb') as f:
                    body = f.read()
                self.send_response(200)
                self.send_header('Content-Type', f'{ct}; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _serve_file(self, fname):
                fpath = os.path.join(server.web_dir, fname)
                if not os.path.isfile(fpath):
                    self.send_response(404); self.end_headers(); return
                ext = os.path.splitext(fname)[1].lower()
                ct = {'.html': 'text/html', '.css': 'text/css', '.js': 'application/javascript',
                      '.json': 'application/json', '.png': 'image/png', '.ico': 'image/x-icon',
                      '.woff2': 'font/woff2', '.svg': 'image/svg+xml'}.get(ext, 'text/plain')
                with open(fpath, 'rb') as f:
                    body = f.read()
                self.send_response(200)
                self.send_header('Content-Type', f'{ct}; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        # ★ 默认只绑回环：这个 HTTP 接口是**无鉴权**的，能启动/停止/中止试验。
        #   绑 0.0.0.0 = 同网段任何一台机器都能操作台架。要远程访问就显式开 --host 0.0.0.0，
        #   并且必须清楚自己在把控制权交给整个局域网（标准试验台 是控制网物理隔离的）。
        try:
            self._httpd = _StrictHTTPServer((self.host, self.port), Handler)
        except OSError as e:
            print(f'[FATAL] 端口 {self.port} 绑定失败：{e}')
            print(f'        很可能已有一个 ATS922 实例在跑（本服务禁用了端口复用，不会静默共存）。')
            print(f'        处理：先结束旧进程，或换 --port。')
            # ★★ 第 29 轮修：**退出码必须与"配置问题"区分开**。
            #   ★ 缺陷形态（本轮实测踩到）：这里原先 `SystemExit(2)`，而 `src/main.py`
            #     的 fail-closed 分支（档案不存在 / 标记悬空）**也是 2** ⇒
            #     服务启动器只能把 2 解释成"档案不存在 / 标记悬空"，
            #     于是**端口被占**被报成"去改档案" —— **错误的诊断比没有诊断更坏**：
            #     操作员会去 P12 折腾档案，而真正要做的只是停掉旧进程。
            #   ★ 现在：**2 = 配置问题，3 = 端口被占**，启动器据此给不同的修法。
            raise SystemExit(3) from e
        # 端口传 0 ⇒ 由操作系统分配；测试要用真实端口，所以绑完回填。
        self.port = self._httpd.server_address[1]
        print(f'ATS922 UI Server listening on http://{self.host}:{self.port}')
        print(f'  审计日志: {self.audit.path}（append-only，链式校验）')
        if self.initial_password:
            print('  ' + '!' * 58)
            print(f'  ★ 首次启动：已创建管理员 admin，临时口令 **{self.initial_password}**')
            print(f'    请立即登录并修改（改完会自动删除 config/INITIAL_PASSWORD.txt）。')
            print('  ' + '!' * 58)
        else:
            info = self.auth.bootstrap_info()
            print(f'  用户 {info["user_count"]} 个'
                  + ('；有账号仍在使用初始口令' if info['must_change_any'] else ''))
        # 标定到期检查：开机查一次 + 每 warn_period_min 一次（WP1，标准试验台 WarnPeriod 等价）
        self._cal_daemon_stop = threading.Event()
        try:
            self.cal.refresh_due()
        except Exception as e:                               # noqa: BLE001
            print(f'[CAL-DUE] 开机到期检查异常：{e}')
        self._cal_daemon = threading.Thread(
            target=self._cal_daemon_loop, daemon=True, name='ATS922-CalDue')
        self._cal_daemon.start()
        if self.host not in ('127.0.0.1', 'localhost'):
            print(f'[WARN] 正在监听 {self.host}（非回环）：同网段任何主机都能访问该界面。')
        self._httpd.serve_forever()

    def stop(self):
        stop_ev = getattr(self, '_cal_daemon_stop', None)
        if stop_ev is not None:
            stop_ev.set()
        if self._httpd:
            self._httpd.shutdown()
