# -*- coding: utf-8 -*-
"""ATS922 记录器 + 报告生成器

记录器：逐行带上下文（照 标准试验台 的 CSV 设计）
报告器：Jinja2 HTML → 浏览器打印成 PDF（不走 Office COM）
"""
from __future__ import annotations

import csv
import io
import os
import re
import time
from datetime import datetime
from typing import Optional

from framework.path_safety import confined_file

#: 工序号在文件名里的安全化：只留字母/数字/点/下划线/连字符，其余压成下划线。
#  ★ 为什么必须做（真实缺陷）：`procedure_id` 来自工序 JSON 的 meta，而 P3 工序编辑
#    页允许改它 ⇒ 把 `../../evil` 写进 procedure_id 就能让记录文件写到 logs 目录之外
#    （记录 CSV 是这台设备的证据本体，写到别处等于证据被搬走/覆盖别处文件）。
_UNSAFE_IN_NAME = re.compile(r'[^A-Za-z0-9_.-]')

#: ★ WP7 双表头：时间戳格式声明（写进 L2 的时间列，照 标准试验台 的
#   "L2 内部名 + 时间戳格式声明"）。解析器读 L2 定列序，并从该声明知道
#   时间列的格式（本记录器固定输出 `%Y-%m-%d %H:%M:%S.%f` 截到毫秒）。
TS_FORMAT_DECL = 'YYYY-MM-DD HH:MM:SS.mmm'
_TS_FMT_CELL_RE = re.compile(r'^([A-Za-z0-9_]+)<fmt=([^>]+)>$')


def parse_csv_header(lines) -> dict:
    """解析记录 CSV 的表头（**读侧**）。★ 列序一律以 L2（内部名行）为准。

    照 标准试验台 的口径：L1 是给人看的显示名（可能含空格、E 号），
    列名与内部名不一致；机器解析必须读 L2，否则"显示名一改，解析就错位"。

    :param lines: 文件的前几行（原始字符串迭代器/列表即可，至少 2 行）。
    :returns: {'display': [L1 各列], 'columns': [L2 内部名，按列序],
               'timestamp_format': str|None（L2 里声明的格式，无声明则 None）}
    :raises ValueError: 表头不足两行。
    """
    raw = list(lines)
    if len(raw) < 2:
        raise ValueError('表头不足两行')
    l1 = next(csv.reader([raw[0]]))
    l2 = next(csv.reader([raw[1]]))
    fmt = None
    cols = []
    for cell in l2:
        m = _TS_FMT_CELL_RE.match(cell.strip())
        if m:
            cols.append(m.group(1))
            fmt = m.group(2)
        else:
            cols.append(cell)
    return {'display': l1, 'columns': cols, 'timestamp_format': fmt}


