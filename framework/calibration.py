# -*- coding: utf-8 -*-
"""ATS922 标定台账（WP1，对标 标准试验台 Calibration 模块）。

对标口径（通用台架 项目证据，见 docs/15）：
  · 标准试验台 的 Calibration 表 319×19 列（Cal ID / Channel / Description / Serial# /
    Model# / Manufacturer / Cal Range / Tolerance Type(EGU|FS|RD) / Tolerance Value /
    Cal Date / Next Cal Due=+1yr / Operator / 主标准器 ID + 其到期日 …）
    ⇒ 本模块的双表台账 `ledger.json`（一次标定一行）+ `points.json`（点位全留痕）。
  · 标准试验台 每次标定落一份 `<通道>-<序列号> <时间>.html` 且不覆盖 ⇒
    归档目录 `reports/`，文件名含 UTC 戳，重名加 `-n` 后缀，**永不覆盖**。
  · 标准试验台 的 CalWarnings.txt 承认行是三列 `人,日期,时间` ⇒ `ack.log` 同形。
  · Verify Only（标准试验台 点位表 21.3% 为真）= 只验证不调整：写台账留痕，
    **不写** channels.csv 的任何列（LUT/参数一律不动）。

与 标准试验台 的关键差异（设计决定，已报 lead）：
  1. **提交式生效**：标准试验台 的校准结果要"退出模块"才生效；本框架的 commit 一经
     显式确认（HTTP 调用本身即确认动作，且过 `calib.cfg` 权限闸门），台账落行
     即为准。**台账落账为准**；归档/回写/内存刷新若失败，由上层（ui_server）
     显式 409 上报，**不静默**（★ 2026-11-09 独立终审 F7：旧文案"同一拍完成，
     不存在'改了但没生效'的中间态"为过度承诺，已改如实口径）。
  2. **通用台架 的"标定 LUT"= channels.csv 的容差三列 + 仪表身份列**（标量容差，
     没有逐点 LUT 的概念）；commit 按 mode 决定写哪些列，写完立即刷新运行中
     执行器的内存 Channel（judge 判定用的就是那份对象）。
  3. 档案差异进 profile（R4）：`profile.json` 的 `calibration` 段声明
     `warn_period_min`（到期检查周期，缺省 60 分钟）/ `due_lead_days`
     （临近窗口，WarnPeriod 等价物，缺省 30 天）/ `due_months`（缺省 12）。

本模块只做**数据与状态**，不发 HTTP、不碰 executor —— 上层（ui_server）负责
权限闸门与通道表写回，保持"台账不知道谁在操作、界面不知道数据怎么存"的边界。
"""
from __future__ import annotations

import calendar
import datetime
import io
import json
import os
import re
import threading
from typing import Optional

#: profile 缺 `calibration` 段时的框架默认值（R4：设备差异走档案，这里是兜底）。
DEFAULT_CAL_CFG = {
    'warn_period_min': 60,   # 到期检查周期（分钟）：开机查一次，之后每 N 分钟查一次
    'due_lead_days': 30,     # 临近窗口（WarnPeriod 等价物）：next_due 距今天 ≤ N 天 ⇒ warning
    'due_months': 12,        # next_due = cal_date + N 个月（标准试验台 缺省 +1 年）
}

#: commit 允许的处置方式。
#:   as_found     —— 按"发现时"状态记录（只留痕，不改容差列）
#:   new          —— 给出新容差并写回（容差三列 + 仪表身份列）
#:   verify_only  —— 标准试验台 的 Verify Only：只验证，**channels.csv 一列不写**
MODES = ('as_found', 'new', 'verify_only')

_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
#: 归档文件名安全化（序列号可能带空格/斜杠）：只留字母数字 . _ -
_SAFE_NAME_RE = re.compile(r'[^A-Za-z0-9._-]+')


def add_months(d: datetime.date, months: int) -> datetime.date:
    """日期加 N 个月（月末日截断：1/31 + 1 月 = 2/28|29）。"""
    m = d.month - 1 + int(months)
    y = d.year + m // 12
    m = m % 12 + 1
    return datetime.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _f(v, default=None):
    """容错的数值解析（CSV 里全是字符串）。"""
    if v is None or v == '':
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _safe_name(s: str) -> str:
    s = _SAFE_NAME_RE.sub('-', str(s or '').strip())
    return s.strip('-')[:48]


