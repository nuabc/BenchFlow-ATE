# -*- coding: utf-8 -*-
"""ATS922 执行器 — 每通道独立进程的工序执行引擎

这是整个框架的心脏。每个通道一个 Executor 实例（独立进程内），
负责：读传感器 → 计算 → 判定 → 记录 → 推进工序。

照 标准试验台 的 Point Exe Main GUI.vi 设计：
- 状态机驱动（不是 if-else 散落）
- Msg 显示给操作员（[ OPERATOR ] 暂停等人，[ ATS ] 自动执行）
- 三级阈值判定（全局→通道→步骤）
- 逐行 CSV 带上下文
"""
from __future__ import annotations

import os
import io
import json
import re
import time
import math
import threading

from framework.synchronization import synchronized
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from framework.channel import (Channel, load_channels,
                               load_channels_for_machine,
                               apply_address_groups,
                               apply_temperature_config)
from framework.driver_base import DriverBase, create_driver, DriverError, DriverOffline
from framework.procedure import (
    Procedure, ProcedureEngine, load_procedure,
    ACT_STAY, ACT_NEXT, ACT_DONE, ACT_ABORT, MODE_AUTO, MODE_STEP,
)
from framework.recorder import Recorder
from framework.calc import CalcEngine
from framework.judge import (Thresholds, StabilityTracker, JudgeReport,
                             VERDICT_PASS, VERDICT_FAIL, VERDICT_UNKNOWN)
from framework.safety import SafetyManager, safe_shutdown, validate_interlock
from framework.pid import LoopBank


class ExecState(Enum):
    IDLE = 'IDLE'
    RUNNING = 'RUNNING'
    PAUSED = 'PAUSED'
    FINISHED = 'FINISHED'
    ABORTED = 'ABORTED'
    ERROR = 'ERROR'


@dataclass
class ExecConfig:
    """执行器配置"""
    channel_index: int
    machine_id: str = 'M4'
    profile_dir: str = ''
    output_dir: str = 'logs'
    driver_type: str = 'simulated'
    driver_config: dict = field(default_factory=dict)
    sample_interval_s: float = 1.0
    stop_voltage_v: Optional[float] = None
    #: 未开工时是否只读轮询本通道的输入量（见 `Executor.monitor_tick`）。
    #  ★ 默认 True —— 依据是参照端的客户口径（`legacy-ref/dist/demo-multi-ch/web/index.html:2114`）：
    #    「插上电池无论在不在充放电必须能够看到电池电压和温度」。
    #    没有任何一种设备希望"开工之前屏幕上一片空白"。
    monitor_when_idle: bool = True
    #: ★ `--sim-auto-ack`（headless E2E，2026-11-08）：
    #   ① 开工时若 profile 带 DUT 物理模型（sim_model.py）⇒ 驱动被 hook 包装；
    #   ② MANUAL（pause）步自动 ack：等 1 s（让本步命令生效）→ 应用该步声明的
    #      `sim_precondition` 物理前态（C4，声明式、禁止按步名特判）→ 推进；
    #   ③ 长步时长压缩（R=480：dur>60 ⇒ /480；max>60 ⇒ /480+10，内存态不落盘）；
    #   ④ 判稳窗口按通道全量压入 + 换步即清（`ch*` 键，见 `_feed_stability`）。
    #   无此开关 ⇒ 框架行为与既有逐字节一致（dev 零变化）。
    sim_auto_ack: bool = False