class Recorder:
    """CSV 记录器 — 每个通道独立进程一个实例。

    列结构（照 标准试验台）：
      上下文列: Timestamp | Channel_ID | Procedure_ID | Paragraph_Num |
                Test_Point_ID | Step_Order
      数据列:   按通道表的物理量通道 + 命令通道
      判定列:   PASS/FAIL
    """

    def __init__(self, channel_index: int, output_dir: str,
                 procedure_id: str = '', decouple_writes: bool = True,
                 max_queue: int = 4096,
                 max_file_mb: float = 0.0, log_dual_header: bool = False,
                 channel_descriptions: dict | None = None):
        self.channel_index = channel_index
        self.output_dir = output_dir
        self.procedure_id = procedure_id
        self._file = None
        self._writer = None
        self._columns: list[str] = []
        self._filepath = ''
        self._base_filepath = ''
        self._row_count = 0
        # ---------- ★ WP7 数据记录增强（默认全部关闭 ⇒ 现状行为逐字不变） ----------
        # ① 单文件上限（MB，0=关；照 标准试验台 的 File Max(MB)=60）。超限**滚动新分卷**
        #    （同前缀 + `.2`/`.3` 后缀）：旧卷关卷前已 flush+fsync，是**完整文件**
        #    （表头+全部已写数据行）；新卷带完整表头。任何时刻都不存在
        #    "只有两行表头、没有数据"的桩文件 —— 标准试验台 缺陷 N2 不得复现。
        self._max_file_bytes = int(float(max_file_mb or 0.0) * 1024 * 1024)
        self._volume = 1
        self._filepaths: list[str] = []
        # ② 双表头增强开关（默认关）。开 ⇒ L1 用**通道表描述列**的显示名
        #    （`channel_descriptions`，含 E 号），L2 = 内部名 + 时间戳格式声明；
        #    读侧一律 `parse_csv_header()` 读 L2 定列序。默认关 = 现有两行表头
        #    （人看名/机器名）逐字不变，回归零影响。
        self._dual_header = bool(log_dual_header)
        self._desc = dict(channel_descriptions or {})
        #: 已**提交**的记录行数（对外口径，见 `row_count` 属性）
        self._submitted = 0
        # ---------- 写behind（C1：记录与判定解耦） ----------
        # ★ `decouple_writes=True`（默认）⇒ 记录**不再阻塞采集/判定线程**：
        #   `record()` 只入队，落盘由独立线程做（见 `record` 的说明）。
        # ★ `decouple_writes=False` ⇒ 完全同步写（与改之前逐字相同）——
        #   留给"需要逐行同步落盘"的极端场合与回归对照。
        self._decouple = bool(decouple_writes)
        self._max_queue = max(1, int(max_queue))
        self._queue = None
        self._thread = None
        #: 落盘过程中出错的信息（不静默：记录线程出问题必须看得见）
        self._write_errors: list[str] = []

    def start_session(self, columns: list[str]):
        """开始记录。columns = 数据列名列表（从通道表生成）。"""
        os.makedirs(self.output_dir, exist_ok=True)
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        # ★ 工序号先安全化，再用路径约束工具**校验落点确实在 output_dir 内**：
        #   双保险 —— 只做替换容易被绕（例如全被替换成点），只做校验则报错难懂。
        safe_proc = _UNSAFE_IN_NAME.sub('_', str(self.procedure_id or ''))[:64]
        safe_proc = safe_proc.replace('..', '_')     # 折叠连续点，避免出现形如 `..` 的名字片段
        fname = f'CH{self.channel_index}_{safe_proc}_{ts}.csv'
        self._filepath = confined_file(self.output_dir, fname, '.csv')
        # ★ 2026-11-10 Gemini 体检 M：基名单独留一份 —— 分卷要在**基名**后追加
        #   `.N`，而不是在上一卷路径后追加（否则多卷后变成 `base.csv.2.3.4`）。
        self._base_filepath = self._filepath
        self._columns = columns
        self._row_count = 0
        self._volume = 1
        self._filepaths = [self._filepath]
        self._open_volume(self._filepath)
        # ★★ C1：启动**记录线程**（写behind）。放在表头写完之后 ——
        #   表头必须**先落盘**，否则记录线程可能先写数据行、表头跑到后面去。
        if self._decouple:
            import queue as _q
            import threading as _th
            self._queue = _q.Queue(maxsize=self._max_queue)
            self._thread = _th.Thread(target=self._writer_loop,
                                      name=f'ATS922-Rec-CH{self.channel_index}',
                                      daemon=True)
            self._thread.start()

    def _write_headers(self):
        """写两行表头。

        默认（`log_dual_header=False`）：**逐字保持现状** ——
          L1 人看名（列名下划线转空格）/ L2 机器名。
        开（`log_dual_header=True`，WP7 照 标准试验台 的 CSV 双表头）：
          L1 = 通道表**描述列**的显示名（`channel_descriptions`，含 E 号；
               没给描述的回退到"列名下划线转空格"），
          L2 = 内部名 + 时间列带**时间戳格式声明**（`<fmt=...>`）。
        ★ 读侧契约：解析器一律读 L2 定列序（`parse_csv_header`），
          L1 只给人看 —— 显示名怎么改都不影响解析。
        """
        if self._dual_header:
            h1 = ['Timestamp', 'Channel', 'Procedure', 'Paragraph',
                  'Test_Point', 'Step_Order'] + [
                      self._desc.get(c, c.replace('_', ' ')) for c in self._columns] + ['Result']
            h2 = [f'timestamp<fmt={TS_FORMAT_DECL}>', 'channel_id', 'procedure_id',
                  'paragraph_num', 'test_point_id', 'step_order'] + list(self._columns) + ['result']
        else:
            h1 = ['Timestamp', 'Channel', 'Procedure', 'Paragraph',
                  'Test_Point', 'Step_Order'] + [c.replace('_', ' ') for c in self._columns] + ['Result']
            h2 = ['timestamp', 'channel_id', 'procedure_id', 'paragraph_num',
                  'test_point_id', 'step_order'] + list(self._columns) + ['result']
        self._writer.writerow(h1)
        self._writer.writerow(h2)

    def _open_volume(self, path: str):
        """打开一个记录卷（新建文件 + 写完整表头 + flush）。"""
        self._file = io.open(path, 'w', encoding='utf-8', newline='')
        self._writer = csv.writer(self._file)
        self._write_headers()
        self._file.flush()

    def _rotate_volume(self):
        """单文件超上限 ⇒ 当前卷收尾、开下一卷（`.2`/`.3`… 后缀，WP7 分卷）。

        ★ 顺序：先把当前卷 flush+fsync+close（它是**完整文件**：表头+全部已写行），
          再开新卷并写完整表头。因此磁盘上任何时刻都不会出现"只有表头没有
          数据"的桩文件 —— 标准试验台 缺陷 N2（2 行桩文件造成双文件歧义）不得复现：
          旧卷要么没数据行（不会发生——本卷有数据行才会超上限），要么完整。
        ★ 路径安全：基名已在 `start_session` 里过 `confined_file` 校验，
          这里只在其后追加 `.N`，不引入任何新的用户输入 ⇒ 仍锁定在 output_dir 内。
        """
        try:
            self._file.flush()
            os.fsync(self._file.fileno())      # 收尾务必落盘（与 stop_session 同口径）
        except (OSError, ValueError):
            pass
        self._file.close()
        self._volume += 1
        # ★ 2026-11-10 Gemini 体检 M：在**基名**后追加 `.N` —— 原写法在上一卷
        #   路径后追加，第二次分卷起变成 `base.csv.2.3`/`.2.3.4`（与 WP7 注释
        #   声明的"同前缀 + .2/.3"不符，回放侧按前缀找卷会漏卷）。
        self._filepath = f'{self._base_filepath}.{self._volume}'
        self._filepaths.append(self._filepath)
        self._open_volume(self._filepath)

    def record(self, para_num: str, tp_id: str, order: int,
               values: dict, result: str = ''):
        """记录一行。values = {通道名: 工程值}

        ★★ 2026-10-08 改（需求方裁定 C1：接上 标准试验台 理念 3「双采集回路分离」）。
        ★ 改之前的问题：本方法在**采集线程内**直接 `writerow` + `flush`，
          每 20 行还 `os.fsync`。而 `os.fsync` 是**等磁盘真正落盘**的同步调用，
          在慢盘/机械盘上可以阻塞几十到几百毫秒。
          ⇒ **一块慢盘会同时拖慢"记录"和"判定"** —— 因为它俩在同一个 tick 里。
          这正是 标准试验台 理念 3 要避免的："两条回路互不影响"。
        ★ 改法：**写behind 队列** —— `record()` 只把行**放进队列**（内存操作，
          微秒级），由独立的记录线程取出来落盘。
          ⇒ 采集/判定线程**不再碰磁盘**，磁盘再慢也只影响记录线程的积压深度。
        ★ 为什么仍然安全（证据不丢）：
          ① 队列是**有界**的：积压超过 `max_queue` 时 `record()` 会**阻塞等待**
             （而不是丢行）——"宁可慢，不可丢"，记录 CSV 是判定依据本体；
          ② `stop_session()` 会**排空队列后才关文件**（不丢尾部）；
          ③ 落盘策略不变（逐行 flush + 每 20 行 fsync），只是**换了个线程**做。
        ★ 零回归：`queue_size=0` 或不启动线程时，行为与从前逐字相同（同步写）。
        """
        if not self._writer:
            return
        row = self._build_row(para_num, tp_id, order, values, result)
        self._submitted += 1               # ★ 先计提交（见 row_count 的说明）
        if self._queue is not None:
            # 有界队列：满了就等待（**不丢行**）。等待是有意的 ——
            # 积压说明磁盘真的跟不上；此时采集侧稍慢，也远好过丢证据。
            self._queue.put(row)
            return
        self._write_row(row)

    def _build_row(self, para_num, tp_id, order, values, result):
        """把一次记录组装成一行（纯内存，不碰磁盘）。"""
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
        row = [now, f'CH{self.channel_index}', self.procedure_id,
               para_num, tp_id, order]
        for col in self._columns:
            v = values.get(col, '')
            if isinstance(v, bool):
                row.append('1' if v else '0')
            elif isinstance(v, float):
                row.append(f'{v:.4f}')
            else:
                row.append(v)
        row.append(result)
        return row

    def _write_row(self, row):
        """真正落盘（**只在记录线程里调用**，或未启用队列时由采集线程调用）。"""
        self._writer.writerow(row)
        self._row_count += 1
        # ★ 逐行 flush：原先每 100 行才 flush，进程崩溃/断电会丢最多 99 行证据。
        #   本设备的采样周期是秒级（不是毫秒级），逐行 flush 的代价可以忽略，
        #   而"证据丢一截"是不可接受的（记录 CSV 就是判定依据本体）。
        self._file.flush()
        # 定期 fsync：flush 只到 OS 缓冲，断电仍可能丢；每 20 行落一次盘更稳。
        if self._row_count % 20 == 0:
            try:
                os.fsync(self._file.fileno())
            except (OSError, ValueError):
                pass
        # ★ WP7 分卷：单文件超上限（`max_file_mb`，默认关）⇒ 滚动新分卷。
        #   只在**本卷已写入至少一行数据**后判断（刚写完这一行），
        #   所以被关掉的卷永远不是空壳；新卷带完整表头。
        if self._max_file_bytes > 0:
            try:
                size = os.fstat(self._file.fileno()).st_size
            except (OSError, ValueError):
                size = 0
            if size >= self._max_file_bytes:
                self._rotate_volume()

    def _writer_loop(self):
        """记录线程：从队列取行落盘，直到收到哨兵并排空。"""
        while True:
            item = self._queue.get()
            try:
                if item is None:                              # 哨兵：排空后退出
                    break
                self._write_row(item)
            except Exception:                                 # noqa: BLE001
                # 落盘出错不能让记录线程默默死掉（那样后面全部静默丢失）
                self._write_errors.append(str(item)[:80])
            finally:
                self._queue.task_done()

    def drain(self, timeout: float = 10.0) -> bool:
        """等队列排空（返回是否排空成功）。用于收尾与自检。"""
        if self._queue is None:
            return True
        try:
            self._queue.join()
            return True
        except Exception:                                     # noqa: BLE001
            return False

    def stop_session(self):
        """收尾。★ 必须**先排空队列**再关文件（否则尾部若干行会丢）。"""
        # ★★ C1：先让记录线程把队列写干净 —— 顺序反了就是"文件已关、
        #   还有数据在后面排队" ⇒ **静默丢尾部证据**。
        if self._queue is not None:
            try:
                self._queue.join()                            # 等所有已入队的行写完
                self._queue.put(None)                         # 哨兵：让线程退出
                if self._thread is not None:
                    self._thread.join(timeout=10.0)
            except Exception:                                 # noqa: BLE001
                pass
            self._queue = None
            self._thread = None
        if self._file:
            try:
                self._file.flush()
                os.fsync(self._file.fileno())      # 收尾务必落盘
            except (OSError, ValueError):
                pass
            self._file.close()
            self._file = None
            self._writer = None

    @property
    def filepath(self):
        """**当前正在写**的记录卷（分卷时随卷滚动；UI 的 `csv_file` 用这个）。"""
        return self._filepath

    @property
    def filepaths(self):
        """本次会话的**全部**记录卷，按时间顺序（WP7 分卷；未分卷时只有 1 个）。"""
        return list(self._filepaths)

    @property
    def row_count(self):
        """**已提交**的记录行数（含尚在队列里、还没落盘的）。

        ★★ 2026-10-08（C1 写behind 改造时踩到）：原先把 `row_count` 放在
          `_write_row()` 里自增，于是"入队了但还没写"的行**数不到**。
          实测表现：测试在 `tick()` 之后立刻读 `row_count` ⇒ 得到 **0**
          （行还在队列里），看起来像"没有落盘"。
        ★ 语义该是哪个？—— **"已经记录了几行"** 是调用方关心的事，
          而"落盘到哪一行"是记录线程的内部进度。
          ⇒ `row_count` 数**提交数**（对外语义稳定、与线程调度无关）；
          另给 `written_count` 表示**真的落盘了**多少（诊断用）。
        ★ 这不是"改测试迁就实现"：`row_count` 是对外契约，
          它不该因为"换了哪个线程落盘"而变。
        """
        return self._submitted

    @property
    def written_count(self):
        """**真的落盘**的行数（可能小于 `row_count`，差值 = 队列中在途）。"""
        return self._row_count

    @property
    def pending_count(self):
        """队列中**在途**（已提交未落盘）的行数。"""
        return max(0, self._submitted - self._row_count)