def _chan_view(ch) -> dict:
    """把 channels.csv 行（dict）或 Channel 对象归一成台账需要的视图。

    ★ 两种来源都要支持：ui_server 的 P6 流程手里是 CSV 行（中文键），
      测试里可能是 Channel 对象 —— 归一化放一处，后面不重复判断。
    """
    if isinstance(ch, dict):
        return {
            'name': str(ch.get('通道名') or '').strip(),
            'index': str(ch.get('通道号') or '').strip(),
            'description': str(ch.get('描述') or '').strip(),
            'unit': str(ch.get('工程单位') or '').strip(),
            'low': _f(ch.get('量程下限')),
            'high': _f(ch.get('量程上限')),
            'tol_type': str(ch.get('容差类型') or '').strip(),
            'tol_value': _f(ch.get('容差值')),
            'serial': str(ch.get('序列号') or '').strip(),
            'model': str(ch.get('仪表型号') or '').strip(),
            'manufacturer': str(ch.get('制造商') or '').strip(),
        }
    # framework.channel.Channel（或任何同形对象）
    return {
        'name': str(getattr(ch, 'name', '') or '').strip(),
        'index': str(getattr(ch, 'channel_index', '') or '').strip(),
        'description': str(getattr(ch, 'description', '') or '').strip(),
        'unit': str(getattr(ch, 'unit', '') or '').strip(),
        'low': _f(getattr(ch, 'low_range', None)),
        'high': _f(getattr(ch, 'high_range', None)),
        'tol_type': str(getattr(ch, 'tol_type', '') or '').strip(),
        'tol_value': _f(getattr(ch, 'tol_value', None)),
        'serial': str(getattr(ch, 'serial_num', '') or '').strip(),
        'model': str(getattr(ch, 'model_num', '') or '').strip(),
        'manufacturer': str(getattr(ch, 'manufacturer', '') or '').strip(),
    }


def norm_tol_type(t) -> str:
    """容差类型归一：EGU / FS / RD（channel.py 里是 %FS/%RD，台账列与 标准试验台 一致）。"""
    t = str(t or '').strip().lstrip('%').upper()
    return t if t in ('EGU', 'FS', 'RD') else ''


def point_verdict(measured, stimulus, tol_type: str, tol_value,
                  low, high):
    """单点判定 → (deviation, passed)。

    口径与 `Channel.check_tolerance` 一致（EGU=绝对值 / FS=满量程百分比 /
    RD=读数百分比）；读不到值或容差未声明 ⇒ passed=None（**未知不判 PASS**，
    同 judge.py 的非有限值闸门：编一个 PASS 比留空危险）。
    ★ RD 且读数为 0（2026-11-09 独立终审 F2 修订）：读数 m=0 而刺激 s≠0
      = 断线/坏表典型形态 ⇒ passed=None（**宁缺毋假**，不再编一个 PASS）；
      真零点（s=0 且 m=0，dev=0）仍判过。
      注：台账侧因此**严于**运行期判定通道 `Channel.check_tolerance` 的
      RD 零读口径（后者不在本次写域，未动）——计量证据宁缺毋假，
      运行判定维持原行为。
    """
    if measured is None or stimulus is None:
        return None, None
    try:
        m, s = float(measured), float(stimulus)
    except (TypeError, ValueError):
        return None, None
    dev = round(m - s, 6)
    if tol_value is None or not tol_type:
        return dev, None
    if tol_type == 'EGU':
        passed = abs(dev) <= tol_value
    elif tol_type == 'FS':
        span = abs((high or 0) - (low or 0))
        passed = abs(dev) <= span * tol_value / 100
    elif tol_type == 'RD':
        if m == 0:
            passed = None if s != 0 else True   # F2：断线形态不判 PASS；真零点仍过
        else:
            passed = abs(dev) <= abs(m) * tol_value / 100
    else:
        passed = None
    return dev, passed