class Executor:
    """单通道工序执行器。

    用法：
        ex = Executor(config)
        ex.load_procedure('procedures/std_charge.json')
        ex.start()
        while ex.state == ExecState.RUNNING:
            ex.tick()
            time.sleep(config.sample_interval_s)
    """

    def __init__(self, config: ExecConfig):
        self.config = config
        self._state_lock = threading.RLock()
        self.state = ExecState.IDLE
        self._channels: dict[str, Channel] = {}
        self._driver: Optional[DriverBase] = None
        self._engine: Optional[ProcedureEngine] = None
        self._recorder: Optional[Recorder] = None
        self._procedure: Optional[Procedure] = None
        self._last_values: dict[str, float | bool] = {}
        #: 原始码值（未换算）—— 与 _last_values 同拍采集，供读数格副行显示
        self._last_raw: dict[str, object] = {}
        self._last_result: str = ''
        self._error: Optional[str] = None
        #: --sim-auto-ack：进入工序暂停（MANUAL 步）的时刻；满 1 s 自动 ack 推进。
        self._pause_ack_t: Optional[float] = None
        #: --sim-auto-ack / C5-B（lead 2026-11-08 裁定）：已下完命令的**测试点对象**
        #   （`_write_commands()` 结束时更新为当时的 current_test_point）。
        #   用于"步首 tick 命令未生效不判"——判定的步与已写命令的步是同一对象才不算首 tick。
        self._cmds_written_tp: Optional[object] = None
        #: C5-B 留痕：(段落, 测试点, 通道) —— 首 tick 跳过判定的行（报告/日志可追溯）。
        self._first_tick_skips: list = []
        #: 链路断开是否**已经报过**（None = 还没采过样）。
        #  ★ 用来按"状态变化"报警而不是逐次报警：采样是秒级的，
        #    持续断链若每次都记一条，几分钟就能把日志刷到几个 GB。
        self._link_down_logged: Optional[bool] = None
        #: 本拍因**配置缺失**（如通道没填地址）而读不到的通道名。
        self._cfg_missing: list = []
        #: 本拍因**通信故障**而读不到的通道名。
        self._io_failed: list = []
        #: 配置缺失是否已报过（一次一条，不逐拍刷屏）。
        self._cfg_missing_logged: bool = False
        #: 本拍是否处于**监视态**（未开工只读轮询）。
        #  ★ 只影响**日志级别**，不影响任何取值/判定 —— 监视态下"本机没接那个传感器"
        #    和"链路断了"都不该在开机时刷 ERROR（见 `_read_channels` 的说明）。
        self._monitor_quiet: bool = False
        #: 正常停止的痕迹（与 _error 分开：_error 是界面上的报警位，
        #: 正常停止不是报警，但也不能不留记录）
        self._stop_note: str = ''
        #: ★★ 测试点**抓取值**记录：{测试点id: {参数通道名: 抓取记录}}。
        #  ★ 为什么单独存而不复用 `_last_values`：`_last_values` 是**每拍都变**的实时值，
        #    而抓取值是"这一步算数的那个数" —— 它必须**定格**，
        #    否则报告里写的是"最后一拍"，而不是"稳定后的实测值"。
        #  ★ 为什么按测试点存而不是只留一份：工序会走到下一步，
        #    而"上一步抓到多少"要留得住（报告要逐点列）。
        self._captures: dict = {}
        #: 抓取请求标志（UI 手动触发；由采样线程消费）
        self._capture_request: Optional[str] = None
        #: ★★ 上一次判稳/抓取所对应的**测试点 id**。
        #  ★ 用来发现"换步了" ⇒ 清掉抓取用的稳定窗口（见 `_reset_capture_windows`）。
        #    不做这件事的后果是实测值被上一步的数据污染，而**看起来完全正常**
        #    （live 实测偏低 20%，界面/报告都看不出来）—— 属于最该消灭的形态。
        self._cap_tp_id: str = ''
        #: 本工位受试件构型对应的终止电压（由登记接口写入；None = 用配置默认）
        self._battery_stop_v = None
        self._t0 = 0.0
        # ★ 历史缓冲（给 P2 曲线用）：环形缓冲最近 N 个采样点
        from collections import deque
        self._trend_maxlen = 3600
        self._trend: deque = deque(maxlen=self._trend_maxlen)
        #: 通道级时间平均缓冲（照 标准试验台 通道属性 `Time Avg ms`）：{通道名: deque[(t, v)]}
        self._time_avg_buf: dict[str, deque] = {}

        # ★ 四个引擎（照 标准试验台 的四层：计算/判定/安全/控制）
        pd_ = config.profile_dir
        # calc 通道是**通道级**的（CE_CH0_xxx 只属于 CH0），所以要把通道号传进去
        # 替换配置里的 `{n}` —— 不传的话公式里留着 `{n}`，永远算不出值。
        # ★★ C2（第 29 轮）：带上**档案声明的宏**（`calc_funcs.json`，可选）。
        #   这样"设备特有的派生量"写在档案里就够了，不必改 framework（R4）。
        self._calc = (CalcEngine.from_file(os.path.join(pd_, 'calc_channels.json'),
                                           n=config.channel_index,
                                           funcs_path=os.path.join(pd_, 'calc_funcs.json'))
                      if os.path.isfile(os.path.join(pd_, 'calc_channels.json')) else None)
        self._thresholds = Thresholds.from_file(os.path.join(pd_, 'thresholds.json'))
        self._stability = StabilityTracker(
            window_s=float(self._thresholds.global_defaults.get('stability_window_s', 5)))
        self._safety = SafetyManager.from_file(os.path.join(pd_, 'thresholds.json'),
                                              config.channel_index)
        # ★ fail-closed：阈值/安全配置任一加载失败都进 ERROR 并拒绝启动。
        #   真实事故：阈值文件被写成 401 错误响应后，`cmm`/`gate` 全空 ⇒ 安全限值
        #   静默回退代码默认值，保护形同虚设而测试全绿。读不懂就必须停下来。
        cfg_error = self._safety.config_error or self._thresholds.config_error
        if cfg_error:
            self._error = cfg_error
            self.state = ExecState.ERROR
        self._loops = None
        #: PID 回路的接口通道自检结果（None = 还没查过）。见 `_drive_loops`。
        self._loops_channel_problem: Optional[list] = None
        lp = os.path.join(pd_, 'loops.json')
        if os.path.isfile(lp):
            try:
                self._loops = LoopBank.from_file(lp)
            except Exception:
                self._loops = None
        # ---- ★ WP4（2026-11-08）：显式互锁状态量（照 标准试验台 四类显式通道）----
        #: 每回路显式状态量：{回路号: {'freeze': bool, 'inhibit': bool,
        #:   'auto_manual': 'AUTO'/'MANUAL'}}
        #: ★ 状态以 **executor 为唯一持有者**（无 loops.json 的档案同样可暴露/
        #:   保存这组状态量，R4 通用能力）；`_drive_loops` 每拍**单向**同步给
        #:   LoopBank（`bank.interlock`），由 PID.update 消费 —— 不双向、
        #:   避免两处状态漂移。
        self._interlock_loops: dict = {}
        #: 全局状态量：UI 屏选择（对应 标准试验台 ATS_Screen_Selection_CMD）。
        #  ★ 整数量（屏号，0 = 默认屏）。框架只负责"状态暴露 + 写显式通道"；
        #    切屏动作本身是前端职责（本层不碰 UI，R4）。
        self.ui_screen: int = 0
        #: 已就"无寻址"发过提示的互锁通道名（防逐拍刷屏）
        self._interlock_unmapped_logged: set = set()
        self._judge_report = JudgeReport()
        self._safety_events: list = []
        self._calc_values: dict = {}
        #: 计算通道里引用了但通道表里不存在的名字（悬空引用）
        self._calc_dangling: list = []
        #: 最后一次"读尝试"时刻（诊断用；**不代表数据新鲜度**）
        self._last_read_ts: Optional[float] = None
        #: 逐通道最后一次"读到有效值"的时刻 —— 新鲜度与陈旧判定必须以它为准。
        #  ★ 真实缺陷：原实现用"读尝试"时刻算 age ⇒ 每拍都刷新 ⇒ 界面上的
        #    "陈旧/数据最旧"永远为 0，指示灯形同虚设（传感器坏了也照样显示"● 有效"）。
        self._last_valid_ts: dict = {}
        #: 数据可信性闸门计数（R-2 口径：门控拒绝率 = 拒绝拍数 / 采样拍数）
        self._gate_total: int = 0
        self._gate_rejects: int = 0
        self._gate_last: list = []

        # 加载通道
        csv_path = os.path.join(config.profile_dir, 'channels.csv')
        if os.path.isfile(csv_path):
            self._channels = self._load_my_channels(csv_path)

        # ★ 计算通道引用自检必须放在"通道表已加载"之后
        self._check_calc_refs()

    def _load_my_channels(self, csv_path: str) -> dict:
        """装载**本执行器负责的通道**。

        ★★ 2026-10-08 修（建 标准试验台 档案时暴露的通用性缺口）：
          原实现固定用 `load_channels_for_machine(csv, machine_id)`，它按
          `channel_index < max_ch` 筛选（`max_ch` 从机型号 `M4`/`M8` 解析）。
          ★ 两个问题：
            ① 机型号不是 `M<n>` 时（如 标准试验台）会**回退到 4** ⇒ 只装载 CH0–3，
               而 标准试验台 的工位横跨 CH11/16/17/… ⇒ 本执行器读的是**不相干的通道**，
               工位里的读数全是 None（实测：压力站 16 格全空）。
            ② "一个执行器 = 一个通道号"这个假设本身**不通用** ——
               标准试验台 是整机，工位按子系统划分、跨多个通道号。
          ★ 正确做法：**工位声明了哪些通道，本执行器就只读哪些通道**。
            判据优先级：
              ① profile 的 `stations` 里含"本执行器通道号"的那个工位 → 用它的 channels；
              ② 没有 stations（旧档案）→ 回退到原来的按机型号筛选（零回归）；
              ③ 有 stations 但本工位未声明 → 回退到"本通道号的通道"（至少不错读别人的）。
        ★ 为什么不会读串：`_channels` 的 key 是**通道名**，各执行器各持有自己那份，
          站与站之间没有共享状态（per-channel process 隔离不变）。
        """
        all_ch = load_channels(csv_path)
        # ★★ 2026-10-08 新增：把**档案声明的地址组**换算成每通道地址（需求方裁定 A1）。
        #   ★ 为什么必须在这里（而不是在 load_channels 里）：
        #     `load_channels` 只认 CSV，**不知道机型**；而地址换算恰恰依赖机型
        #     （M4 组宽 4 / M8 组宽 8，且 M8 的充放电两组语义相反）。
        #     ⇒ 换算是"档案 × 通道表"的合成，必须发生在**两者都拿得到**的地方。
        #   ★ 放在**筛选之前**：这样下面三条返回路径拿到的都是**已换算**的通道，
        #     不会出现"某条回退路径忘了换算"的半吊子状态。
        #   ★ 失败不静默：未解析的组记进 `_addr_unresolved`，由启动检查报出。
        self._addr_unresolved = []
        #: ★★ 2026-10-08 新增：**工位定义漏掉的命令类通道**（已自动并入，见下）。
        #  ★ 为什么要留痕：并入是为了"安全动作不依赖配置正确"，
        #    但工位定义确实漏了 —— 该让人知道"显示定义不完整"，
        #    却不该因此丢掉"能断开自己继电器"这个基本能力。
        self._station_omitted = []
        try:
            pj0 = os.path.join(self.config.profile_dir, 'profile.json')
            if os.path.isfile(pj0):
                with io.open(pj0, encoding='utf-8') as f0:
                    _pf = json.load(f0)
                _m = ((_pf.get('machines') or {}).get(self.config.machine_id) or {})
                _groups = _m.get('address_groups') or {}
                if _groups:
                    _rep = apply_address_groups(all_ch, _groups, self.config.machine_id)
                    self._addr_unresolved = _rep['unresolved']
        except Exception as _e:                               # noqa: BLE001
            # 换算失败必须留痕（不能悄悄用静态地址 —— 那正是要修的缺陷形态）
            self._addr_unresolved = [f'地址组换算异常：{_e}']
        # ★★ 2026-10-08 新增：应用档案的**本机型** `temperature` 段（哨兵值 + 槽位映射）。
        #   ★ 原先这段声明在代码里**零引用**（实测 grep），后果是两层危险：
        #     ① 哨兵 12000 × 0.01 = **120.00 °C** 被当成真实高温读数参与判定与安全联锁；
        #     ② 槽位映射没应用 ⇒ 物理探头与逻辑通道对不上
        #        （参照里记的客户原始症状："通道收不到温度数据"——
        #          数据其实一直在，只是挂到了别的通道号上）。
        #   ★ **按机型取**（`machines.<机型>.temperature`）：M4 与 M8 的温度语义不同 ——
        #     M4 有哨兵槽（槽0=12000）且槽序≠通道序；M8 没有哨兵槽、槽序=通道序
        #     （两者都是现场实测）。放到顶层会把一台机的语义错套到另一台，
        #     M4 的槽映射套到 M8 会让**温度整体错位**。
        #   ★ 放在地址换算**之后**：槽位映射会改写寄存器地址，
        #     必须以"已按机型算好的地址"为基准（顺序反了会被覆盖掉）。
        self._temp_notes = []
        try:
            pj1 = os.path.join(self.config.profile_dir, 'profile.json')
            if os.path.isfile(pj1):
                with io.open(pj1, encoding='utf-8') as f1:
                    _pf1 = json.load(f1)
                _tcfg = (((_pf1.get('machines') or {}).get(self.config.machine_id)
                          or {}).get('temperature') or {})
                if _tcfg:
                    _trep = apply_temperature_config(all_ch, _tcfg)
                    self._temp_notes = list(_trep.get('notes') or [])
        except Exception as _e1:                              # noqa: BLE001
            self._temp_notes = [f'温度配置应用异常：{_e1}']
        # ① profile.stations 里，本执行器负责的那个工位
        try:
            pj = os.path.join(self.config.profile_dir, 'profile.json')
            if os.path.isfile(pj):
                with io.open(pj, encoding='utf-8') as f:
                    prof = json.load(f)
                stations = prof.get('stations') or []
                if stations:
                    idx = self.config.channel_index
                    mine = None
                    # ★★ 2026-10-08 修（**导入 标准试验台 真实程序时实测抓到的真实缺陷**）：
                    #   **按位置映射：第 i 个执行器 = 第 i 个工位。**
                    #   ★ 为什么必须改成位置映射：原实现是"在工位的通道名里找 `CH{idx}_`"，
                    #     它暗含一个假设 ——「**工位里的通道号 = 执行器序号**」。
                    #     在 通用台架（工位 s1 装 CH0、s2 装 CH1…）上**恰好**成立；
                    #     而 标准试验台 是**一个工位跨多个通道号**（17 条通道的号是
                    #     9/19/21/22/32/35/36/37/46/47/49/50/94/31/32/61/93，
                    #     **没有一条叫 `CH0_`**）⇒ 名字匹配**全部落空**，
                    #     于是退回"本通道号自己"那一支 ⇒ 执行器装载的是
                    #     `AI_CH0_EXXX_1000_SPARE` 这类**不相干的备用通道**：
                    #       · 工序声明的 17 个参数一个都取不到（读数全空）；
                    #       · 界面显示名退化成通道名（取不到描述）；
                    #       · 而且是**静默**的 —— 没有任何报错。
                    #   ★ 为什么位置映射是**对的**：`supervisor` 现在就是
                    #     "**一个工位一个执行器**"（`num_channels = len(stations)`）
                    #     ⇒ 序号天然一一对应。这也让"执行器序号"有了明确语义：
                    #     **它是工位序号，不是通道号**。
                    #   ★ 零回归：demo-dc-bench（4 工位）/ demo-multi-ch（8 工位）的
                    #     工位顺序与通道号顺序本来一致 ⇒ 取到同一个工位（已实测）。
                    if 0 <= idx < len(stations):
                        mine = stations[idx]
                    # 名字回退：仅用于"工位与执行器不是 1:1"的旧档案
                    if mine is None:
                        for st in stations:
                            for n in (st.get('channels') or []):
                                m = re.search(r'CH(\d+)_', str(n))
                                if m and int(m.group(1)) == idx:
                                    mine = st
                                    break
                            if mine:
                                break
                    if mine:
                        wanted = [n for n in (mine.get('channels') or [])
                                  if n in all_ch]
                        if wanted:
                            # ★★ 2026-10-08 加固（Gemini 全项目扫描 + 实测复核后**降级**）：
                            #   Gemini 报"工位过滤会丢掉 DO ⇒ 命令下发失效 + 安全停机断不开
                            #   继电器"（P0）。**实测判假**：三个档案的工位定义都**已包含**
                            #   DO（CH0 执行器实载 9 条含 4 条 DO，三个继电器通道都在）。
                            #   ★ 但它的**机理是真的加固点**：工位定义是**可编辑的**
                            #     （P12 拖拽/删减），一旦有人把 DO 从工位移除（比如只想显示
                            #     4 个读数），后果是**两条静默失效**：
                            #       ① `_write_commands` 找不到 DO ⇒ 步骤声明的输出不下发；
                            #       ② `safe_shutdown_relays` 找不到 DO ⇒
                            #          **安全停机/急停断不开继电器**（最危险的一种静默失效）。
                            #   ★ 处置：**本通道号的命令类通道一律并入**（DO/AO/CMD/CE）。
                            #     为什么不是"报错让人去修"：安全动作**不允许依赖配置正确**
                            #     —— "能不能断开自己的继电器"是执行器的**基本能力**，不该
                            #     因为显示配置漏了一条就失去。而**显示**不受影响：
                            #     P1/P2 的读数格来自 `/api/ui` 的 `stations`，
                            #     与本执行器的 `_channels` 是两条路（实测确认）。
                            #   ★ 同时**留痕**（`_station_omitted`）：工位定义确实漏了，
                            #     该让人知道"显示定义不完整"，但不该因此丢掉安全能力。
                            #   ★★ 只并入**本通道号**的命令类通道（`channel_index == idx`）——
                            #     绝不能把别的工位的继电器也拉进来：那样 `_write_commands`
                            #     会去写**别人的继电器**（工位间串扰），比"漏声明"更危险。
                            #     （第一版就写漏了这个条件，实测"载入 37 条含 32 条 DO"
                            #      当场暴露 —— 一个工位只有 4 路，不可能有 32 个继电器。）
                            #   ★ `CMD`/`CE` 例外：这两类按设计**不带通道号**
                            #     （见 `_load_my_channels` 第 ③ 分支的同一处理）。
                            _cmd_extra = [n for n, c in all_ch.items()
                                          if n not in wanted
                                          and (c.channel_index == idx
                                               or c.channel_type in ('CMD', 'CE'))
                                          and c.channel_type in ('DO', 'AO', 'VAO',
                                                                 'CMD', 'CE')]
                            if _cmd_extra:
                                self._station_omitted = list(_cmd_extra)
                            return {n: all_ch[n] for n in (wanted + _cmd_extra)}
                    # 本工位未声明任何本通道号 → 回退到"本通道号自己"
                    own = {n: c for n, c in all_ch.items()
                           if c.channel_index == idx
                           or c.channel_type in ('CMD', 'CE')}
                    if own:
                        return own
        except Exception:                                     # noqa: BLE001
            pass
        # ③ 旧档案：按机型号筛选（原行为，零回归）
        return load_channels_for_machine(csv_path, self.config.machine_id)

    def _check_calc_refs(self):
        """检查计算通道公式引用的通道是否真实存在。

        ★ 为什么要在启动时查：`calc_channels.json` 里引用了 `AI_CH{n}_AMBIENT_TEMP`，
          但 `channels.csv` 并没有这个通道 ⇒ `CE_CH{n}_TEMP_RISE` **永远算不出值**，
          而且不会有任何报错（引擎对缺失引用是静默跳过）。这种"配了但永远不工作"
          的计算通道，如果不主动查出来，只能靠人盯着界面猜。
        """
        self._calc_dangling = []
        if not self._calc:
            return
        known = set(self._channels.keys())
        for c in self._calc.channels:
            for ref in sorted(c.referenced_channels()):
                if ref.startswith('__') or ref in known:
                    continue
                self._calc_dangling.append({'calc': c.name, 'missing': ref,
                                            'formula': c.formula})

    @property
    @synchronized
    def trend(self) -> list:
        """返回历史缓冲（列表形式），给曲线用。"""
        return list(self._trend)

    def _push_trend(self, para_num: str, tp_id: str, order: int):
        """每拍把本工位全部数值量压入历史缓冲（同时兼容多工位与单工位跨通道号设备如 标准试验台）。"""
        rec = {
            't': time.time(),
            'para': para_num,
            'tp': tp_id,
            'order': order,
            'v': {},
        }
        owned = set(self._channels.keys())
        if self._calc:
            owned.update(self._calc.channel_names)
            for pb in getattr(self._calc, 'plugins', []):
                if pb.get('target') == 'channel':
                    owned.update(pb.get('outputs') or ())
        for name, val in self._last_values.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if name in owned or f'_CH{self.config.channel_index}_' in name:
                    short = name.split('_', 2)[-1] if name.count('_') >= 2 else name
                    rec['v'][short] = round(float(val), 4)
        self._trend.append(rec)

    @property
    @synchronized
    def channels(self) -> dict[str, Channel]:
        return dict(self._channels)

    @property
    @synchronized
    def error(self) -> Optional[str]:
        return self._error

    @property
    @synchronized
    def current_msg(self) -> str:
        return self._engine.current_msg if self._engine else ''

    @property
    @synchronized
    def progress(self) -> tuple:
        return self._engine.progress if self._engine else (0, 0)

    @synchronized
    def lifecycle_snapshot(self) -> dict:
        return {
            'state': self.state,
            'has_procedure': self._procedure is not None and self._engine is not None,
            'error': self._error,
        }

    @synchronized
    def load_procedure(self, json_path: str, index: int = 0):
        """加载工序定义；活动执行器不得热替换，终态重载后回到 IDLE。

        ★ `--sim-auto-ack` 时长压缩决定记录（2026-11-09，lead 裁定①，WP12 缺陷修复）：
          duration_s / max_time_s / **stability_s** 同按 R=480 压缩，其中 stability_s
          **不设 >60 门槛**（无条件 /480）。理由：压缩语义 = 整条时间线加速 R 倍
          （2400 s 充电 → 5 s 墙钟），DUT 的稳定过程同理加速才自洽；
          拒②改物理语义（30 s 稳定 → 5 s 稳定，改变工序定义含义）、
          拒③豁免稳定门（削弱 headless 测试含义）、
          拒④只抬 max_time（不治根：稳定门恒挡到抬高的时限，仍靠超时脱身）。
          缺陷取证链（命中步 / CSV 15 行=15 s=2400/480+10 精确一致 / 影响面）
          见 docs/15 §3 WP12 记录缺陷段。压缩后 30 s→0.0625 s：稳定门在压缩
          时间线内仍起作用、相对语义不变；实时路径（无开关）stability_s 逐字不变。
        """
        if self.state in (ExecState.RUNNING, ExecState.PAUSED):
            raise RuntimeError(f'CH{self.config.channel_index} 正在执行，拒绝重载工序')
        procedure = load_procedure(json_path, index)
        # ★ --sim-auto-ack：headless E2E 时长压缩（R=480）。
        #   ★ 必须在 `ProcedureEngine(procedure)` **之前**改：engine 持同一批
        #     TestPoint 对象引用（`all_test_points` 返回 (para, tp) 引用列表）。
        #   ★ 只压"内存态"：JSON 档案不动，UI 手动跑不受影响（无开关不执行）。
        #   ★ 2026-11-09 WP12 缺陷修复（lead 裁定①）：stability_s 同按 R 压、
        #     不设 >60 门槛 —— 缺陷案例正是 30 s < 60 没被压，稳定门（procedure.py
        #     tick：elapsed<stability_s 阻断时长推进）恒挡到 max_time 强杀 ⇒ ACT_ABORT。
        #     选①/拒②③④的理由见方法 docstring 与 docs/15 §3 WP12 记录缺陷段。
        if self.config.sim_auto_ack:
            for _para in procedure.paragraphs:
                for _tpx in _para.test_points:
                    if _tpx.duration_s > 60:
                        _tpx.duration_s = _tpx.duration_s / 480.0
                    if _tpx.max_time_s > 60:
                        _tpx.max_time_s = _tpx.max_time_s / 480.0 + 10.0
                    _tpx.stability_s = _tpx.stability_s / 480.0
        engine = ProcedureEngine(procedure)
        # 终止电压优先级：本工位受试件登记的构型 > 执行器配置默认。
        # ★ 为什么登记值优先：构型是操作员对本工位这件受试件的声明，
        #   而配置默认是机型级兜底；两者冲突时按"具体"覆盖"笼统"。
        stop_v = self._battery_stop_v if self._battery_stop_v is not None \
            else self.config.stop_voltage_v
        if stop_v is not None:
            engine.set_stop_voltage(stop_v)
        self._procedure = procedure
        self._engine = engine
        self.state = ExecState.IDLE
        self._error = None
        self._stop_note = ''
        # ★ C5-B：新工序 = 新测试点对象 ⇒ 重置"已写命令"标记与留痕。
        self._cmds_written_tp = None
        self._first_tick_skips = []

    @synchronized
    def set_battery_stop_voltage(self, stop_v):
        """登记/变更受试件构型后更新终止电压（None = 回到配置默认）。

        ★ 立即作用于已加载的工序引擎：现场流程是"先载工序 → 再登记电池"，
          若只记不生效，操作员会以为构型已经决定了判定依据，实际仍在用旧值。
        """
        self._battery_stop_v = stop_v
        if self._engine is not None:
            self._engine.set_stop_voltage(stop_v if stop_v is not None
                                          else self.config.stop_voltage_v)

    @property
    def driver(self):
        """当前驱动实例（未开工时为 None）。

        ★ 为什么要有这个只读出口：链路健康（在线/断链原因）是**驱动才知道**的
          事实，而界面必须能显示"为什么没数据"。之前 `is_online()` /
          `degraded_reason()` 在**全工程零调用者** —— 功能写了但没人用，
          等于没写（同 `LoopBank.update_all()` 的老毛病）。
          这里给一个明确的只读入口，让上层不必去摸 `_driver` 私有字段。
        """
        return self._driver

    @synchronized
    def start(self, from_index: Optional[int] = None):
        """启动测试（IDLE → RUNNING）。

        ★ 2026-11-10（J：P2 选定工步启动）：`from_index`（0 基，可选）=
          直接从该步开始本次运行；缺省 None = 原口径从第 1 步起。
          越界抛 ValueError（调用方转 4xx，不带着错下标开工）。
        """
        if self._safety.config_error:
            raise RuntimeError(self._safety.config_error)
        if not self._engine or not self._procedure:
            raise RuntimeError('No procedure loaded. Call load_procedure() first.')
        if from_index is not None:
            _n = len(self._engine.steps)
            if not (0 <= from_index < _n):
                raise ValueError(f'启动步下标越界：{from_index}（本工序共 {_n} 步）')

        # 若监视轮询已打开驱动，先释放旧句柄，避免 SerialTransport 引用计数永久泄漏
        if self._driver is not None:
            try:
                self._driver.close()
            except Exception:                                 # noqa: BLE001
                pass
            self._driver = None
        # 初始化驱动
        self._driver = create_driver(self.config.driver_type, self.config.driver_config)
        # ★ --sim-auto-ack：profile 带 DUT 物理模型（sim_model.py）⇒ 包装驱动。
        #   无开关 / 无模型文件 ⇒ maybe_wrap 原样返回，零变化。
        if self.config.sim_auto_ack:
            from framework.sim_model_hook import maybe_wrap
            self._driver = maybe_wrap(self._driver, self.config.profile_dir)
        # ★★ 把**通道表与档案标称值**一并交给驱动（2026-10-08）。
        #   为什么必须给：模拟驱动要按"这台设备的标称值"造数据
        #   （充电电流应 ≈ 档案的 charge_current_nominal_ma，而不是量程中点）。
        #   旧实现只给 driver_config ⇒ 模拟器只能拿到量程中点
        #   ⇒ 本机充电量程 0–0.52 A 的中点 0.26 A **永远够不着**工序要求的 0.5 A，
        #     "正常开工"也会被如实判成不合格（判定没错，是模拟器不真实）。
        #   ★ 真机驱动（Modbus）不读这两项，多传不影响 —— 保持 `init(config)` 一个签名。
        drv_cfg = dict(self.config.driver_config or {})
        drv_cfg.setdefault('profile_dir', self.config.profile_dir)
        drv_cfg.setdefault('channels', list(self._channels.values()))
        drv_cfg.setdefault('cmm_limits', (self._load_thresholds() or {}).get('cmm_limits', {}))
        try:
            self._driver.init(drv_cfg)
        except Exception:
            try:
                self._driver.close()
            except Exception:                                 # noqa: BLE001
                pass
            self._driver = None
            raise

        # 初始化记录器（★ 接线 WP7：从 profile.json logging/recorder 段读分卷与双表头配置，缺省保持零回归）
        _log_cfg = {}
        try:
            _pj = os.path.join(self.config.profile_dir, 'profile.json')
            if os.path.isfile(_pj):
                with io.open(_pj, encoding='utf-8') as _f:
                    _pf = json.load(_f) or {}
                _log_cfg = _pf.get('logging') or _pf.get('recorder') or {}
        except Exception:                                     # noqa: BLE001
            _log_cfg = {}
        self._recorder = Recorder(
            channel_index=self.config.channel_index,
            output_dir=self.config.output_dir,
            procedure_id=self._procedure.procedure_id,
            max_file_mb=float(_log_cfg.get('max_file_mb', 0.0) or 0.0),
            log_dual_header=bool(_log_cfg.get('log_dual_header', False)),
            channel_descriptions={c.name: c.description for c in self._channels.values() if c.description},
        )
        data_columns = [ch.name for ch in self._channels.values() if ch.channel_type in ('AI', 'DI')]
        cmd_columns = [ch.name for ch in self._channels.values() if ch.channel_type in ('AO', 'DO', 'VAO')]
        self._recorder.start_session(data_columns + cmd_columns)

        self._engine.start(time.monotonic())
        # ★ 2026-11-10（J：P2 选定工步启动）：engine.start() 先归位第 0 步，
        #   再从第 0 步 goto_index 到目标步 —— 复用跳转的计时重置/轨迹机制：
        #   目标步 step_start_time 全新起算，jump_trace 记 kind='start-from'
        #   （与 'manual' 可区分；同样不计 JUMP_LIMIT，那是防自动分支死循环的）。
        #   ★ 这里**不做抓取**：通道还没跑起来，没有"当前数据"可抓（不造假红线）；
        #     该步的第一行 CSV 就是它自己的第一拍读数。
        if from_index:
            _res = self._engine.goto_index(from_index, time.monotonic(),
                                           kind='start-from',
                                           message=f'选定工步启动：直接从第 {from_index + 1} 步开始')
            if isinstance(_res, dict) and _res.get('error'):
                self._cleanup()
                raise RuntimeError(_res['error'])
        self._t0 = time.monotonic()
        # ★★ 2026-10-08 修（**live 实测顺手抓到的真实缺陷**）：新开一轮测试必须把
        #   **上一轮的抓取值清掉**，否则 P13/报告会拿**上一轮的数**当成这一轮的实测值。
        #   ★ 怎么发现的：截图核对 SETUP 步（1-1）时，界面显示"本步已抓取 2/2 手动"，
        #     而我这一轮**根本没点过抓取** —— 那是上一轮（同进程、同一测试点 id）留下的。
        #   ★ 为什么危害大：测试点 id（如 `1-1`）是**工序里的固定编号**，
        #     换工序/重开一轮后**仍然相同** ⇒ 旧记录会被**无缝当成新记录**读出来，
        #     界面与报告都在说一件**不成立的事**，而且**没有任何迹象**。
        #   ★ 顺带必须清**稳定窗口**：窗口里的采样是上一轮的 ⇒
        #     新轮第一次自动抓取会把上一轮的数据平均进去
        #     （与"换步污染"同一类，只是跨的是"轮"而不是"步"）。
        #   ★ 只清"抓取"相关，不动判定台账/趋势（那些是历史，本来就该留着看）。
        self._captures = {}
        self._cap_tp_id = ''
        self._time_avg_buf.clear()
        self._stability.clear_prefix('cap_')
        # ★★ 2026-10-08 修（Gemini 扫描 + 验真）：上面那句"只清抓取、不动判定台账"
        #   **是错的** —— 判定台账必须一并重置，否则**上一轮的结论混进本轮报告**。
        #   ★ 实测确认：`_judge_report` / `_safety_events` / `_gate_total` / `_gate_rejects`
        #     **只在 `__init__` 里初始化，从不重置**（`get_status` 那几处只是"读"）。
        #   ★ 后果（现场形态）：
        #     ① 报告里的「总判定 / 判定项 / 不合格数」把**上一轮的 FAIL 算进本轮** ⇒
        #        本轮全过也显示"存在不合格项"；
        #     ② 界面安全事件区残留上一轮的报警（现场以为本轮又报了）；
        #     ③ 「门控拒绝率 = 拒绝拍数/采样拍数」跨轮累加 ⇒ 比率**永远被历史稀释**，
        #        传感器坏掉时这个指标也升不上去（它正是用来发现这类问题的）。
        #   ★ 这正是"重开清抓取"那条缺陷的**同类漏网**：上一轮只清了抓取值，
        #     没顺着把"一轮测试的产物"清干净。判据：**凡"本轮的汇总/台账"都要在开工时归零**。
        #   ★ 趋势缓冲（`_trend`）**不清** —— 它是给 P2/P9 看的历史曲线，
        #     跨轮保留是有意的（现场要能回看上一轮的走势）。
        self._judge_report = JudgeReport()
        self._safety_events = []
        self._gate_total = 0
        self._gate_rejects = 0
        self._gate_last = []
        # ★ 计算通道的**积分/前值累加器**也要归零：`Integral()` 是梯形累积、
        #   `PrevValue()`/`Delta()` 存上一拍 —— 不清则新轮的安时/瓦时从上一轮的
        #   结束值**继续累加**，报告的累积量整体偏大（而数值看着完全正常）。
        if self._calc is not None:
            try:
                self._calc.reset_accumulators()
            except AttributeError:
                pass
        self.state = ExecState.RUNNING
        self._error = None
        self._stop_note = ''

    @synchronized
    def monitor_tick(self):
        """未开工时的**只读轮询**一拍：只采样，不判定、不落库、不报警、不写命令。

        ★ 为什么需要它（建 标准试验台 档案时暴露的通用性缺口）：
          参照端的客户口径是（`legacy-ref/dist/demo-multi-ch/web/index.html:2114`）
            「**插上电池无论在不在充放电必须能够看到电池电压和温度**」，
          参照端卡片标题也写着「未开工：内核**只读轮询**电压/充电电流/放电电流/温度 ——
          不落库、不判定、不报警」（同文件 3119 行）。
          而本框架的 `tick()` 在 IDLE 时**直接 return** ⇒ 开工之前一个数都看不到。
          在 通用台架 上这被"开工"这个动作掩盖了（操作员本来就要先开工）；
          一旦接上 标准试验台 这种**349 通道的试验台**，缺口就变成硬伤：
          要看任何一路读数都必须先给那一路开一道工序 —— 仪器台不该这么用。
        ★ 与 `tick()` 的边界（**只做允许的那几件事**）：
            ✅ 读输入量（AI/DI）与计算通道 —— 让屏幕上有数
            ❌ 不写输出量（AO/DO）—— 未开工就动继电器是安全事故
            ❌ 不判定、不产结论、不进判定台账
            ❌ 不落库（不建记录文件、不写 CSV）
            ❌ 不报安全事件（安全联锁发生在开工之后；监视态只如实显示）
        ★ 返回 True 表示"这一拍确实采了样"。
        """
        if self.state != ExecState.IDLE:
            return False
        if not self.config.monitor_when_idle:
            return False
        # ★ 监视态也要先把驱动建起来 —— 但**不建记录器**（不落库是硬边界）。
        try:
            self._ensure_monitor_driver()
        except Exception:                                     # noqa: BLE001
            # 监视是"锦上添花"，建驱动失败不能把通道打成 ERROR
            # （那会凭空造出一个"故障"）。如实留空即可。
            return False
        now = time.monotonic()
        # ★ 监视态静音（只关日志，不改取值）：开机不该刷 ERROR，见 `_read_channels`。
        self._monitor_quiet = True
        try:
            self._read_channels()
            self._last_read_ts = now
            self._run_calc(now)
        except Exception:                                     # noqa: BLE001
            # 同上：监视拍失败只在值上体现（None），不改通道状态。
            return False
        finally:
            self._monitor_quiet = False
        return True

    def _ensure_monitor_driver(self):
        """监视态用的驱动：只建一次，不复用开工那套（开工时 `start()` 会重建）。"""
        if self._driver is not None:
            return
        self._driver = create_driver(self.config.driver_type, self.config.driver_config)
        # ★ --sim-auto-ack：与 start() 同口径的模型包装（第二接线点）。
        if self.config.sim_auto_ack:
            from framework.sim_model_hook import maybe_wrap
            self._driver = maybe_wrap(self._driver, self.config.profile_dir)
        drv_cfg = dict(self.config.driver_config or {})
        drv_cfg.setdefault('profile_dir', self.config.profile_dir)
        drv_cfg.setdefault('channels', list(self._channels.values()))
        drv_cfg.setdefault('cmm_limits', (self._load_thresholds() or {}).get('cmm_limits', {}))
        try:
            self._driver.init(drv_cfg)
        except Exception:
            try:
                self._driver.close()
            except Exception:                                 # noqa: BLE001
                pass
            self._driver = None
            raise

    @synchronized
    def tick(self):
        """执行一拍。每 sample_interval_s 调一次。

        ★ 采样与推进分离（照 通用台架 规格「插上电池无论充不充电都要能看到电压温度」）：
          - IDLE / FINISHED / ABORTED / ERROR：不做事
          - PAUSED：只采样 + 记录 + 压趋势，不推进状态机
          - RUNNING：采样 + 安全检查 + 推进状态机 + 写命令 + 记录

        ★ 2026-11-10 Gemini 体检 H1 修：整拍持 `_state_lock`（RLock，与
          start/stop/abort/pause 互斥）。原先 tick **无锁**：stop() 与 tick 交错时，
          `_cleanup()` 把 `_driver` 置 None 的瞬间 tick 正在 `_read_channels()`
          ⇒ AttributeError 被兜底 except 抓成 `Unexpected: ...` ⇒ **正常停机被刷成
          ERROR**（状态撒谎，现场排查方向全错）。加锁后两种交错都收敛：
          tick 先完 → stop 正常收尾；stop 先拿锁 → tick 醒来见 IDLE 直接 return。
          tick 内部调 abort()（安全互锁）走重入，无死锁。
        """
        if self.state in (ExecState.IDLE, ExecState.FINISHED,
                          ExecState.ABORTED, ExecState.ERROR):
            return

        now = time.monotonic()

        try:
            # 1. 读全部 AI/DI 通道（RUNNING / PAUSED 都读）
            self._read_channels()
            self._last_read_ts = now

            # 2. ★ 安全互锁（超温/超压/充放电互锁）—— 暂停态也检查
            ev = self._safety.check_all(
                self._last_values,
                temp=self._get_temperature(),
                voltage=self._get_voltage(),
                charge_current=self._get_value('CHARGE_CURR'),
                discharge_current=self._get_value('DISCHARGE_CURR'))
            if ev:
                self._safety_events.extend([e.to_dict() for e in ev])
                lv = max((e.level for e in ev), key=lambda level: {
                    'OK': 0, 'WARN': 1, 'PAUSE': 2, 'ABORT': 3
                }.get(level, 0))
                if lv == 'ABORT':
                    self.abort('SAFETY: ' + '; '.join(e.message for e in ev))
                    return
                # PAUSE 级：只暂停，不中止
                if lv == 'PAUSE' and self.state == ExecState.RUNNING:
                    self.state = ExecState.PAUSED

            # 3. ★ 计算层：求值全部计算通道（照 标准试验台 的 CE_* 通道）
            self._run_calc(now)

            # 3.5 ★★ 数据可信性闸门（**先于判定**，照 通用台架 §P1「状态先于数值」）
            #   ★ 真实缺陷：`Thresholds.gate_check` 一直存在但**从未被调用** ——
            #     规格要求"数据可不可信"先于"合不合格"，而运行时根本没跑这道闸：
            #     陈旧/超量程的数据会一路进判定，且 R-2「门控拒绝率」永远没有数据。
            gate_problems = self._thresholds.gate_check(
                {'voltage': self._get_voltage()}, now, self._fresh_ts())
            self._gate_total += 1
            if gate_problems:
                self._gate_rejects += 1
                self._gate_last = gate_problems

            # 4. ★ 判稳：把关键量压入稳定性追踪器
            self._feed_stability(now)

            # 4.5 ★★ 抓取值（照 标准试验台 Loop-4，需求方裁定 A：自动 + 手动）
            #   ① 手动请求优先（操作员点了「抓取/重抓」⇒ 立即抓、允许覆盖）
            #   ② 否则自动：稳定后抓一次，已抓不覆盖
            if self._capture_request:
                self.capture_now(reason='manual')
                self._capture_request = None
            else:
                self._auto_capture(now)

            _para = self._engine.current_paragraph
            _tp = self._engine.current_test_point
            _pn = _para.para_num if _para else ''
            _ti = _tp.tp_id if _tp else ''
            _od = _tp.order if _tp else 0

            # 5. 暂停态：只采样与记录，不推进
            if self.state == ExecState.PAUSED:
                # ★★ --sim-auto-ack：MANUAL 步自动 ack。
                #   ★ 只认**工序暂停**（`engine._paused`，操作员确认步）；
                #     安全互锁造成的 PAUSE（第 2 步置的 state）**绝不**自动 ack ——
                #     安全暂停必须等人。
                #   ★ 时序：进暂停拍已写本步命令（见 6.5）⇒ 等 1 s 让命令生效，
                #     再应用该步声明的 `sim_precondition` 物理前态（C4，数据驱动、
                #     白名单校验在模型侧），然后推进。无声明 ⇒ 直接推进。
                if (self.config.sim_auto_ack and self._engine is not None
                        and self._engine.is_paused):
                    if self._pause_ack_t is None:
                        self._pause_ack_t = now
                    elif now - self._pause_ack_t >= 1.0:
                        self._pause_ack_t = None
                        sim = getattr(self._driver, 'sim_model', None)
                        if sim is not None and _tp is not None:
                            pre = getattr(_tp, 'sim_precondition', None) or {}
                            if pre:
                                sim.apply_precondition(pre)
                        self.advance_step()
                        return
                # ★ WP4：暂停态同样**周期重发**互锁状态量 —— 暂停步每拍仍在
                #   采样（趋势照跑），显式通道也应每拍反映当前状态（对端丢帧
                #   不丢状态）。命令通道保持既有行为：只在**进暂停那一拍**写
                #   （见 6.5），这里不重复写命令，只重发互锁状态量。
                self._flush_interlocks()
                self._recorder.record(_pn, _ti, _od, self._last_values, 'PAUSED')
                self._push_trend(_pn, _ti, _od)
                return
            self._pause_ack_t = None

            # 6. 推进工序状态机（仅 RUNNING）
            voltage = self._get_voltage()
            terminate = self._check_terminate()
            action = self._engine.tick(now, voltage=voltage, terminate=terminate)

            # 6.5 本步要求人工确认 → 切 PAUSED
            if self._engine.is_paused:
                self.state = ExecState.PAUSED
                # ★★ 真实缺陷（2026-10-08 实测抓到）：暂停步**也要写命令通道**。
                #   原实现在这里直接 `return`，而 `_write_commands()` 在它**之后**才调用 ⇒
                #   凡是 `pause=true` 的步（如「标准充电」的 SETUP 步，它声明
                #   `PL010(充电继电器)=1`）**声明的输出永远不会下发**。
                #   后果：开工后充电继电器始终断开 ⇒ 电流读数恒为 0、
                #   整轮测试判不合格 —— 而现场看到的只是"点了开工但没电流"。
                #   ★ 为什么暂停步更要写：暂停步通常是"等人装好电池/确认接线"，
                #     它声明的往往是**这一步就该生效的准备动作**（合继电器、置模式字）；
                #     不写等于把现场的准备动作吞掉。
                self._write_commands()
                self._recorder.record(_pn, _ti, _od, self._last_values, 'PAUSED')
                self._push_trend(_pn, _ti, _od)
                return

            # 7. ★ 判定：对本步的每个参数做判定（三级阈值）
            #   闸门拒绝 ⇒ 这一拍的数据不可信 ⇒ **不判 PASS/FAIL**，记 UNKNOWN。
            #   ★ 为什么不直接中止：闸门说的是"这个数不可信"，不是"设备有危险"；
            #     危险由第 2 步的安全互锁负责，两者不能混。
            if gate_problems:
                verdict = VERDICT_UNKNOWN
                self._judge_report.add(_pn, _ti, '（闸门）', self._get_voltage(),
                                       None, verdict, None, '；'.join(gate_problems))
            else:
                # ★★ 2026-10-08 修（**Gemini 全项目扫描 + 回代码验真**确认真实缺陷）：
                #   必须把**推进前**的测试点传进去（`_tp`，在 `engine.tick()` 之前取的）。
                #   ★ 原写法只传 id，函数内部又自己去读 `self._engine.current_test_point` ——
                #     而 `engine.tick()` 满足条件时会**当场 `advance()`**（`current_idx++`）⇒
                #     此时读到的是**新步**：于是"**新步的参数** 比对 **本拍（旧步）的读数**"，
                #     并把结论记在**旧步**名下（`_pn/_ti` 是推进前取的）。
                #   ★ 后果（现场形态）：换步那一拍产生一条**张冠李戴**的判定 ——
                #     例如 CHARGE→REST 的换步拍，会拿 REST 步声明的参数去判 CHARGE 步的
                #     最后一拍读数，可能凭空多出一条 FAIL/UNKNOWN，而报告上完全看不出异常。
                #   ★ 为什么传对象而不是"再取一次 id"：判定的**参数来源**与**读数来源**
                #     必须来自**同一个测试点**，传对象才把这个约束写进签名里。
                verdict = self._judge_current_step(_pn, _ti, _tp)
            self._last_result = verdict

            # 7.5 ★ WP6 跳转分支（照 标准试验台 Agenda 表 12 Branching）：
            #   本步判出 PASS/FAIL 且**判定的那个测试点**声明了对应跳转 ⇒
            #   定位目标步并跳转（向前/向后均可，防循环计数在引擎侧，上限 64）。
            #   ★ 只在 STAY/NEXT 时处理：引擎已 DONE（跑完）/ABORT（超时中止）
            #     的工序不允许被一个迟到的判定复活或改写结局。
            #   ★ 判定步传**对象** `_tp`（不是再读 current_test_point）：
            #     第 6 步的 tick 可能已线性推进，此时读到的会是新步
            #     （同 `_judge_current_step` 的 `tp` 形参约束）。
            #   ★ 跳转**之后**第 8 步的 `_write_commands()` 写的就是**目标步**
            #     的命令（current_test_point 已是目标步）⇒ 目标步声明的输出
            #     从跳转的下一拍起生效；本拍的记录行仍属于被判步（证据链不串）。
            if (action in (ACT_STAY, ACT_NEXT)
                    and verdict in (VERDICT_PASS, VERDICT_FAIL)):
                _jmp = self._engine.apply_jump(
                    _tp, 'pass' if verdict == VERDICT_PASS else 'fail', now)
                if _jmp is not None and _jmp.get('error'):
                    # ★ 跳转被拒（目标不存在 / 超上限）⇒ ERROR 留证后清理。
                    #   目标不存在：JSON 档案无编译期检查，这里是运行时兜底
                    #   （YAML 路径已在编译期 fail-closed 拦下）。
                    self.state = ExecState.ERROR
                    self._error = _jmp['error']
                    self._cleanup()
                    return

            # 8. 写命令通道（根据当前步骤的 params）
            self._write_commands()

            # 5. 记录一行 + 压趋势
            self._recorder.record(_pn, _ti, _od, self._last_values, self._last_result)
            self._push_trend(_pn, _ti, _od)

            # 6. 处理状态机动作
            if action == ACT_DONE:
                self.state = ExecState.FINISHED
                self._cleanup()
            elif action == ACT_ABORT:
                self.state = ExecState.ABORTED
                self._error = 'Max time exceeded'
                self._cleanup()
            elif action == ACT_NEXT:
                pass  # 自动进到下一步了，继续跑

        except DriverOffline as e:
            self.state = ExecState.ERROR
            self._error = f'Driver offline: {e}'
            # ★★ 链路故障必须留证（原先这里**完全不打日志**）。
            #    这是"安全事件级"的信息：工位因为链路断了而中止，
            #    而此前只写进 `self._error`（进程内存里的一个字符串）——
            #    运行结束就没了，事后追查"这一炉为什么废了"没有任何记录。
            #    用 `ats922.*` 命名空间才能被 logging_setup 装上的 handler 落盘。
            import logging
            logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                'LINK LOST，工位中止：%s', e)
            self._cleanup()
        except DriverError as e:
            self.state = ExecState.ERROR
            self._error = f'Driver error: {e}'
            import logging
            logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                'DRIVER ERROR，工位中止：%s', e)
            self._cleanup()
        except Exception as e:
            self.state = ExecState.ERROR
            self._error = f'Unexpected: {e}'
            # ★ 非预期异常必须带**堆栈**（exc_info）：只有一行消息时，
            #   事后根本看不出是哪一行炸的 —— 这类错误的排查完全依赖堆栈。
            import logging
            logging.getLogger(f'ats922.CH{self.config.channel_index}').critical(
                'UNEXPECTED，工位中止：%s', e, exc_info=True)
            self._cleanup()

    @synchronized
    def pause(self):
        """暂停（RUNNING → PAUSED）。"""
        if self.state == ExecState.RUNNING:
            self.state = ExecState.PAUSED

    @synchronized
    def resume(self):
        """恢复（PAUSED → RUNNING）。"""
        if self.state == ExecState.PAUSED:
            self.state = ExecState.RUNNING

    @synchronized
    def advance_step(self):
        """人工推进到下一步（PAUSED 状态下按"继续"按钮）。
        ★ 2026-11-09（审计 H1）：返回 (advanced, reason) —— 非 PAUSED 时**如实**
          报"未推进+原因"。UI 不得对自动步/未开工通道谎报"已推进"（不造假红线：
          操作员误以为工序前进了会提前做下一步物理动作）。"""
        if self.state == ExecState.PAUSED and self._engine:
            self._engine._paused = False
            self._engine.advance(time.monotonic())
            self.state = ExecState.RUNNING
            return True, ''
        _why = {ExecState.RUNNING: '本步自动运行中（非等待人工操作；如需手动推进先「暂停」）',
                ExecState.IDLE: '未开工（先「启动」工序）',
                ExecState.FINISHED: '工序已完成',
                ExecState.ABORTED: '工序已中止',
                ExecState.ERROR: '工序处于错误状态'}.get(self.state,
                '当前状态不允许人工推进')
        return False, _why

    @synchronized
    def seek_to(self, idx: int, reason: str = 'manual') -> dict:
        """手动跳到指定步，**跳转前先把当前（被离开）这一步的实测值抓取定格**。

        ★ 2026-11-10（J：P2 工步进行中可选上一步/某一步，点「下一步」抓当前数据）：
          整段在 `@synchronized` 锁内 ⇒ 与采样线程 `tick()` 互斥，
          「抓」和「跳」之间不会有半拍插进来 —— 抓取值归因到**被离开的那一步**
          （`_captures[step_key]`，step_key 还是旧步的），而不是跳完后的新步。
          （若先跳再抓，抓的就变成新步的数据，旧步的读数就丢了。）

        返回：
          {'ok': False, 'error': str} —— 前置不满足（未开工/无引擎/越界/跳当前步）；
          {'ok': True, 'from': str, 'to': str, 'captured': {通道: 记录}} ——
            `captured` 是本次跳转前对**旧步**的抓取结果（空字典 = 该步无可抓参数，
            属正常情况，不算失败）。
        """
        if not self._engine:
            return {'ok': False, 'error': '未载工序，无法跳转'}
        if self.state not in (ExecState.RUNNING, ExecState.PAUSED):
            return {'ok': False,
                    'error': {'IDLE': '未开工（先「启动」工序）',
                              'FINISHED': '工序已完成',
                              'ABORTED': '工序已中止',
                              'ERROR': '工序处于错误状态'}.get(
                                  self.state, '当前状态不允许跳转')}
        now = time.monotonic()
        old_key = self._engine.step_key
        old_tp = self._engine.current_test_point
        # 1) 先抓被离开的一步（capture_now 同步读稳定窗口/瞬时值，reason 留证）
        captured = self.capture_now(reason) or {}
        # 2) 再跳
        res = self._engine.goto_index(idx, now, kind='manual',
                                      message=f'手动跳转：{old_tp.tp_id if old_tp else "?"} → '
                                              f'{self._engine.steps[idx][1].tp_id if 0 <= idx < len(self._engine.steps) else "?"}')
        if res is None:
            return {'ok': False,
                    'error': '没有可执行的操作：目标就是当前步，或工序已结束'
                             '（注意：本步数据已按本次抓取定格）'
                             if captured else '目标就是当前步（或工序已结束），无需跳转'}
        if isinstance(res, dict) and res.get('error'):
            # 越界：抓取已经发生（定格在旧步）——如实告诉 UI，别让"抓了没跳"显得成功
            return {'ok': False, 'error': res['error'], 'captured': captured}
        return {'ok': True,
                'from': old_key,
                'to': f"{res['to_idx']}:{res['to_tp'].tp_id}",
                'captured': captured}

    @synchronized
    def abort(self, reason: str = ''):
        """中止测试。"""
        self.state = ExecState.ABORTED
        self._error = reason or 'User abort'
        self._cleanup()

    @synchronized
    def get_status(self) -> dict:
        """返回当前状态（给 UI 用）。"""
        para = self._engine.current_paragraph if self._engine else None
        tp = self._engine.current_test_point if self._engine else None
        # 本步参数的限值（给 UI 显示"当前判定依据"）
        step_params = []
        # ★★ 键用 step_key 而不是 tp_id：标准试验台 的 TestPointID **不唯一**
        #   （实测 340 个测试点只有 246 个唯一 ID），见 `procedure.step_key`。
        _cap = (self._captures.get(self._engine.step_key) or {}) if tp else {}
        if tp:
            for ps in (tp.params or []):
                link = (self._procedure.parameter_links or {}).get(ps.param_link, {})
                tgt = (link.get('ts_param') or '').replace('{n}', str(self.config.channel_index))
                _c = _cap.get(tgt) or {}
                # ★★ 2026-10-08（需求方口径）：界面/报告显示**人看名**，不显示通道名。
                #   ★ 用**已建立好的**名字，不另造：
                #     `label` = 通道描述的**短名**（`电池电压 CH0` → `电池电压`，
                #               口径与 P1 读数格的 `opts.short` 完全一致：只剥后缀、不改词）；
                #     `desc`  = 通道描述全名（含通道后缀，可追溯）；
                #     `channel`/`alias` 仍带出去（契约标识与工序别名，供 tooltip 追溯）。
                _ch_obj = self._channels.get(tgt)
                step_params.append({
                    'link': ps.param_link,
                    'alias': link.get('alias', ps.param_link),
                    'label': (_ch_obj.short_label if _ch_obj is not None else tgt),
                    'desc': (_ch_obj.description if _ch_obj is not None else ''),
                    'channel': tgt,
                    'nominal': ps.nominal, 'low': ps.low_lim, 'high': ps.high_lim,
                    'stability_s': ps.stability_s,
                    # ★★ 稳定判据的容差与"要求稳定多少秒"分开给出（照 标准试验台 两段式）：
                    #   `need_stable_s` = TestPointStab（秒）；`stability_tol` = Stability Criteria。
                    #   ★ 界面必须能说清"为什么还没抓" —— 是没稳，还是稳了但不够久。
                    'need_stable_s': (self._need_stable_s(ps, tp) or None),
                    'stability_tol': self._stability_tol(tgt, ps),
                    'stable_for_s': (round(self._stability.stable_since(f'cap_{tgt}') and
                                           (time.monotonic()
                                            - self._stability.stable_since(f'cap_{tgt}')), 3)
                                     if self._stability.stable_since(f'cap_{tgt}') else None),
                    'measured': self._last_values.get(tgt),
                    # ★★ 抓取值（照 标准试验台 Loop-4）：`captured` = 稳定后取的平均，
                    #   定格不变；`captured_at/reason/stable` 说明"什么时候、怎么抓的"。
                    #   UI 把「目标值 / 抓取实测值 / 限值」并排显示，就是"步骤与实测一起看"。
                    'captured': _c.get('value'),
                    'captured_mean': _c.get('mean'),
                    'captured_reason': _c.get('reason', ''),
                    'captured_stable': _c.get('stable'),
                    'captured_at': _c.get('at'),
                    # ★ 抓取时"已连续稳定多少秒"（保守下界）—— 现场要能回答
                    #   "这个值是稳定了多久之后取的"。
                    'captured_stable_for_s': _c.get('stable_for_s'),
                    'display': ps.display, 'report': ps.report,
                })
        return {
            'channel': self.config.channel_index,
            'state': self.state.value,
            'error': self._error,
            'stop_note': self._stop_note,
            'procedure': self._procedure.procedure_id if self._procedure else '',
            'paragraph': para.para_num if para else '',
            'paragraph_name': para.para_name if para else '',
            'test_point': tp.tp_id if tp else '',
            'msg': self.current_msg,
            'progress': list(self.progress) if self._engine else [0, 0],
            'values': {k: v for k, v in self._last_values.items()},
            # ★ 读数格副行要用的三样（照 通用台架 §5.3「raw 0741 · 12 s 前 ●」）：
            #   原始码值 / 距今多少秒 / 绝对时刻
            'raw': dict(self._last_raw),
            # ★ 新鲜度以**最后一次有效读数**为准（不是"最后一次读尝试"）。
            #   原实现用读尝试时刻 ⇒ 每拍都刷新 ⇒ "陈旧"永远不触发、指示灯形同虚设。
            'age_s': (round(time.monotonic() - self._fresh_ts(), 1)
                      if self._fresh_ts() is not None else None),
            'ts': (time.time() - (time.monotonic() - self._fresh_ts())
                   if self._fresh_ts() is not None else None),
            #: 诊断用：距最后一次**读尝试**多久（与 age_s 分开，避免再次混淆语义）
            'read_age_s': (round(time.monotonic() - self._last_read_ts, 1)
                           if self._last_read_ts is not None else None),
            #: 数据可信性闸门（R-2 口径）：拒绝拍数 / 采样拍数 + 最近一次拒绝原因
            'gate_total': self._gate_total,
            'gate_rejects': self._gate_rejects,
            'gate_last': list(self._gate_last),
            'result': self._last_result,
            'csv_file': self._recorder.filepath if self._recorder else '',
            # ★ 新增：四个引擎的状态
            'step_params': step_params,
            'calc_values': dict(self._calc_values),
            'calc_dangling': list(self._calc_dangling),
            'judge_summary': self._judge_report.summary(),
            'safety_events': self._safety_events[-8:],
            'safety_level': self._safety.highest_level,
            # ★★ 2026-10-08 新增（Gemini 扫描 + 验真）：档案**缺哪条安全限值**。
            #   ★ 为什么必须下发：原实现"缺键就静默回退 60℃/7.7V"，
            #     其中温度回退到 **60** 会让 45~60℃ **不再报警**（保护范围被悄悄放宽，
            #     且没有任何迹象）。现在改成"缺就不判该条"，但**必须让人看得见** ——
            #     否则只是把"悄悄放宽"换成了"悄悄不判"，同样危险。
            'safety_config_notes': list(getattr(self._safety, 'config_notes', []) or []),
            'loops': (self._loops.status_all(self._last_values) if self._loops else []),
            # ★ WP6（2026-11-08）：跳转分支运行态 —— 界面/报告可回答
            #   "这次跑跳了几次、每次从哪跳到哪、因为 pass 还是 fail"。
            'jumps': (self._engine.jump_count if self._engine else 0),
            'jump_trace': (list(self._engine.jump_trace) if self._engine else []),
            # ★ WP4（2026-11-08）：显式互锁状态量（loop_freeze/loop_inhibit/
            #   auto_manual/ui_screen；详见 `interlock_status` 说明）。
            'interlock': self.interlock_status(),
            'trend': list(self._trend)[-60:],
        }

    @synchronized
    def stop(self):
        """停止并清理。

        ★ 正常"停止"必须回到 IDLE，不能进 ABORTED。
          原因（实测踩到）：start_channel 只在 state==IDLE 时才真正 start()，
          而原来 stop() 把状态设成 ABORTED ⇒ **停过一次就再也起不来**，
          且 /api/start_all 还会返回 ok:true，静默空转，非常难查。
          ABORTED 只留给"非正常中止"（安全触发 / 用户中止）；正常停止记在
          _stop_note 里保留可读痕迹，不占用 _error（_error 在界面上是报警位）。
        """
        if self.state in (ExecState.RUNNING, ExecState.PAUSED):
            self.state = ExecState.IDLE
            self._stop_note = 'User stop'
            self._error = None
        self._cleanup()

    # --- 内部方法 ---

    def _read_channels(self):
        """读全部 AI/DI 通道 → 存入 _last_values（工程量）与 _last_raw（原始码值）。

        ★ 原始码值一并留存：读数格副行要显示「raw 0741 · 12 s 前 ●」（照 通用台架 §5.3），
          「值是怎么来的」当场可自证 —— 否则现场分不清"换算错"还是"传感器坏"。

        ★★ 读失败必须留痕（原先是**完全静默**的，这是本轮修的真实缺陷）★
          原实现在 `except DriverError` 里只把值置 None 就结束。
          后果分两层：
            ① 单次抖动 → 界面读到空值，**日志里一个字都没有**，
               事后查"这一炉为什么数据断了"没有任何线索；
            ② 链路**持续**断开（如拔掉蓝牙 485）→ 每个 tick 都静默吞一次异常，
               `tick()` 照常返回、进程照常在跑，**看起来一切正常**，
               而实际上这台工位整段时间的数据全是 None。
               这是最坏的一种失败：**没有报错的失败**。
          ⇒ 现在按**状态变化**报警，而不是每次失败都报：
            持续断链只在"刚断开"那一刻记一条 error，恢复时记一条 info。
            理由：采样是秒级的，逐次报警会把日志在几分钟内刷成几个 GB
            （本工程刚因日志无轮转吃过大亏，不能再制造一个刷屏源）。
        """
        failed = []
        #: 本拍的失败按**归因**分开：配置缺失（改档案可修）vs 通信故障（查链路）。
        #  ★ 合并在一起会把"通道表没填地址"报成"链路断了"，把运维引向错误方向。
        self._cfg_missing = []
        self._io_failed = []
        inputs = [c for c in self._channels.values() if c.channel_type in ('AI', 'DI')]

        # ★★ 2026-10-08 新增（需求方裁定 B3：把 `machines.*.polls` 接上）：
        #   支持批量读的驱动 ⇒ **一帧读一组**，这组值来自**同一时刻**。
        #   ★ 为什么不是"快一点"的问题：逐条读时一组 8 个通道分 8 帧、跨 8 个瞬间；
        #     对"电压/电流要一起解释"（功率、效率、分组物理量映射）的场景，
        #     分属不同瞬间的值算出来的结果是**错的**，而界面看不出来。
        #   ★ 走 `read_batch` 后**失败语义保持一致**：拿到的仍是
        #     `(raw, val)`，`val is None` = 本次无读数 ⇒ 下面的处理完全共用。
        #   ★ 驱动不支持批量读（SIM / OPC UA）⇒ 自动退回逐条读（零回归）。
        batch = {}
        #: 最近一次批量读的异常（诊断用；为空表示没出错）。
        #  ★ 留痕而不是吞掉：批量读崩了会**静默退回逐条读** ——
        #    结果看起来"正常"，但原子性已经没了。必须能查出来。
        self._batch_error = ''
        if inputs and getattr(self._driver, 'supports_batch_read', False):
            try:
                batch = self._driver.read_batch(inputs)
            except Exception as _be:                          # noqa: BLE001
                # 批量读整体崩了 ⇒ 退回逐条读（**不因为一条路崩就放弃整拍**）
                batch = {}
                self._batch_error = str(_be)
        for name, ch in self._channels.items():
            if ch.channel_type in ('AI', 'DI'):
                try:
                    if name in batch:
                        raw, val = batch[name]
                    else:
                        raw, val = self._driver.read_with_raw(ch)
                    self._last_raw[name] = raw
                    # 通道级时间平均滤波（照 标准试验台 Time Avg ms）：仅当时间平均窗口大于
                    # 采样间隔时才做跨拍滑动均值（如 1Hz 下 time_avg_ms=5000 或 10Hz 下 1000ms），
                    # 1Hz 下 time_avg_ms<=1000 每拍单样零滞后；换步时清空防跨步污染。
                    _tavg_ms = getattr(ch, 'time_avg_ms', 0) or 0
                    if (val is not None and ch.channel_type == 'AI'
                            and not isinstance(val, bool)
                            and _tavg_ms > int(self.config.sample_interval_s * 1000)):
                        win_s = float(_tavg_ms) / 1000.0
                        t_now = time.monotonic()
                        from collections import deque as _dq
                        buf = self._time_avg_buf.setdefault(name, _dq(maxlen=256))
                        buf.append((t_now, float(val)))
                        while len(buf) > 1 and (t_now - buf[0][0]) >= win_s:
                            buf.popleft()
                        if len(buf) > 1:
                            val = sum(x[1] for x in buf) / len(buf)
                    self._last_values[name] = val
                    # ★ 只有**真读到值**才刷新新鲜度时钟：读失败/读到 None 不算"数据是新的"
                    if val is not None:
                        self._last_valid_ts[name] = time.monotonic()
                except DriverError as e:
                    self._last_raw[name] = None
                    self._last_values[name] = None
                    failed.append(e)
                    # ★★ 区分**配置缺失**与**通信故障**（2026-10-08 建 标准试验台 档案时修）。
                    #   两者都抛 DriverError，但归因完全不同：
                    #     配置缺失（如通道没填 OPC 节点）⇒ 改档案就能修，**不是链路问题**；
                    #     通信故障 ⇒ 要查链路/对端。
                    #   原实现一视同仁记成 `LINK LOST` ⇒ 日志把运维引向错误方向
                    #   （实测：标准试验台 源表 30/349 条没节点，一开工就报"链路中断"）。
                    if 'OpcNodeMissing' in type(e).__name__:
                        self._cfg_missing.append(name)
                    else:
                        self._io_failed.append(name)

        # ★ 配置缺失单独报（一次一条，说清"是档案缺配置、不是断链"）
        #   ★★ 但**监视态（未开工）一律不报**（2026-10-08 建 标准试验台 档案时踩到）：
        #     实测服务一启动就刷出 20+ 条 `ERROR 通道表缺配置`，每条一个通道号
        #     （CH4/CH6/CH7/CH10…）。而这些通道只是**本机没接那个传感器**，
        #     并不是故障 —— 开机就刷 ERROR 会把真正的故障淹掉
        #     （与"假警报让真警报贬值"同一条）。
        #     ⇒ 判据：**没开工就没有"本次作业"可言**，也就无所谓"配置缺不缺"。
        #       第一次真正采样（开工）时再报，那时它才是一条有意义的告警。
        if self._cfg_missing and not self._cfg_missing_logged and not self._monitor_quiet:
            self._cfg_missing_logged = True
            import logging
            logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                '通道表缺配置：%d 个通道没有可用寻址信息（**不是通信故障**，'
                '改档案即可修）：%s%s',
                len(self._cfg_missing), '、'.join(self._cfg_missing[:3]),
                '…' if len(self._cfg_missing) > 3 else '')

        # ★ 按"链路状态是否发生变化"报警（不逐次刷屏）
        #   ★ 监视态同样不报：理由与上面「配置缺失」一致 ——
        #     没开工就没有作业，开机刷「链路中断」会把真故障淹掉。
        if self._io_failed and not self._monitor_quiet:
            if self._link_down_logged is False or self._link_down_logged is None:
                self._link_down_logged = True
                import logging
                reason = ''
                if hasattr(self._driver, 'degraded_reason'):
                    try:
                        reason = str(self._driver.degraded_reason() or '')
                    except Exception:                         # noqa: BLE001
                        reason = ''
                logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                    'LINK LOST：本次采样 %d/%d 路读失败%s',
                    len(self._io_failed), len(self._channels),
                    f'；原因：{reason}' if reason else f'；首个错误：{self._io_failed[0]}')
        elif self._link_down_logged:
            self._link_down_logged = False
            import logging
            logging.getLogger(f'ats922.CH{self.config.channel_index}').info(
                'LINK RESTORED：采样恢复正常')

    def _fresh_ts(self) -> Optional[float]:
        """本通道"最新一次有效读数"的时刻（无任何有效值时 None）。

        ★ 逐通道取最新：一个通道内只要还有一路在正常更新，就不该把整通道判成陈旧；
          真正的陈旧是"这一通道已经没有任何新鲜数据进来"。
        """
        return max(self._last_valid_ts.values()) if self._last_valid_ts else None

    def _drive_loops(self):
        """驱动 PID 回路，并把输出写回命令通道。

        ★★ 2026-10-08：让 `LoopBank.update_all()` **真的有生产调用者**。
          修前状态：PID 八个接口、限速、抗积分饱和、输出回读全都写好了、
          单元测试也过，但 `update_all()` 在**生产代码里零调用者** ——
          `_write_commands()` 直接按工序 params 写通道，**完全不经过 PID**。
          ⇒ 能力齐备但运行时永不执行（同 `p12Check` / `TestPoint.until` 的形态）。

        ★ 三层护栏（这套回路在本档案上是**未就绪**的，不能让它悄悄跑）：
          ① `LoopBank.enabled` 为假 ⇒ 直接不驱动（本档案 `enabled=false`）；
          ② 启用但**通道不齐备** ⇒ 记一条 error 并**不驱动**（fail-closed），
             理由：缺通道时 `reads.get()` 返回 None，PID 会拿 None 继续算，
             **不报错、算出垃圾输出、还可能真写到执行器上**；
          ③ 只有"启用 + 通道齐备"才真正驱动。
        ★ 为什么这不算"过度设计"：本档案实测每个回路 **8 个接口缺 7 个**，
          一旦有人把 `enabled` 改成 true（以为只是开个开关），
          护栏 ② 是唯一能挡住"控制是假的、但看起来在跑"的东西。
        """
        if not self._loops:
            return
        if not getattr(self._loops, 'enabled', False):
            return
        if self._loops_channel_problem is None:
            # 首次驱动前自检一次（通道表在会话内不变，不必每拍查）
            names = {c.name for c in self._channels.values()}
            probs = self._loops.enable_check(names)
            self._loops_channel_problem = probs
            if probs:
                import logging
                logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                    'PID 回路已启用但接口通道不齐备，**拒绝驱动**（fail-closed）：%s',
                    '；'.join(probs[:3]))
        if self._loops_channel_problem:
            return
        # ★ 工程值优先：原实现先放 _last_values 再 update(_last_raw) 会把工程值覆写成原始码值！
        reads = dict(self._last_raw)
        reads.update({k: v for k, v in self._last_values.items() if v is not None})
        # ★★ 2026-10-08 补（需求方裁定 C3：接上 标准试验台 理念 7「输出回读 OPR」）：
        #   `update_all` 会把"下了令没动作"的回路写进 `ctx['loop_mismatch']`，
        #   这里把它**真的报出来** —— 改之前 `output_mismatch()` 的结果**无人使用**，
        #   "命令发出去了、执行器没动"永远发现不了。
        #   ★ 报成**安全事件**而不是普通日志：这条的现场含义是
        #     "你以为在控制，其实没有" —— 在充放电/液压场景里是危险的。
        #   ★ 按"状态变化"报，不逐拍刷屏（采样是秒级的，逐拍报会灌满日志）。
        _loop_ctx = {'channel': self.config.channel_index}
        # ★ WP4：把 executor 持有的互锁状态量**单向**同步给 Bank（每拍全量，
        #   单一来源、不漂移）；`update_all` 将其与现场通道读值 OR 合并后
        #   传给 PID.update（见 pid.py LoopBank.interlock 的说明）。
        self._loops.interlock = {i: dict(st)
                                 for i, st in self._interlock_loops.items()}
        try:
            outs = self._loops.update_all(reads, _loop_ctx,
                                          dt=self.config.sample_interval_s)
        except Exception as e:                                # noqa: BLE001
            import logging
            logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                'PID 回路驱动失败：%s', e, exc_info=True)
            return
        # ---- OPR 失配 → 安全事件（状态变化才报）----
        _mm = _loop_ctx.get('loop_mismatch') or []
        _mm_key = tuple(sorted(m['loop'] for m in _mm))
        if _mm_key != getattr(self, '_opr_mismatch_key', None):
            self._opr_mismatch_key = _mm_key
            if _mm:
                import logging
                for m in _mm:
                    logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                        'OPR 输出回读失配：回路 %s(%s) 指令=%s 回读=%s 差 %.2f%% > %.2f%% '
                        '—— **下了令没动作**（执行器/接线/回读通道需查）',
                        m['loop'], m['name'], m['cmd'], m['opr'],
                        m['diff_pct'], m['tol_pct'])
                self._safety_events.append({
                    'kind': 'OPR_MISMATCH', 'level': 'WARN',
                    'message': (f"{len(_mm)} 个 PID 回路输出回读失配"
                                f"（指令与回读不符 ⇒ 可能下了令没动作）："
                                + '、'.join(f"回路{m['loop']}" for m in _mm[:3])),
                    'detail': _mm,
                })
            elif getattr(self, '_opr_mismatch_seen', False):
                import logging
                logging.getLogger(f'ats922.CH{self.config.channel_index}').info(
                    'OPR 输出回读已恢复正常')
        self._opr_mismatch_seen = bool(_mm)
        # 把回路输出写回各自的 out_channel（写失败只记不抛：一拍写不出去不该废掉整轮）
        for idx, val in outs.items():
            pid = self._loops.get(idx)
            if not pid:
                continue
            out_name = (pid.cfg.out_channel or '').replace('{n}', str(self.config.channel_index))
            ch = self._channels.get(out_name)
            if ch is None or val is None:
                continue
            try:
                self._driver.write(ch, float(val))
            except DriverError as e:
                import logging
                logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                    'PID 输出写失败 %s = %s：%s', out_name, val, e)

    def _write_commands(self):
        """根据当前步骤的 params 写命令通道。"""
        tp = self._engine.current_test_point
        if not tp:
            return
        _first_cmd_write = (self._cmds_written_tp is not tp)
        _wrote_any_cmd = False
        for ps in tp.params:
            if ps.nominal is None:
                continue
            link = self._procedure.parameter_links.get(ps.param_link, {})
            ts_param = link.get('ts_param', '')
            if not ts_param:
                continue
            # 替换 {n} 占位符
            ch_name = ts_param.replace('{n}', str(self.config.channel_index))
            ch = self._channels.get(ch_name)
            if ch and ch.channel_type in ('DO', 'AO', 'VAO'):
                try:
                    self._driver.write(ch, ps.nominal)
                    self._last_values[ch_name] = ps.nominal
                    _wrote_any_cmd = True
                except DriverError as e:
                    # 照 Gemini 审查缺陷 2.3 修复：写失败必须报警，不能静默
                    # ★ 用 `ats922.*` 命名空间：只有挂在这个命名空间下的 logger
                    #   才会被 framework/logging_setup.py 装上的 handler 接住并落盘。
                    #   用裸 `logging.getLogger('ATS922.CH0')` 也能"记录"，
                    #   但**不会进日志文件** —— 报警等于没报。
                    import logging
                    logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                        'WRITE FAILED %s = %s: %s', ch_name, ps.nominal, e)
                    self._last_values[ch_name + '_WRITE_ERR'] = str(e)
        # ★ 工序声明的命令下完之后，让 PID 回路也跑一拍（若该档案启用了且通道齐备）。
        #   放在这里而不是 `tick()` 里：`_write_commands()` 是"本拍的控制出口"，
        #   回路输出也是控制 —— 两个出口收在一处，将来改控制流程不会漏掉一个。
        #   ★ 顺序有意为"先工序、后回路"：工序写的是**模式/使能**类命令，
        #     回路写的是**连续调节量**；回路读到的是本拍采样的值（先采后控），
        #     若回路先跑，它写的输出会在同一拍被工序命令覆盖。
        self._drive_loops()
        # ★ 若本步首次下发了 DO/AO/VAO 控制命令，清空首拍命令生效前压入的旧采样，
        #   避免"命令前 0A + 命令后 40A"在同一 5s 稳态窗里产生 4 拍虚假"未稳定"。
        if _first_cmd_write and _wrote_any_cmd:
            self._reset_capture_windows()
        # ★ C5-B 标记：本步命令（含"无可写命令通道"的情况）到此已下完。
        #   用**对象同一性**记录（TestPointID 不唯一，不能用 id 字符串）；
        #   `_judge_current_step` 拿判定步对象与之比较，换步/换工序即失效。
        self._cmds_written_tp = tp
        # ★ WP4：互锁状态量也在"本拍控制出口"统一写（同 `_drive_loops` 收口
        #   的理由：控制出口只有一处，将来改控制流程不会漏掉一路）。
        self._flush_interlocks()

    # ---------- ★ WP4 显式互锁通道（照 标准试验台 四类显式通道） ----------
    # 互锁写出的通道名模板。`{n}` 替换：loop_* → **回路号**（与 loops.json
    # 的 `{n}` 约定一致）；ui_screen → **工位/通道号**。
    # ★ 命名契约：`DO_CH<n>_...` / `AO_CH<n>_...`（`DQ_` 前缀不被通道命名
    #   正则允许 —— 见 framework/profiles.py 的 channel pattern）。
    # ★ 实机地址：通用台架 无实机映射证据（R3 不臆造）⇒ 档案只给**无地址**的
    #   Sim 通道；`_flush_interlock_channel` 的护栏保证"无地址 ⇒ 实机不写"。
    INTERLOCK_FREEZE_CH = 'DO_CH{n}_LOOP_FREEZE'
    INTERLOCK_INHIBIT_CH = 'DO_CH{n}_LOOP_INHIBIT'
    INTERLOCK_AM_CH = 'DO_CH{n}_LOOP_AM'
    UI_SCREEN_CH = 'AO_CH{n}_UI_SCREEN'

    @synchronized
    def set_loop_freeze(self, loop_idx: int, value: bool):
        """WP4：设置回路**冻结**显式状态量（对应 标准试验台 DI_HMI_PID_n_FRZ）。

        冻结语义 = PID.update 既有的 FROZEN 行为（输出保持、积分不积累）；
        本 API 只暴露状态，不新增任何安全逻辑。
        """
        self._set_loop_interlock(loop_idx, 'freeze', bool(value))

    @synchronized
    def set_loop_inhibit(self, loop_idx: int, value: bool):
        """WP4：设置回路**抑制**显式状态量（对应 标准试验台 DI_ATS_PID_n_INH）。

        抑制语义 = PID.update 既有的 INHIBIT 行为（本拍不输出、积分清零）。
        """
        self._set_loop_interlock(loop_idx, 'inhibit', bool(value))

    @synchronized
    def set_auto_manual(self, loop_idx: int, mode: str):
        """WP4：设置回路**自动/手动**显式状态量（对应 标准试验台 DI_ATS_PID_n_AM）。

        `mode`: 'AUTO' | 'MANUAL'（大小写不敏感）。
        ★ 手动的**数值**仍来自回路的 `man_channel` AI 读数（既有接口，零变化）；
          这里只声明"处于哪种模式"（模式切换的 bumpless 过渡是 PID.update 既有行为）。
        """
        m = str(mode or '').strip().upper()
        if m not in ('AUTO', 'MANUAL'):
            raise ValueError(f'auto_manual 必须是 AUTO/MANUAL，实际：{mode!r}')
        self._set_loop_interlock(loop_idx, 'auto_manual', m)

    def _set_loop_interlock(self, loop_idx: int, key: str, value):
        st = self._interlock_loops.setdefault(int(loop_idx), {
            'freeze': False, 'inhibit': False, 'auto_manual': 'AUTO'})
        st[key] = value
        # ★ 生效路径（两处，分工明确）：
        #   ① 写驱动：`_flush_interlocks()` 本拍/每拍写显式通道（边沿+周期重发）；
        #   ② 进 PID：`_drive_loops()` 每拍把状态单向同步给 LoopBank，
        #      `update_all` 与现场通道读值 OR 合并后传给 PID.update。
        #   setter 本身**不直接写总线**：所有总线写都收口在采样拍内
        #   （控制出口唯一，避免拍外并发写）。

    @synchronized
    def set_ui_screen(self, screen_no: int):
        """WP4：设置**UI 屏选择**全局状态量（对应 标准试验台 ATS_Screen_Selection_CMD）。

        `screen_no`: 非负整数（屏号）。按模拟量写出（AO，工程量 = 屏号）。
        ★ 框架暴露状态 + 写通道；切屏动作是前端职责（本层不碰 UI，R4）。
        """
        try:
            s = int(screen_no)
        except (TypeError, ValueError):
            raise ValueError(f'ui_screen 必须是非负整数，实际：{screen_no!r}')
        if s < 0:
            raise ValueError(f'ui_screen 必须是非负整数，实际：{screen_no!r}')
        self.ui_screen = s

    def interlock_status(self) -> dict:
        """互锁状态量当前快照（get_status / 报告用）。"""
        return {
            'ui_screen': self.ui_screen,
            'loops': {str(i): dict(st)
                      for i, st in sorted(self._interlock_loops.items())},
        }

    def _flush_interlocks(self):
        """WP4：把互锁状态量写到显式通道（**边沿触发 + 周期重发**）。

        ★ 调用点：`_write_commands()` 末尾（本拍控制出口，见那里的说明）。
        ★ 边沿触发：状态变化后**当拍**即写出（setter 在拍间只改状态；
          写出延迟 ≤ 1 个采样周期）。
        ★ 周期重发：之后**每一拍重发当前值**（周期 = sample_interval_s，
          即既有 poll 配置）—— 对端（PLC/HMI）丢一帧也不丢状态。
        ★ 护栏（fail-safe，R3）：
          ① 通道不在通道表（档案没声明该互锁通道）⇒ 不写
             （其他档案零回归：不声明就完全不存在这组行为）；
          ② 通道**无寻址信息**（寄存器/OPC 节点皆空）且驱动不是 Simulated
             ⇒ **不写**并留一条 info —— 无地址的通道在实机上写会落到
             寄存器 0（读侧 `_cfg_missing` 同归因逻辑：配置缺失 ≠ 通信故障）。
             Sim 模式无地址**照写**：Sim 的"写"= 记录值
             （`SimulatedDriver._values`），正是"Sim 记录写入值"的断言点。
        """
        if self._driver is None:
            return
        # ui_screen（全局状态量，按工位号命名）
        self._flush_interlock_channel(
            self.UI_SCREEN_CH.replace('{n}', str(self.config.channel_index)),
            float(self.ui_screen))
        # 每回路状态量（{n} = 回路号，与 loops.json 约定一致）：
        # 写的是**档案声明的每个回路**（未设置过状态的回路按默认值
        # freeze=0/inhibit=0/AM=AUTO 写出 —— 显式通道应始终反映当前状态）。
        if self._loops:
            _def = {'freeze': False, 'inhibit': False, 'auto_manual': 'AUTO'}
            for idx in sorted(self._loops.loops):
                st = self._interlock_loops.get(idx, _def)
                self._flush_interlock_channel(
                    self.INTERLOCK_FREEZE_CH.replace('{n}', str(idx)),
                    1.0 if st.get('freeze') else 0.0)
                self._flush_interlock_channel(
                    self.INTERLOCK_INHIBIT_CH.replace('{n}', str(idx)),
                    1.0 if st.get('inhibit') else 0.0)
                self._flush_interlock_channel(
                    self.INTERLOCK_AM_CH.replace('{n}', str(idx)),
                    1.0 if st.get('auto_manual') == 'MANUAL' else 0.0)

    def _flush_interlock_channel(self, name: str, value: float):
        ch = self._channels.get(name)
        if ch is None:
            return  # 本档案未声明该互锁通道 ⇒ 不写
        has_addr = bool((ch.register_hex or '').strip()
                        or (ch.opc_node or '').strip())
        if not has_addr and self.config.driver_type != 'simulated':
            if name not in self._interlock_unmapped_logged:
                self._interlock_unmapped_logged.add(name)
                import logging
                logging.getLogger(f'ats922.CH{self.config.channel_index}').info(
                    '互锁通道 %s 无寄存器/OPC 寻址（实机映射待现场），'
                    '框架仅保持状态、不做物理写入', name)
            return
        try:
            self._driver.write(ch, value)
            # 照命令写入口径：写出去的值即显示值（读数格可见互锁状态）
            self._last_values[name] = value
        except DriverError as e:
            # 照 Gemini 审查缺陷 2.3 口径：写失败必须报警，不能静默
            import logging
            logging.getLogger(f'ats922.CH{self.config.channel_index}').error(
                'INTERLOCK WRITE FAILED %s = %s: %s', name, value, e)
            self._last_values[name + '_WRITE_ERR'] = str(e)

    def _get_voltage(self) -> Optional[float]:
        """只取本通道的电压（照 Gemini 审查修复：加通道号过滤）"""
        return self._get_value('CELL_VOLT')

    def _get_temperature(self) -> Optional[float]:
        """取本通道的温度（安全检查用）"""
        return self._get_value('CELL_TEMP')

    def _get_value(self, suffix: str) -> Optional[float]:
        """按后缀取本通道的某个 AI 通道值。suffix 如 'CELL_VOLT'。

        ★★ 非有限值（NaN / ±Inf）必须当成**无读数**返回 None（真实缺陷，审查确认）：
          驱动把坏帧解析成 NaN 时，`float(v)` 会**成功**返回 NaN；而下游安全判断是
          `temp >= t_max` 这类比较，**NaN 与任何数比较都为 False** ⇒ 超温/超压**不会触发**，
          安全门形同虚设。判定侧同理：NaN 既不小于下限也不大于上限 ⇒ 会落到 PASS（误放行）。
          所以这里就把它掐掉：非有限 ⇒ None ⇒ 下游按"无读数"处理（UNKNOWN，不判 PASS）。
        """
        name = f'AI_CH{self.config.channel_index}_{suffix}'
        v = self._last_values.get(name)
        if isinstance(v, bool) or v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if math.isfinite(f) else None

    # ---------- ★ 计算层 ----------
    def _current_param_nominals(self) -> dict:
        """收集当前测试点参数的标称值映射（支持按别名/链接号/通道名查，供 ParamNominal 使用）。"""
        tp = self._engine.current_test_point if self._engine else None
        if not tp or not self._procedure:
            return {}
        out = {}
        links = self._procedure.parameter_links or {}
        idx_s = str(self.config.channel_index)
        for ps in (tp.params or []):
            if ps.nominal is None:
                continue
            lk = links.get(ps.param_link) or {}
            out[ps.param_link] = ps.nominal
            alias = lk.get('alias')
            if alias:
                out[alias] = ps.nominal
            tgt = (lk.get('ts_param') or '').replace('{n}', idx_s)
            if tgt:
                out[tgt] = ps.nominal
        return out

    def _check_terminate(self) -> bool:
        """检查 TERMINATE_OR_TIMEOUT 的终止条件（如负压降 -ΔU 或终止标志计算通道）。"""
        tp = self._engine.current_test_point if self._engine else None
        if not tp or getattr(tp, 'until', '') != 'TERMINATE_OR_TIMEOUT':
            return False
        cmm = getattr(self._thresholds, 'cmm', {}) or {}
        # ① 若档案声明了 delta_u_stop_mv / delta_u_stop_v 且 CE_CH{n}_DELTA_U 可用
        du_lim = cmm.get('delta_u_stop_v')
        if du_lim is None and cmm.get('delta_u_stop_mv') is not None:
            try:
                du_lim = float(cmm['delta_u_stop_mv']) / 1000.0
            except (TypeError, ValueError):
                du_lim = None
        if du_lim is not None:
            du = self._last_values.get(f'CE_CH{self.config.channel_index}_DELTA_U')
            if isinstance(du, (int, float)) and not isinstance(du, bool) and math.isfinite(du):
                # 负压降（-ΔV）：阈值写正数表示跌幅，写负数表示直接下限
                lim = -abs(float(du_lim)) if float(du_lim) > 0 else float(du_lim)
                if float(du) <= lim:
                    return True
        # ② 若存在显式终止标志通道 CE_CH{n}_TERMINATE（非零即触发）
        flag = self._last_values.get(f'CE_CH{self.config.channel_index}_TERMINATE')
        if isinstance(flag, bool):
            return flag
        if isinstance(flag, (int, float)) and math.isfinite(flag) and flag > 0:
            return True
        return False

    def _run_calc(self, now: float):
        """求值全部计算通道，结果并入 _last_values（照 标准试验台 的 CE_* 通道）。"""
        if not self._calc:
            return
        ctx = {
            'now': now,
            'duration': self._step_elapsed(now),
            'stability': self._stable_elapsed(now),
            'step_time': self._step_elapsed(now),
            'param_nominals': self._current_param_nominals(),
        }
        try:
            out = self._calc.evaluate(self._last_values, ctx)
            self._calc_values = out
        except Exception as e:
            self._calc_error = str(e)

    def _step_elapsed(self, now: float) -> float:
        if self._engine and self._engine.step_start_time is not None:
            return max(0.0, now - self._engine.step_start_time)
        return 0.0

    def _stable_elapsed(self, now: float) -> float:
        """本步"已稳定多久"（照 标准试验台 的 TestStabilityTime）。

        按两段式稳定判据：用各可测参数的工程容差（`_stability_tol`）而非秒数 `stability_s`
        检查窗口极差，返回本步所有要求稳定参数的最小已稳定秒数。
        """
        tp = self._engine.current_test_point if self._engine else None
        if not tp:
            return self._step_elapsed(now)
        need_any = bool(tp.stability_s) or any(getattr(ps, 'stability_s', 0) for ps in (tp.params or []))
        if not need_any:
            return self._step_elapsed(now)
        durs = []
        for ps in (tp.params or []):
            link = (self._procedure.parameter_links or {}).get(ps.param_link, {}) if self._procedure else {}
            tgt = (link.get('ts_param') or '').replace('{n}', str(self.config.channel_index))
            ch = self._channels.get(tgt)
            if not tgt or ch is None or getattr(ch, 'channel_type', '') not in ('AI', 'DI'):
                continue
            if self._need_stable_s(ps, tp) <= 0:
                continue
            tol = self._stability_tol(tgt, ps)
            if tol is None:
                return 0.0
            d = self._stability.update_stability(f'cap_{tgt}', tol, now)
            if d is None:
                return 0.0
            durs.append(d)
        if durs:
            return min(durs)
        # 无具体参数绑定时退回本步极差检查
        key = f'st_{tp.tp_id}'
        r = self._stability.range_of(key)
        if r is None:
            return 0.0
        tol_def = (getattr(self._thresholds, 'global_defaults', {}) or {}).get('stability_tol')
        fallback_tol = tol_def.get('_default') if isinstance(tol_def, dict) else None
        crit = float(fallback_tol) if fallback_tol is not None else float(tp.stability_s)
        return self._step_elapsed(now) if r <= crit else 0.0

    # ---------- ★ 判稳 ----------
    def _reset_capture_windows(self) -> int:
        """换测试点时清掉抓取、判稳与时间平均窗口，生产与仿真同口径。"""
        self._time_avg_buf.clear()
        cleared = self._stability.clear_prefix('cap_')
        cleared += self._stability.clear_prefix('ch')
        return cleared

    def _feed_stability(self, now: float):
        """把本工位全部可读量压入稳定性追踪器（照 标准试验台 的通道级 Time Avg 思路）。"""
        tp = self._engine.current_test_point if self._engine else None
        _tp_now = self._engine.step_key if self._engine else ''
        if _tp_now != self._cap_tp_id:
            self._reset_capture_windows()
            self._cap_tp_id = _tp_now
        for suffix in ('CELL_VOLT', 'CHARGE_CURR', 'DISCHARGE_CURR', 'CELL_TEMP'):
            v = self._get_value(suffix)
            if v is not None and tp:
                self._stability.push(f'st_{tp.tp_id}', v, now)
        # ★ 按通道名（cap_<name>）与短后缀（ch<suffix>）全量压入 —— 生产与仿真完全同口径，
        #   不再只为 通用台架 的 4 个固定后缀压入，确保 直流供电被测件/标准试验台 在真实生产模式下同样可判稳。
        for name, val in self._last_values.items():
            if val is None or isinstance(val, str):
                continue
            fval = (1.0 if val else 0.0) if isinstance(val, bool) else val
            if not isinstance(fval, (int, float)) or not math.isfinite(float(fval)):
                continue
            self._stability.push(f'cap_{name}', float(fval), now)
            short = name.split('_', 2)[-1] if name.count('_') >= 2 else name
            self._stability.push(f'ch{short}', float(fval), now)

    # ---------- ★★ 测试点「抓取值」（照 标准试验台 Loop-4） ----------
    #  ★★ 2026-10-08 新增（需求方口径）：
    #    「你测试步骤要求了 1 个目标值，在等待数据运行稳定以后我会抓取一个实际值，
    #      这个值可以手动或者自动抓取」
    #  ★ 依据【确认】源资料 `03-分层模型与层间闭环-设计解读.md` 的 **Loop-4**：
    #      「数据进入测试点 → [稳定性判据 Stability] 判定是否已稳定
    #        → **稳定后取平均/极值** → 与 TestParameter.LowLim/HighLim 比对
    #        → 记 PASS/FAIL → 落盘」
    #  ★ 本框架原先**没有"抓取"这个概念**（实测全工程搜 capture/抓取 零命中）：
    #    只有"实时值"（`_last_values`）。于是"这一步的实测值是多少"没有落点 ——
    #    现场只能在判定时刻看屏幕，**事后无法回答"当时读到多少"**。
    #  ★ 抓取口径（与参照一致）：
    #    **取稳定窗口内的平均值**（`StabilityTracker.mean_of`）——
    #    不是取最后一拍：最后一拍可能正好是个抖动尖峰，
    #    而"稳定后的平均"才是这个测试点真正想记录的那个值。
    #  ★ 两种触发（需求方裁定 A：两者都要）：
    #    ① **自动**：本步要求稳定性（`stability_s`）且**已稳定** ⇒ 自动抓一次；
    #       已经抓过的**不覆盖**（否则每拍都重抓，"定案值"会一直变）；
    #    ② **手动**：操作员点「抓取/重抓」⇒ **允许覆盖**（可以重拓）。
    #       手动抓取不要求"已稳定"——现场有时就是要记录当前值；
    #       但会把"是否稳定"一并记下来，避免事后误以为是稳定值。
    def _stability_tol(self, tgt: str, ps=None) -> Optional[float]:
        """本参数**稳定判据的容差**（照 标准试验台 `Stability Criteria`）。

        ★★ 2026-10-08（照 标准试验台 原始数据修正）——**这是本轮的核心语义修正**：
          标准试验台 的 `TestPoint.TestPointStab` 是**"要求已稳定多少秒"**（整数秒），
          **不是容差**；容差是另一套（`SystemConfig.ini [Cal]` 的
          `AIStabilityDef/TCStabilityDef/VIStabilityDef/CIStabilityDef`，都是小数）。
          原实现把 `stability_s`（秒）直接当容差用（`极差 > stability_s`）⇒
          对电压（极差 ~0.03 V）而言 `30` **恒成立** ⇒
          **"已稳定 30 秒"从来没生效过**，自动抓取在稳定判据刚成立时就立刻触发
          （live 实测：推进到 CHARGE 步后约 1 秒就抓了，而工序要求稳定 30 秒）。

        ★ 容差取值优先级（**不新造数字**，全部来自档案已有口径）：
          ① `ParamSpec.stability_tol` —— 参数级显式覆盖
             （对应 标准试验台 的 `TestParameter.Stability` 字段；实测该字段在
              13 个程序 76961 行里**只有 -1/空/0 三种值** ⇒ 现场基本不用，留口子即可）
          ② `global_defaults.stability_tol[单位]` —— 按物理量类型（标准试验台 的做法）
          ③ **本通道自己的容差**（`channels.csv` 的容差列）
          ④ `global_defaults.stability_tol._default`
        ★ 为什么不照抄 标准试验台 的 1 / 0.5 / 0.25 / 0.002：
          那是**它那台液压试验台**的量纲（压力上千 PSI、电流几十 A）。
          套到 通用台架（充电电流量程 0~0.52 A）上，`CIStabilityDef=0.5` 等于
          "整个量程都算稳定" —— 正是本项目反复强调的"把 A 机的数套到 B 机"。
          ⇒ 机制照抄（按物理量类型 + 5 秒极差窗口 + 稳定持续时长），
            **数值按本档案自己的口径**（②③ 都落在 profile 里）。
        """
        if ps is not None:
            v = getattr(ps, 'stability_tol', None)
            if v is not None:
                try:
                    f = float(v)
                    if f > 0:
                        return f
                except (TypeError, ValueError):
                    pass
        gd = getattr(self._thresholds, 'global_defaults', {}) or {}
        tol_map = gd.get('stability_tol') or {}
        ch = self._channels.get(tgt)
        if isinstance(tol_map, dict) and ch is not None:
            u = (getattr(ch, 'unit', '') or '').strip()
            for k in (u, u.upper(), u.lower()):
                if k and k in tol_map:
                    try:
                        f = float(tol_map[k])
                        if f > 0:
                            return f
                    except (TypeError, ValueError):
                        pass
            d = tol_map.get('_default')
            if d is not None:
                try:
                    f = float(d)
                    if f > 0:
                        return f
                except (TypeError, ValueError):
                    pass
        # ③ 退到"本通道自己的容差"（有据可依：能判定的最小分辨力）
        if ch is not None:
            try:
                tv = getattr(ch, 'tol_value', None)
                if tv is not None and float(tv) > 0:
                    return float(tv)
            except (TypeError, ValueError):
                pass
        return None

    @staticmethod
    def _need_stable_s(ps, tp) -> float:
        """本参数**要求已稳定多少秒**（照 标准试验台 `TestPointStab`）。

        优先级：参数级 `stability_s` > 测试点级 `stability_s`。
        ★ 两处都允许写：标准试验台 把它放在**测试点**上（`TestPointStab`），
          本框架历史上把值写在了**参数**上（`params[].stability_s`）——
          为兼容既有档案，两处都认，参数级更具体故优先。
        """
        for src in (ps, tp):
            if src is None:
                continue
            try:
                f = float(getattr(src, 'stability_s', 0) or 0)
            except (TypeError, ValueError):
                f = 0.0
            if f > 0:
                return f
        return 0.0

    def request_capture(self, reason: str = 'manual') -> bool:
        """请求**手动抓取**（UI 调用）。由采样线程下一拍消费，返回"是否已受理"。

        ★ 为什么不在 UI 线程里直接抓：抓取值来自 `_last_values` 与稳定窗口，
          而这两样都是**采样线程**在维护。跨线程直接读会在"采集中途"拿到半拍数据
          （部分参数是新的、部分是上一拍的）⇒ 记下来的值**不是一个时刻的**。
          交给采样线程处理，天然保证与其它状态同拍。
        ★ 为什么不在没人采样时假装成功：没开工/没载工序 ⇒ 抓不到东西，
          返回 False 让 UI 如实提示（不制造"抓了但空的"记录）。
        ★★ 2026-10-08 补（本轮自测抓到的真实缺陷）：**光判"有没有载工序"不够**。
           `load_procedure()` 之后、`start()` 之前，执行器是 IDLE 而引擎
           **已经有 current_test_point 了**（引擎一建好就指向第一步）⇒
           原判据会**受理**这次请求，API 返回 `ok:true`、界面提示"已抓取"，
           **而实际一个参数都没抓到**：
            · IDLE 下 `tick()` 第一步就 return，压根不消费 `_capture_request`；
            · `monitor_tick()` 只读不抓（它明确不产记录）；
            · 于是请求**一直挂在标志位上**，等真正开工后的第一拍才被消费 ——
              抓到的是"开工后第一拍"的值，而操作员以为抓的是"他点的那一刻"。
           ⇒ 这正是本项目最该消灭的形态：**点了、提示成功、其实没做、且不报错**。
           ⇒ 判据收紧为"**正在采样**"（RUNNING/PAUSED 才受理）。
             与 `ui_server` 的 409 文案（"未开工 / 未载工序 / 通道不存在"）
             本来就该一致 —— 之前是**文案承诺了、代码没做**。
        """
        tp = self._engine.current_test_point if self._engine else None
        if tp is None:
            return False
        if self.state not in (ExecState.RUNNING, ExecState.PAUSED):
            return False
        self._capture_request = reason or 'manual'
        return True

    def capture_now(self, reason: str = 'manual') -> dict:
        """抓取当前测试点各参数的实测值。返回 `{参数通道名: 抓取记录}`。"""
        # ★★ 自测踩到（真实缺陷，不是笔误）：我中途改注释时把这一行**删掉了**，
        #   于是 `capture_now` 里 `tp` 未定义 ⇒ `NameError`。
        #   ★ 为什么这条值得记一笔：`request_capture` 走的是**采样线程下一拍**，
        #     异常被 `tick()` 外层的宽 except 吞成"通道 ERROR"或静默，
        #     而 API 那边**已经返回了 `ok: True`**（"已受理"）——
        #     现场表现是"点了抓取、提示成功、但什么都没抓到"，**且不报错**。
        #     ⇒ 教训：凡"受理类"接口，必须有一条**端到端**用例真的验"抓到了东西"，
        #       只验"返回 ok"是不够的（那正是这次差点漏过去的形态）。
        tp = self._engine.current_test_point if self._engine else None
        if tp is None:
            return {}
        now = time.monotonic()
        out = {}
        for ps in (tp.params or []):
            link = (self._procedure.parameter_links or {}).get(ps.param_link, {})
            tgt = (link.get('ts_param') or '').replace('{n}', str(self.config.channel_index))
            if not tgt or tgt.startswith(('User', 'Special')):
                continue
            # ★ 优先取**稳定窗口平均**（参照口径）；拿不到窗口才退回瞬时值。
            #   `st_<tp_id>` 是 `_feed_stability` 压进去的：它把本步关注的
            #   若干量都压进同一个 key ⇒ 严格说这是"这些量的平均"，
            #   所以只在"本步正好盯这一个量"时才用它。
            #   ⇒ 更稳的做法：**按通道名**各自压一个 key（见 `_feed_stability` 的补齐）。
            mean = self._stability.mean_of(f'cap_{tgt}')
            val = mean if mean is not None else self._last_values.get(tgt)
            # ★★ 2026-10-08（照 标准试验台 修正）：`stable` 不再拿 `stability_s` 当容差，
            #   而是按 标准试验台 的两段式如实回答：
            #     ① 稳定判据 = 5 秒窗口极差 ≤ **容差**（`_stability_tol`）
            #     ② 要求     = 已连续稳定 ≥ `stability_s` **秒**（`_need_stable_s`）
            #   三态：`None` 未要求 / `True` 已达标 / `False` 未达标。
            _need = self._need_stable_s(ps, tp)
            _tol = self._stability_tol(tgt, ps)
            _dur = None
            stable = None
            if _need > 0:
                if _tol is None:
                    # 要求判稳却拿不到容差 ⇒ **不能假装稳了**（fail-closed）。
                    # ★ 拿不到容差还判"已稳定"，等于把"稳定 30 秒"变成一句空话。
                    stable = False
                else:
                    _dur = self._stability.update_stability(f'cap_{tgt}', _tol, now)
                    stable = (_dur is not None and _dur >= _need)
            out[tgt] = {
                'value': val,
                'mean': mean,
                'instant': self._last_values.get(tgt),
                'stable': stable,
                #: 要求已稳定多少秒（0 = 未要求）—— 照 标准试验台 `TestPointStab`
                'stability_s': _need or None,
                #: 稳定判据的容差（照 标准试验台 `Stability Criteria`）
                'stability_tol': _tol,
                #: **已连续稳定多少秒**（None = 当前不稳；保守下界，见 `update_stability`）
                'stable_for_s': (round(_dur, 3) if _dur is not None else None),
                'at': now,
                'reason': reason,
                'nominal': ps.nominal,
                'low': ps.low_lim,
                'high': ps.high_lim,
            }
        # ★ 落进本步的抓取记录（key = 测试点 id）⇒ 状态里能带出去、报告能用
        # ★★ 键用「执行序号:tp_id」—— 同名测试点不再撞键（见 `procedure.step_key`）
        self._captures[self._engine.step_key] = out
        return out

    def _auto_capture(self, now: float):
        """自动抓取：本步要求稳定性、且**已稳定**、且**还没抓过** ⇒ 抓一次。

        ★ 三个条件缺一不可：
          · 要求稳定性（`stability_s` 有值）—— 没要求就不该替他决定"什么时候算数"；
          · **已稳定** —— 否则抓下来的是抖动中的值，等于把噪声当结论；
          · **还没抓过** —— 否则每拍重抓，"定案值"永远在变，报告不可复现。
        ★ 手动抓取**不受这三条限制**（见 `capture_now`）—— 那是操作员显式动作。
        """
        tp = self._engine.current_test_point if self._engine else None
        if tp is None:
            return
        # ★★ 2026-10-08（照 标准试验台 修正）：判稳**只针对可测通道**。
        #   ★ 为什么必须排除命令通道：标准试验台 的 `TestPointStab` 是**测试点级**的
        #     （一个值管整步），若把它套到本步声明的**命令**参数上（如 `PL010`
        #     → `DO_CH0_CHARGE_CMD`），就会去问"继电器的极差稳不稳" ——
        #     而命令通道没有工程容差 ⇒ 容差解析为 None ⇒ **整步永远不自动抓取**。
        #     实测：工序 2 的 CHARGE 步同时声明了 PL001/PL002/PL004（AI）与 PL010（DO）
        #     ⇒ 不排除的话该步的自动抓取会永久失效（且不报错）。
        #   ★ 标准试验台 的稳定判据本身就是**按模拟量类型**给的
        #     （`AIStabilityDef`/`TCStabilityDef`/`VIStabilityDef`/`CIStabilityDef`），
        #     即"判稳是 AI 的事" —— 这里与它一致。
        _req = []
        for ps in (tp.params or []):
            link = (self._procedure.parameter_links or {}).get(ps.param_link, {})
            tgt = (link.get('ts_param') or '').replace('{n}', str(self.config.channel_index))
            if not tgt or tgt.startswith(('User', 'Special')):
                continue
            _ch = self._channels.get(tgt)
            if _ch is None or getattr(_ch, 'channel_type', '') not in ('AI', 'DI'):
                continue                      # 命令通道（AO/DO）不参与判稳
            if self._need_stable_s(ps, tp) <= 0:
                continue                      # 本步对"可测量"没有稳定性要求
            _req.append(ps)
        if not _req:
            return
        existing = self._captures.get(self._engine.step_key) or {}
        # ★★ 2026-10-08 修（Gemini 扫描 + 验真）：**有任何抓取记录就不再自动抓**。
        #   ★ 原写法 `if existing and all(reason != 'manual' for ...)` 只在"全是自动记录"时
        #     才提前返回。若操作员**先手动抓过**（全是 manual）⇒ `all(...)` 为假 ⇒ 不返回；
        #     而下面 `for ps in _req: if tgt in existing: continue` 会把所有参数都跳过 ⇒
        #     `_all_ok` 保持真 ⇒ 走到 `capture_now(reason='auto')` ⇒
        #     **把操作员手动抓的值整体覆盖掉**。
        #   ★ 为什么这是缺陷（而不是"自动更准就该覆盖"）：
        #     口径是"**手动可重拓、自动抓一次不覆盖**" —— 手动是操作员显式动作
        #     （有时就是要记"当时没稳的值"），自动却把它冲掉 ⇒ 手动抓取**白做**，
        #     且**没有任何提示**（现场会以为抓到的是自己那次的值）。
        #   ★ 改成"有任何记录即返回"：语义更简单可预测 —— 一个测试点只抓一次，
        #     要改就由操作员手动重抓（这也正是"手动可重拓"的用途）。
        if existing:
            return
        # 每个参数各自判稳（不同物理量的稳定时间与容差都不同）
        # ★★ 2026-10-08 修（**本轮自测抓到的真实缺陷，我的实现错**）：
        #   原先在循环里"一遇到没稳定够的参数就 `return`" ⇒
        #   **后面的参数这一拍根本没被观察** ⇒ 它们的"连续稳定起点"永远建立不起来
        #   （`update_stability` 必须先被调用才能记起点）。
        #   ★ 后果：等待时长被拉长成"**前一个参数达标之后，后一个才开始计时**" ——
        #     实测（TP 级 30 秒 + 3 个 AI 参数）：CELL_VOLT 在第 31 拍达标，
        #     而 CHARGE_CURR / CELL_TEMP 到第 31 拍才刚开始计时（dur=1）⇒
        #     实际要等到约 **第 61 拍**才抓得到，**是要求值的两倍**。
        #   ★ 更糟的是它**取决于参数顺序**：把最慢的量排后面就等更久。
        #   ⇒ 正确做法：**先把所有参数都观察一遍**（都调一次 `update_stability`），
        #     再统一决定抓不抓。观察与决策必须分开。
        _all_ok = True
        for ps in _req:
            link = (self._procedure.parameter_links or {}).get(ps.param_link, {})
            tgt = (link.get('ts_param') or '').replace('{n}', str(self.config.channel_index))
            if tgt in existing:
                continue
            # ★★ 两段式判稳（照 标准试验台）：
            #   ① 稳定判据：5 秒窗口极差 ≤ **容差**（不是秒数！）
            #   ② 要求    ：**已连续稳定 ≥ `stability_s` 秒**
            #   ★ 原实现把 ② 的秒数当 ① 的容差用（`极差 > stability_s`）⇒
            #     `stability_s=30` 对极差 0.03 V 的电压**恒成立** ⇒
            #     "已稳定 30 秒"这条要求**从来没生效过**，本步一稳定就立刻抓。
            _need = self._need_stable_s(ps, tp)
            _tol = self._stability_tol(tgt, ps)
            if _tol is None:
                _all_ok = False           # 拿不到容差 ⇒ 不算达标（fail-closed，不假装稳了）
                continue
            _dur = self._stability.update_stability(f'cap_{tgt}', _tol, now)
            if _dur is None or _dur < _need:
                _all_ok = False
        if not _all_ok:
            return                            # 还有参数没稳定够 ⇒ 本拍不抓
        self.capture_now(reason='auto')

    def capture_report_rows(self) -> list:
        """把**抓取值**整理成报告要的"测试点实测值"表（照 标准试验台 §3.4）。

        ★★ 2026-10-08 新增（需求方口径："用于测试时候保存测试数据"）：
          原先抓取值只进了屏幕（P13），**报告与 CSV 里仍然只有逐拍记录** ⇒
          关掉页面之后"这一步当时抓到多少"在落盘产物里**查不到**。
          本方法补上落盘那一半。

        ★ 结构完全照 标准试验台 `16-测试程序编写与报告生成.md` §3.4 的生成流程：
            按 Paragraph 分组 → 按 TestPoint 排序 →
            对每个 TestPoint：从 TestParameter 读 Nominal/LowLim/HighLim，
            取实测值（**该测试点时间范围内的平均**）→ 算 Deviation = 实测 − Nominal
            → 判定 = 实测值是否落在 [LowLim, HighLim] 内。
        ★ 两处刻意的取舍：
          ① **只列 `report=True` 的参数** —— 对应 标准试验台 的 `TestParameter.Report`
             字段（实测 76961 行里 0/1/2 三态，非 0 才进报告）。本框架
             `ParamSpec.report` 就是这个开关，原先**声明了没人读**，这里接上。
          ② **没抓到的测试点也要列出来**（`rows` 里 `measured=None`）——
             标准试验台 的报告是"把测试程序里声明的都列一遍"，
             而"哪一步没抓到值"本身就是要看的信息（缺值比没有更该被发现）。
        ★ 返回的是**纯数据**（不碰模板），模板层只管排版。
        """
        out = []
        proc = self._procedure
        if proc is None:
            return out
        # ★★ 2026-10-08：抓取值的键是「**执行序号**:tp_id」（见 `procedure.step_key`）——
        #   因为 `TestPointID` **不唯一**（标准试验台 的 PROC-001：340 个测试点只有 246 个唯一 ID）。
        #   本函数按段落/测试点嵌套遍历，**顺序与 `Procedure.all_test_points` 完全一致**
        #   （引擎的 `steps` 就是它）⇒ 用同一个计数器即可算出同一个键。
        _idx = -1
        for para in (proc.paragraphs or []):
            p_rows = []
            for tp in (para.test_points or []):
                _idx += 1
                cap = self._captures.get(f'{_idx}:{tp.tp_id}') or {}
                rows = []
                for ps in (tp.params or []):
                    if not getattr(ps, 'report', True):
                        continue          # 照 标准试验台 `TestParameter.Report` 门控
                    link = (proc.parameter_links or {}).get(ps.param_link, {})
                    tgt = (link.get('ts_param') or '').replace(
                        '{n}', str(self.config.channel_index))
                    if not tgt or tgt.startswith(('User', 'Special')):
                        continue
                    c = cap.get(tgt) or {}
                    val = c.get('value')
                    dev = None
                    if val is not None and ps.nominal is not None:
                        try:
                            dev = float(val) - float(ps.nominal)
                        except (TypeError, ValueError):
                            dev = None
                    # 照 标准试验台：实测值是否落在 [LowLim, HighLim] 内
                    verdict = VERDICT_UNKNOWN
                    if val is not None:
                        try:
                            v = float(val)
                            lo = None if ps.low_lim is None else float(ps.low_lim)
                            hi = None if ps.high_lim is None else float(ps.high_lim)
                            if lo is None and hi is None:
                                verdict = ''      # 没写限值 ⇒ 只记录、不判定（标准试验台 也如此）
                            elif (lo is not None and v < lo) or \
                                 (hi is not None and v > hi):
                                verdict = VERDICT_FAIL
                            else:
                                verdict = VERDICT_PASS
                        except (TypeError, ValueError):
                            verdict = VERDICT_UNKNOWN
                    _ch_r = self._channels.get(tgt)
                    rows.append({
                        'alias': link.get('alias', ps.param_link),
                        # ★ 显示用短名（照参照端"只剥后缀、不改词"的口径）；
                        #   报告里作为**主标识**，契约通道名作副标识（可追溯）。
                        'label': (_ch_r.short_label if _ch_r is not None else tgt),
                        'desc': (_ch_r.description if _ch_r is not None else ''),
                        'link': ps.param_link,
                        'channel': tgt,
                        'nominal': ps.nominal,
                        'low': ps.low_lim,
                        'high': ps.high_lim,
                        'measured': val,
                        'deviation': dev,
                        'verdict': verdict,
                        'reason': c.get('reason', ''),
                        'stable': c.get('stable'),
                        'stable_for_s': c.get('stable_for_s'),
                        'stable_required_s': self._need_stable_s(ps, tp) or None,
                        'at': c.get('at'),
                    })
                if rows:
                    p_rows.append({
                        'tp_id': tp.tp_id,
                        'msg': tp.msg or '',
                        'duration_s': tp.duration_s,
                        'pause': tp.pause,
                        'captured': bool(cap),
                        'rows': rows,
                    })
            if p_rows:
                out.append({'para_num': para.para_num,
                            'para_name': para.para_name,
                            'test_points': p_rows})
        return out

    # ---------- ★ 判定（三级阈值） ----------
    def _judge_current_step(self, para_num: str, tp_id: str, tp) -> str:
        """对本步每个参数做判定，返回整体结论（PASS/FAIL/UNKNOWN/空）。

        ★★ 2026-10-08 修（Gemini 扫描 + 验真）：新增 `tp` 形参。
          调用方**必须**把"本拍读数所属的那个测试点"传进来 ——
          因为 `engine.tick()` 会在同一拍内推进到下一步，函数内部再读
          `current_test_point` 就会拿到**新步**（见 `tick()` 第 7 步的说明）。
        ★★ 2026-10-11（第 29 轮）**把它改成必填**（原来是 `tp=None` 可省）：
          ★ 理由：`tp` 可选 = 保留了"内部去读当前步"的旧路径 ⇒
            **将来新写的调用点只要忘了传，就会静默退回"用错步参数"的旧行为**
            （那正是这条修复要消灭的缺陷）。可选形参把"已修好的约束"变成了
            "看调用者自觉"。
          ★ 现在少传一个参数会**当场 TypeError**（写代码时就发现），而不是
            在一次真实试验里产生一条张冠李戴的判定。
        """
        #  ★ 不再有"tp 为空就退回读当前步"的分支 —— 那正是要消灭的静默回退。
        if not tp or not (tp.params or []):
            return ''
        # ★ C5-B（生产与仿真统一口径）：
        #   tick 顺序 = 采样→判定(第7步)→写命令(第8步) ⇒ 本步**首次被判的那一 tick**
        #   采的是**命令下发前**的状态。若本步声明了可写命令通道（DO/AO/VAO），
        #   该 tick 不判（留 SKIP 审计行），避免命令未生效产生首拍假 FAIL；
        #   无命令声明的步首 tick 照常判。
        def _is_cmd_param(ps_obj):
            if ps_obj.nominal is None:
                return False
            lk = (self._procedure.parameter_links or {}).get(ps_obj.param_link, {})
            tn = (lk.get('ts_param') or '').replace('{n}', str(self.config.channel_index))
            c = self._channels.get(tn)
            return c is not None and c.channel_type in ('DO', 'AO', 'VAO')

        _has_cmd = any(_is_cmd_param(ps) for ps in tp.params)
        _skip_first = (_has_cmd
                       and self._engine is not None
                       and self._engine.current_test_point is tp
                       and self._cmds_written_tp is not tp)
        verdicts = []
        for ps in tp.params:
            link = (self._procedure.parameter_links or {}).get(ps.param_link, {})
            tgt = (link.get('ts_param') or '').replace('{n}', str(self.config.channel_index))
            if not tgt or tgt.startswith(('User', 'Special')):
                continue
            ch = self._channels.get(tgt)
            measured = self._last_values.get(tgt)
            if isinstance(measured, bool):
                measured = 1.0 if measured else 0.0
            if _skip_first:
                # ★ C5-B：留一行台账（采样值如实带出 = 证据链完整），不产生
                #   PASS/FAIL/UNKNOWN 结论（不进 `verdicts`，不影响 overall）。
                self._first_tick_skips.append((para_num, tp_id, tgt))
                self._judge_report.add(para_num, tp_id, tgt, measured, ps.nominal,
                                       'SKIP', None,
                                       '首tick瞬态·未判（本步命令尚未下发）')
                continue
            limits = self._thresholds.resolve_limits(tgt, {
                'low_lim': ps.low_lim, 'high_lim': ps.high_lim}, ch)
            # 判稳前置：使用工程容差 `_stability_tol`（DI 用 0.0 要求电平恒定），
            # 换步后有效采样不足 2 拍（range is None）时记 SKIP 审计行，避免首拍冷启动把全 PASS 报告判成 UNKNOWN
            stability = None
            if ps.stability_s and ch is not None and ch.channel_type in ('AI', 'DI'):
                _valid_num = (isinstance(measured, (int, float))
                              and not isinstance(measured, bool)
                              and math.isfinite(float(measured)))
                _rng = self._stability.range_of(f'cap_{tgt}')
                if _valid_num and _rng is None:
                    self._judge_report.add(para_num, tp_id, tgt, measured, ps.nominal,
                                           'SKIP', None,
                                           '判稳窗口积累中·未判（需至少 2 拍采样）')
                    continue
                _tol = 0.0 if ch.channel_type == 'DI' else self._stability_tol(tgt, ps)
                if _tol is not None:
                    stability = {'range': _rng, 'criteria': _tol}
                else:
                    stability = {'range': _rng, 'criteria': ps.stability_s}
            v, dev, reason = self._thresholds.judge(
                measured, nominal=ps.nominal, limits=limits,
                stability=stability, channel=ch)
            verdicts.append(v)
            self._judge_report.add(para_num, tp_id, tgt, measured, ps.nominal,
                                   v, dev, reason)
        if not verdicts:
            return ''
        if VERDICT_FAIL in verdicts:
            return VERDICT_FAIL
        if all(v == VERDICT_PASS for v in verdicts):
            return VERDICT_PASS
        return VERDICT_UNKNOWN

    def _safety_check(self):
        """兼容入口：委托统一 SafetyManager（无硬编码兜底限值）。"""
        ev = self._safety.check_all(
            self._last_values,
            temp=self._get_temperature(),
            voltage=self._get_voltage(),
            charge_current=self._get_value('CHARGE_CURR'),
            discharge_current=self._get_value('DISCHARGE_CURR'))
        if ev:
            self._safety_events.extend([e.to_dict() for e in ev])
            lv = max((e.level for e in ev), key=lambda level: {
                'OK': 0, 'WARN': 1, 'PAUSE': 2, 'ABORT': 3, 'STOP_ALL': 4
            }.get(level, 0))
            if lv in ('ABORT', 'STOP_ALL'):
                self.abort('SAFETY: ' + '; '.join(e.message for e in ev))
            elif lv == 'PAUSE' and self.state == ExecState.RUNNING:
                self.state = ExecState.PAUSED

    def _load_thresholds(self) -> dict:
        p = os.path.join(self.config.profile_dir, 'thresholds.json')
        if os.path.isfile(p):
            import json
            with open(p, encoding='utf-8') as f:
                return json.load(f)
        return {}

    def _safe_shutdown_relays(self):
        """安全断电：委托统一 `safe_shutdown(self)` 关断本工位全部 DO 并将 AO/VAO 置安全态。"""
        safe_shutdown(self)

    def _cleanup(self):
        # Attempt every shutdown step even if a relay, recorder, or driver raises.
        failures = []
        try:
            self._safe_shutdown_relays()
        except Exception as e:
            failures.append(f'relays: {e}')
        try:
            if self._recorder:
                self._recorder.stop_session()
        except Exception as e:
            failures.append(f'recorder: {e}')
        finally:
            try:
                if self._driver:
                    self._driver.close()
            except Exception as e:
                failures.append(f'driver: {e}')
            finally:
                self._driver = None
        if failures:
            self._error = '; '.join(failures)
            self.state = ExecState.ERROR