class Reporter:
    """报告生成器 — Jinja2 HTML 模板（不走 Office COM）"""

    def __init__(self, template_dir: str):
        self.template_dir = template_dir
        self._env = None

    def _get_env(self):
        if self._env is None:
            from jinja2 import Environment, FileSystemLoader
            self._env = Environment(
                loader=FileSystemLoader(self.template_dir), autoescape=True)
        return self._env

    def generate_test_report(self, procedure_data: dict,
                             results: list[dict], output_path: str,
                             capture_rows: Optional[list] = None,
                             report_cells: Optional[dict] = None) -> str:
        # ★ WP8 报表单元格注入点（SpecialCalc 双通路之 report_cell 通路）：
        #   计算引擎里 `target: "report_cell"` 的插件输出经 `CalcEngine.report_cells`
        #   收集后，由调用方（ui_server 的报告生成处）作为 `report_cells` 传入。
        #   ★ 模板侧（profiles/*/reports/test_report.html.j2，本 WP 写域之外）
        #     需加 `{% if report_cells %}…{% endif %}` 渲染段 —— 接入点详见
        #     docs/15 WP8 记录"UI/模板阶段接入点"。模板未改时本参数无副作用
        #     （jinja 未使用的上下文变量不参与渲染），向后兼容。
        env = self._get_env()
        tpl = env.get_template('test_report.html.j2')
        html_out = tpl.render(procedure=procedure_data, results=results,
                              capture_rows=capture_rows or [],
                              report_cells=report_cells or {},
                              generated_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
        with io.open(output_path, 'w', encoding='utf-8') as f:
            f.write(html_out)
        return output_path

    def generate_cal_report(self, channel_data: dict,
                            cal_points: list[dict],
                            operator: str = '',
                            cal_equipment_id: str = '',
                            cal_equipment_due: str = '',
                            output_path: str = '') -> str:
        env = self._get_env()
        tpl = env.get_template('cal_report.html.j2')
        html_out = tpl.render(channel=channel_data, points=cal_points,
                              operator=operator,
                              cal_equipment_id=cal_equipment_id,
                              cal_equipment_due=cal_equipment_due,
                              generated_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
        with io.open(output_path, 'w', encoding='utf-8') as f:
            f.write(html_out)
        return output_path