class CalibrationLedger:
    """双表标定台账：ledger.json（一次标定一行）+ points.json（点位全留痕）。

    ★ 线程安全照 `BatteryRegistry` 的口径：RLock + 原子写（tmp + os.replace）；
      台账是**计量证据**，读侧（界面/到期检查）与写侧（commit）并发是常态。
    """

    def __init__(self, base_dir: str, profile: str = '', cfg: dict | None = None):
        self.base_dir = base_dir
        self.profile = profile
        cfg = dict(DEFAULT_CAL_CFG)
        cfg.update(cfg or {})
        self.warn_period_min = max(1, int(float(cfg.get('warn_period_min', 60))))
        self.due_lead_days = max(0, int(float(cfg.get('due_lead_days', 30))))
        self.due_months = max(1, int(cfg.get('due_months', 12)))
        self.ledger_path = os.path.join(base_dir, 'ledger.json')
        self.points_path = os.path.join(base_dir, 'points.json')
        self.reports_dir = os.path.join(base_dir, 'reports')
        self.ack_path = os.path.join(base_dir, 'ack.log')
        # ★ 2026-11-09 独立终审 F6：acked 的**目标**旁路表（ack.log 行是
        #   标准试验台 同形三列 人,日期,时间，无目标列——格式已被 e2e S1-16
        #   钉死不可变）。旁路表与 ack.log 同源落盘，服务重启后可重建
        #   界面"已确认"状态，不再纯内存分叉。
        self.ack_map_path = os.path.join(base_dir, 'ack_map.json')
        self._lock = threading.RLock()
        self._rows: list = []
        self._points: list = []
        self._load()
        self.last_check: Optional[dict] = None   # 最近一次到期检查（含时间戳）

    # ---------- 装载 / 保存 ----------

    def _quarantine(self, path: str) -> str:
        """坏文件**改名留证**而不是静默丢弃（台账是计量证据，丢不得）。"""
        bad = f'{path}.corrupt-{datetime.datetime.now():%Y%m%d%H%M%S}'
        try:
            os.replace(path, bad)
            return bad
        except OSError:
            return path

    def _load(self):
        for path, holder in ((self.ledger_path, 'rows'), (self.points_path, 'points')):
            if not os.path.isfile(path):
                continue
            try:
                with io.open(path, encoding='utf-8') as f:
                    data = json.load(f)
                if not isinstance(data, list):
                    raise ValueError('不是数组')
            except (json.JSONDecodeError, ValueError, OSError) as e:
                bad = self._quarantine(path)
                print(f'[CAL] 台账 {path} 损坏（{e}），已隔离到 {bad}，从空表重建')
                data = []
            setattr(self, f'_{holder}', data)
        try:
            os.makedirs(self.base_dir, exist_ok=True)
            os.makedirs(self.reports_dir, exist_ok=True)
        except OSError:
            pass   # 只读环境：读功能仍可用，写时再报错

    def _save(self):
        """两表原子落盘（调用方须持锁）。"""
        for path, data in ((self.ledger_path, self._rows),
                           (self.points_path, self._points)):
            tmp = path + '.tmp'
            with io.open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)

    # ---------- 归档 HTML（不覆盖） ----------

    def next_report_name(self, channel: str, serial: str) -> str:
        """归档名 `<通道>-<序列号>_<UTC戳>Z.html`；重名加 `-n` 后缀，**永不覆盖**。

        ★ 标准试验台 的口径：每次标定一份 HTML、按时间命名、历史不覆盖 ——
          事后对账要能同时看到"改前"和"改后"两份。
        ★ 与 标准试验台 的一处可见差异：标准试验台 的名字用**空格**分隔（`CH1-123 2026…html`），
          本框架的静态服务走 `path_safety.confined_file`（白名单
          `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`，**不含空格**）⇒ 空格文件会 404。
          用 `_` 替空格，其余口径（通道-序列号 + UTC 戳 + 不覆盖）逐字对齐。
        """
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M%S')
        stem = f'{channel}-{_safe_name(serial) or "no-serial"}_{stamp}Z'
        name = stem + '.html'
        i = 1
        while os.path.exists(os.path.join(self.reports_dir, name)):
            name = f'{stem}-{i}.html'
            i += 1
        return name

    def report_path(self, report_file: str) -> str:
        return os.path.join(self.reports_dir, report_file)

    # ---------- commit（P6 ⑤ 步处置的落账动作） ----------

    def commit(self, *, channel, operator: str, primary_standard: dict,
               points: list, mode: str = 'as_found',
               tolerance: dict | None = None, instrument: dict | None = None,
               cal_date: str | None = None, report_file: str = '') -> dict:
        """落一次标定：**台账行 + 点位表 + （调用方已写的）归档名**。

        :raises ValueError: 任一 fail-closed 闸门未过（原因直接可显示给操作员）。
        :returns: 新台账行（dict）。

        ★ 偏差与判定**服务端重算**：客户端传来的 deviation/passed 一律不信
          （R3 同款逻辑 —— 界面算的和台账存的是两回事时，以台账为准）。
        """
        mode = str(mode or '').strip().lower()
        if mode not in MODES:
            raise ValueError(
                f'处置方式必须是 {"/".join(MODES)}，收到 {mode!r}')
        ch = _chan_view(channel)
        if not ch['name']:
            raise ValueError('缺少通道名')
        if not str(operator or '').strip():
            raise ValueError('缺少操作员：标定记录必须能落到人')
        operator = str(operator).strip()

        # ---- 主标准器（两级追溯：被测件 ← 主标准器 ← 它的到期日）----
        ps = primary_standard or {}
        std_serial = str(ps.get('serial') or '').strip()
        std_model = str(ps.get('model') or '').strip()
        std_due = str(ps.get('due') or '').strip()
        if not std_serial:
            raise ValueError('缺少主标准器编号：没有它这份标定不可追溯')
        if not _DATE_RE.match(std_due):
            raise ValueError(f'主标准器到期日格式应为 YYYY-MM-DD，收到 {std_due!r}')
        try:
            std_due_d = datetime.date.fromisoformat(std_due)
        except ValueError as e:
            raise ValueError(f'主标准器到期日非法：{std_due!r}') from e
        today = datetime.date.today()
        if std_due_d < today:
            raise ValueError(
                f'主标准器已于 {std_due} 到期（已超期 {(today - std_due_d).days} 天）'
                f'—— 用超期标准器标定不允许，先送检标准器')

        # ---- 点位 ----
        if not isinstance(points, list) or not points:
            raise ValueError('没有标定点数据，拒绝落账')
        tol_type = tol_value = None
        if mode == 'new':
            if not isinstance(tolerance, dict):
                raise ValueError('mode=new 必须带 tolerance（type/value）')
            tol_type = norm_tol_type(tolerance.get('type'))
            tol_value = _f(tolerance.get('value'))
            if not tol_type:
                raise ValueError(
                    f'新容差类型必须是 EGU/FS/RD，收到 {str(tolerance.get("type"))!r}')
            if tol_value is None or tol_value < 0:
                raise ValueError(f'新容差值必须是非负数，收到 {tolerance.get("value")!r}')
        else:
            tol_type = norm_tol_type(ch['tol_type'])
            tol_value = ch['tol_value']

        points_out = []
        for i, p in enumerate(points):
            if not isinstance(p, dict):
                raise ValueError(f'第 {i + 1} 个标定点不是对象（收到 {type(p).__name__}）')
            stimulus = _f(p.get('stimulus'))
            measured = _f(p.get('measured'))
            as_found = _f(p.get('as_found'))
            dev, passed = point_verdict(measured, stimulus, tol_type, tol_value,
                                        ch['low'], ch['high'])
            points_out.append({
                'index': i,
                'stimulus': stimulus,
                'tolerance_type': tol_type,
                'tolerance_value': tol_value,
                'as_found': as_found if as_found is not None else measured,
                'deviation': dev,
                'as_left': measured,   # 处置后的最终读数（P6 未单列 As Left 输入前的口径）
                'passed': passed,
            })
        if not any(p['as_left'] is not None for p in points_out):
            raise ValueError('所有标定点都缺实测值，台账将无有效数据，拒绝落账')

        # ---- cal_date / next_due / cal_id ----
        cal_date_s = str(cal_date or '').strip() or today.isoformat()
        if not _DATE_RE.match(cal_date_s):
            raise ValueError(f'cal_date 格式应为 YYYY-MM-DD，收到 {cal_date_s!r}')
        cal_date_d = datetime.date.fromisoformat(cal_date_s)
        next_due = add_months(cal_date_d, self.due_months)

        inst = instrument or {}
        with self._lock:
            seq = sum(1 for r in self._rows if r.get('cal_date') == cal_date_s) + 1
            cal_id = f'CAL-{cal_date_d:%Y%m%d}-{seq:03d}'
            row = {
                'cal_id': cal_id,
                # --- 标准试验台 Calibration 19 列的 通用台架 同构映射 ---
                'channel': ch['name'],
                'physical_channel': ch['index'],
                'description': ch['description'],
                'serial_num': str(inst.get('serial') or ch['serial']),
                'model_num': str(inst.get('model') or ch['model']),
                'manufacturer': str(inst.get('manufacturer') or ch['manufacturer']),
                # channels.csv 的"仪表格级/校准允差"两列（B8：目前 0/68 填写）
                'instrument_grade': str(inst.get('grade') or ''),
                'cal_tolerance_text': str(inst.get('cal_tolerance') or ''),
                'cal_lower_range': ch['low'],
                'cal_upper_range': ch['high'],
                'cal_units': ch['unit'],
                'tolerance_type': tol_type,
                'tolerance_value': tol_value,
                'cal_date': cal_date_s,
                'next_due': next_due.isoformat(),
                'operator': operator,
                # 两级追溯：主标准器是嵌套对象（它的型号与到期日）
                'primary_standard': {'serial': std_serial,
                                     'model': std_model, 'due': std_due},
                # Verify Only（标准试验台 点位表同名字段）
                'verify_only': (mode == 'verify_only'),
                'mode': mode,
                # 归档 HTML（调用方在 commit 前渲染好，这里只记名字）
                'report_file': str(report_file or ''),
                'created_at': datetime.datetime.now().isoformat(timespec='seconds'),
            }
            self._rows.append(row)
            self._points.append({
                'cal_id': cal_id,
                'channel': ch['name'],
                'cal_date': cal_date_s,
                'operator': operator,
                'verify_only': (mode == 'verify_only'),
                'primary_standard': row['primary_standard'],
                'points': points_out,
            })
            self._save()
        return row

    # ---------- 读侧 ----------

    def list_rows(self) -> list:
        with self._lock:
            return list(self._rows)

    def list_points(self, cal_id: str = '') -> list:
        with self._lock:
            if not cal_id:
                return list(self._points)
            return [p for p in self._points if p.get('cal_id') == cal_id]

    def latest_per_channel(self) -> dict:
        with self._lock:
            latest = {}
            for r in self._rows:
                ch = r.get('channel') or ''
                if not ch:
                    continue
                prev = latest.get(ch)
                if prev is None or r.get('created_at', '') >= prev.get('created_at', ''):
                    latest[ch] = r
            return latest

    def due_status(self, today: datetime.date | None = None) -> dict:
        """到期状态（开机与周期性检查用；测试可注入 today）。

        ★ 每通道只看**最新一次**标定（历史行仍是证据，但不是"当前有效期"）。
        状态：overdue（已过期）/ warning（≤ due_lead_days 天）/ ok / unknown。
        """
        today = today or datetime.date.today()
        latest = self.latest_per_channel()
        warnings = []
        for ch in sorted(latest):
            r = latest[ch]
            nd = str(r.get('next_due') or '')
            state, days = 'unknown', None
            if _DATE_RE.match(nd):
                try:
                    days = (datetime.date.fromisoformat(nd) - today).days
                except ValueError:
                    days = None
                if days is not None:
                    if days < 0:
                        state = 'overdue'
                    elif days <= self.due_lead_days:
                        state = 'warning'
                    else:
                        state = 'ok'
            if state in ('overdue', 'warning'):
                warnings.append({'cal_id': r.get('cal_id', ''),
                                 'channel': ch, 'next_due': nd,
                                 'state': state, 'days_left': days})
        return {
            'warnings': warnings,
            'latest': {ch: {'cal_id': r.get('cal_id', ''),
                            'cal_date': r.get('cal_date', ''),
                            'next_due': r.get('next_due', '')}
                       for ch, r in latest.items()},
            'config': {'warn_period_min': self.warn_period_min,
                       'due_lead_days': self.due_lead_days,
                       'due_months': self.due_months},
        }

    def refresh_due(self, today: datetime.date | None = None) -> dict:
        """跑一轮到期检查：算状态 + 打日志事件（线程与测试共用同一入口）。"""
        st = self.due_status(today)
        self.last_check = {'at': datetime.datetime.now().isoformat(timespec='seconds'),
                           **st}
        for w in st['warnings']:
            print(f"[CAL-DUE] {w['state']} 通道 {w['channel']} 标定 {w['cal_id']} "
                  f"next_due={w['next_due']}（剩 {w['days_left']} 天）")
        return st

    # ---------- 告警确认（ack，CalWarnings.txt 同形三列） ----------

    def known_targets(self) -> set:
        with self._lock:
            return {r.get('cal_id', '') for r in self._rows} | \
                   {r.get('channel', '') for r in self._rows}

    def acknowledge(self, target: str, actor: str) -> str:
        """确认一条到期告警 → 追加 `人,日期,时间` 一行（标准试验台 同形）。

        ★ fail-closed：目标必须是台账里存在的 cal_id 或通道名 ——
          对不存在的记录"确认"没有意义，且会让 ack 日志混入无法对账的行。
        """
        target = str(target or '').strip()
        actor = str(actor or '').strip()
        if not target:
            raise ValueError('缺少确认目标（cal_id 或通道名）')
        if not actor:
            raise ValueError('缺少确认人：确认必须能落到人')
        if target not in self.known_targets():
            raise ValueError(f'标定记录 {target} 不存在（只许确认台账里有的记录）')
        now = datetime.datetime.now()
        line = f'{actor},{now:%Y-%m-%d},{now:%H:%M:%S}'
        try:
            os.makedirs(self.base_dir, exist_ok=True)
        except OSError:
            pass
        with io.open(self.ack_path, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
        # ★ F6：同拍把"目标 → 人/时刻"追加进旁路表（append-only + 原子写，
        #   与 ack.log 行一一对应）。旁路表写失败不阻塞 ack 本身——
        #   ack.log 行仍是主证据，至多重启后该条 acked 状态需再确认一次。
        self._append_ack_map(target, actor, now)
        return line

    def _append_ack_map(self, target: str, actor: str, now: datetime.datetime):
        with self._lock:
            entries = []
            if os.path.isfile(self.ack_map_path):
                try:
                    with io.open(self.ack_map_path, encoding='utf-8') as f:
                        data = json.load(f)
                    if isinstance(data, list):
                        entries = data
                except (json.JSONDecodeError, ValueError, OSError):
                    entries = []
            entries.append({'target': target, 'by': actor,
                            'at': now.isoformat(timespec='seconds')})
            tmp = self.ack_map_path + '.tmp'
            with io.open(tmp, 'w', encoding='utf-8') as f:
                json.dump(entries, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.ack_map_path)

    def read_ack_map(self) -> dict:
        """读旁路表重建 target → {'by','at'}（**同目标取最新一条**）。

        ★ 2026-11-09 独立终审 F6：服务初始化用它重建 `_cal_ack` ——
          ack.log 行不带目标列（三列格式已冻结），旁路表是其等价读取函数。
          文件缺失/损坏 ⇒ 空 dict（读侧永不炸服务，同 `_load` 纪律）。
        """
        if not os.path.isfile(self.ack_map_path):
            return {}
        try:
            with io.open(self.ack_map_path, encoding='utf-8') as f:
                data = json.load(f)
        except (json.JSONDecodeError, ValueError, OSError):
            return {}
        if not isinstance(data, list):
            return {}
        out: dict = {}
        for e in data:
            if not isinstance(e, dict):
                continue
            t = str(e.get('target') or '').strip()
            at = str(e.get('at') or '')
            if not t or not at:
                continue
            prev = out.get(t)
            if prev is None or at >= str(prev.get('at') or ''):
                out[t] = {'by': str(e.get('by') or ''), 'at': at}
        return out

    def read_ack_log(self, limit: int = 50) -> list:
        if not os.path.isfile(self.ack_path):
            return []
        try:
            with io.open(self.ack_path, encoding='utf-8') as f:
                lines = [ln.strip() for ln in f if ln.strip()]
        except OSError:
            return []
        return lines[-max(1, int(limit)):]
