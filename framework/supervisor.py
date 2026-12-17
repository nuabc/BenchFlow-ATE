# -*- coding: utf-8 -*-
"""Channel supervisor: one isolated executor loop per configured channel."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional

from framework.executor import ExecConfig, ExecState, Executor
from framework import retention


class ChannelSupervisor:
    def __init__(self, profile_dir: str, machine_id: str = 'M4',
                 output_dir: str = 'logs', driver_type: str = 'simulated',
                 sample_interval_s: float = 1.0, sim_auto_ack: bool = False):
        self.profile_dir = profile_dir
        self.machine_id = machine_id
        self.output_dir = output_dir
        self.driver_type = driver_type
        self.sample_interval_s = sample_interval_s
        #: --sim-auto-ack（headless E2E）：透传给执行器（ExecConfig.sim_auto_ack）。
        #: 无开关 ⇒ 执行器行为与既有完全一致。
        self.sim_auto_ack = sim_auto_ack
        self.num_channels = 4
        self.hardware = {}
        self.machine_resolved = True
        self.unresolved_fields = []
        profile = os.path.join(profile_dir, 'profile.json')
        if os.path.isfile(profile):
            with open(profile, encoding='utf-8') as f:
                pf = json.load(f)
            machines = pf.get('machines', {}) or {}
            prof = (machines.get(machine_id) or machines.get(machine_id.lower())
                    or machines.get(machine_id.upper()) or {})
            if prof:
                self.num_channels = int(prof.get('channels', 4) or 4)
                # ★★ 2026-10-08 修（**导入 标准试验台 真实程序时实测抓到的严重缺陷**）：
                #   **"执行器个数"必须能与"通道数"分开声明。**
                #   ★ 缺陷形态：`machines.标准试验台.channels = 349`（那是**通道数**），
                #     而 标准试验台 是 **1 个设备 = 1 个工位**（`stations` 只有 1 条）
                #     ⇒ 监督器按 349 造了 **349 个执行器**，而 `monitor_watch_all` 一开，
                #     每个执行器**又各自装载整台架的通道** ⇒ 349×349 重复：
                #       · `/api/status` 每次轮询返回 349 份工位状态 ⇒ **实测每秒涨 1.28 MB**
                #         （381 KB → 425 → 718 → 981 → … → 3.0 MB）；
                #       · 浏览器每秒轮询 ⇒ 服务端内存被吃光 ⇒
                #         **`/api/channels` 抛 `MemoryError`，整个界面打不开**。
                #   ★ 为什么用**显式字段 `station_count`** 而不是"`len(stations)`"：
                #     `stations` **不按机型分**（`demo-dc-bench/profile.json` 里
                #     `stations` 是 M4 的 4 条，却同时声明了 `machines.M8.channels=8`）
                #     ⇒ 拿 `len(stations)` 当工位数，会让"同一档案换机型"直接算错
                #     （实测：M8 被算成 4 —— 这正是第一版改法踩到的坑）。
                #     "工位数"是**与机型相关**的事实，就该**与机型一起显式声明**。
                #   ★ 零回归：三个档案都没写 `station_count` 时行为与原来**完全一致**；
                #     `demo-dc-bench`/`demo-multi-ch` 的 `channels` 本来就等于工位数 ⇒ 不动。
                if prof.get('station_count') is not None:
                    self.num_channels = int(prof.get('station_count') or 1)
                self.hardware = dict(pf.get('hardware', {}) or {})
                self.hardware['ports'] = dict(prof.get('ports', {}) or {})
                # ★★ 2026-10-08 修（建 标准试验台 档案时暴露的通用性缺口）：
                #   `polls`（从站轮询表）与 `ports`（串口）是 **Modbus 专有概念**。
                #   原实现**无条件**检查它们 ⇒ 任何非 Modbus 的设备都会被判"档案未闭环"，
                #   界面挂琥珀告警、开工置灰。
                #   实测：标准试验台 走 **OPC UA**（没有"从站轮询"也没有"串口"），
                #   却被报 `polls 为空 / ports 未声明` 两项未闭环 —— **假警报**。
                #   ★ 假警报的危害不比漏报小：它会让"档案未闭环"这个信号贬值，
                #     真正缺失时现场就不当回事了（与"工位位置随开工跑掉"同一类：
                #     让界面说一件不成立的事）。
                #   ⇒ 只在**该驱动真的需要**这些字段时才检查。
                #     判据从驱动类型来（而不是硬编码"必须有 polls"）。
                _drv = str(self.driver_type or '').lower()
                _need_polls = _drv in ('modbus_rtu', 'modbus')
                if _need_polls and not prof.get('polls'):
                    self.unresolved_fields.append(
                        f'machines.{machine_id}.polls（从站轮询表为空）')
                if _need_polls and not prof.get('ports'):
                    self.unresolved_fields.append(
                        f'machines.{machine_id}.ports（串口未声明）')
                # OPC UA 需要的是**端点**（在 profile.opcua 段）——缺了才是未闭环
                if _drv == 'opcua':
                    _ep = ((pf.get('opcua') or {}).get('endpoint') or '').strip()
                    if not _ep:
                        self.unresolved_fields.append(
                            'profile.opcua.endpoint（OPC UA 端点未声明）')
            else:
                self.unresolved_fields.append(
                    f'machines.{machine_id}（档案里可选的机型：{sorted(machines)}）')
            self.machine_resolved = bool(prof) and not self.unresolved_fields

        # ── 未开工只读轮询：先立默认值，**再**读档案覆盖 ──
        #   ★ 顺序是硬要求（自测踩到）：原先把这段读档案的代码放在
        #     `self.monitor_watch_all = False` **之前** ⇒ 读到的 True 立刻被
        #     后面的默认值盖掉，表现为"档案写了 watch_all，读数照样全空"，
        #     而且**不报任何错**（最坏的一类失败）。
        #: 监视轮询的间隔（比作业采样慢一档：屏幕上"有个数"够用）。
        self.monitor_interval_s: float = max(1.0, float(sample_interval_s))
        #: 监视轮询要不要**主动建执行器**。
        #  ★ 默认 False：建执行器要加载阈值/计算/安全配置，对 349 通道的试验台
        #    一上来就全建，是"开工"才该付的代价，不该在服务启动时偷偷付掉。
        #  ★ 置 True 的场景：**试验台形态**（标准试验台 那种"仪器台"）——
        #    它的用法就是"开机即看数"，没有"先给每一路开个工序"这个动作。
        #    由档案声明（`monitor.watch_all: true`），框架不替设备做判断。
        self.monitor_watch_all: bool = False
        # ★ 形态由档案声明：`monitor.watch_all` / `monitor.interval_s`。
        #   ★ 读的是**顶层** `pf`，不是机型子段 `prof` —— 自测踩到：
        #     读到 `prof` 里 ⇒ 键永远取不到 ⇒ 静默退回默认值。
        if os.path.isfile(profile):
            _mon = (pf.get('monitor') or {})
            self.monitor_watch_all = bool(_mon.get('watch_all', False))
            _iv = _mon.get('interval_s')
            if isinstance(_iv, (int, float)) and _iv > 0:
                self.monitor_interval_s = max(0.5, float(_iv))

        self._executors: dict[int, Executor] = {}
        self._threads: dict[int, threading.Thread] = {}
        self._stop_flags: dict[int, threading.Event] = {}
        # 2026-11-10（J：选定工步启动）：ch → (full_path, index) 最后载入的工序，
        # 供「终态 + 带步号启动」时自动重载同一工序。
        self._loaded: dict[int, tuple] = {}
        self._lock = threading.RLock()
        #: 可选：终止电压来源（ch → 秒/None）。由调用方注入，通常读"受试件登记"。
        #  ★ 框架不持有登记数据本身：登记怎么存、存哪里是上层的事；
        #    这里只要一个"给我这个工位的终止电压"的函数，换设备/换存储都不动框架。
        self.stop_voltage_provider = None
        #: 日志留存配额（profile.json 的 `retention` 段；缺段 ⇒ 用框架默认值）。
        self._retention_cfg = {}
        #: 最近一次轮转结果，供 UI 显示"这次开工前归档了多少"。
        self.last_retention = None
        #: 未开工时的只读轮询线程（见 `_monitor_loop`）。
        self._monitor_thread: Optional[threading.Thread] = None
        self._monitor_stop: Optional[threading.Event] = None
        #: 监视轮询建过驱动的通道（避免每拍重建驱动）。
        self._monitor_channels: set = set()

    def _active_record_paths(self) -> set:
        """当前**正在写**的记录文件 —— 轮转必须绕开它们。

        ★ 为什么不能用 mtime 判断"是不是正在写"：采样周期是秒级，
          一个正常写入中的文件 mtime 也是"几秒前"，和"刚创建就停了"分不开。
        ★ 为什么绕开很重要：轮转 = 压缩 + 删原件。把一个正在被逐行 flush 的
          文件搬走，写入会继续落到**已被删除的 inode** 上 —— 进程不报错，
          但日志目录里再也没有这个文件（数据静默丢失）。
          ⇒ 用执行器的**权威句柄**判断，不猜。
        """
        out = set()
        for ex in self._executors.values():
            rec = getattr(ex, 'recorder', None)
            fp = getattr(rec, 'filepath', '') if rec is not None else ''
            if fp:
                out.add(os.path.abspath(fp))
        return out

    def _prepare_logs(self):
        """开工前检查日志配额并轮转。

        ★ 为什么放在"开工前"而不是"记录中"：见 retention 模块头注释。
        ★ 为什么失败**不阻断开工**：轮转失败最多是"盘继续变满"，
          而阻断开工是"这台设备不能测了" —— 后者是更大的损失，
          且会让操作员在赶工时去关掉整个检查。所以这里**只记不拦**，
          把失败通过 `last_retention` 暴露给 UI，由人决定。
        ★ 但"配额已经超了且轮转也失败"**必须喊出来**：那是真会写满盘的情形。
        """
        if not self._retention_cfg:
            profile = os.path.join(self.profile_dir, 'profile.json')
            if os.path.isfile(profile):
                try:
                    with open(profile, encoding='utf-8') as f:
                        self._retention_cfg = retention.load_config(json.load(f))
                except (OSError, ValueError):
                    self._retention_cfg = {}
        try:
            res = retention.rotate(self.output_dir,
                                   active_paths=self._active_record_paths(),
                                   config=self._retention_cfg)
        except Exception as exc:                              # noqa: BLE001
            self.last_retention = {'error': str(exc), 'actions': []}
            return
        self.last_retention = {
            'reason': res['scanned'].get('reason', ''),
            'freed_bytes': res['freed_bytes'],
            'count': len([a for a in res['actions'] if a.get('removed')]),
            'errors': [a for a in res['actions'] if a.get('error')],
            'total_bytes': res['scanned'].get('total_bytes', 0),
            'over_limit': bool(res['scanned'].get('need')),
        }
        # ★ 归档出错必须留痕：轮转失败不阻断开工（见上），但不留痕就等于
        #   悄悄放弃检查 —— 那种"看起来一切正常"的盘满是最难查的故障。
        if self.last_retention['errors']:
            import logging
            logging.getLogger('ats922.retention').warning(
                '日志归档有 %d 项失败：%s', len(self.last_retention['errors']),
                [e.get('error') for e in self.last_retention['errors']][:3])

    @property
    def all_finished(self) -> bool:
        with self._lock:
            return not self._executors or all(
                ex.lifecycle_snapshot()['state'] in
                (ExecState.FINISHED, ExecState.ABORTED, ExecState.ERROR, ExecState.IDLE)
                for ex in self._executors.values())

    def load_procedure_for_all(self, json_path: str, index: int = 0):
        full_path = json_path if os.path.isabs(json_path) else os.path.join(self.profile_dir, json_path)
        with self._lock:
            for ch in range(self.num_channels):
                self.load_procedure_for_channel(full_path, index, ch)

    def load_procedure_for_channel(self, json_path: str, index: int, ch: int):
        with self._lock:
            self._validate_channel(ch)
            full_path = json_path if os.path.isabs(json_path) else os.path.join(self.profile_dir, json_path)
            thread = self._threads.get(ch)
            ex = self._executors.get(ch)
            if ex:
                snapshot = ex.lifecycle_snapshot()
                if snapshot['state'] in (ExecState.RUNNING, ExecState.PAUSED):
                    raise RuntimeError(f'CH{ch} 正在执行，拒绝重载工序')
            if thread and thread.is_alive():
                flag = self._stop_flags.get(ch)
                if flag:
                    flag.set()
                thread.join(timeout=max(2.0, self.sample_interval_s + 1.0))
                if thread.is_alive():
                    raise RuntimeError(f'CH{ch} 采样线程未能停止，拒绝重载工序')
            ex = ex or self._get_or_create_executor(ch)
            ex.load_procedure(full_path, index)
            # ★ 2026-11-10（J：选定工步启动）：记住本工位最后载入的工序文件与下标，
            #   供「终态 + 带步号启动」时自动重载同一工序（免得现场多点一次载入）。
            self._loaded[ch] = (full_path, index)
            # ★ 载入后再套用本工位受试件的终止电压：登记可能早于载工序
            #   （那时执行器还不存在），所以不能只在登记时套用一次。
            if self.stop_voltage_provider is not None:
                ex.set_battery_stop_voltage(self.stop_voltage_provider(ch))

    def start_all(self):
        with self._lock:
            # ★ 开工前先过日志配额（真实缺陷：交付机上 logs 实测 1867.6 MB/1148 文件，
            #   单文件 220.9 MB，且全工程无任何轮转逻辑）。记录与安装同盘 ⇒ 写满即
            #   联锁与证据同时失效。此处只归档不删除，且绝不进入 record() 热路径。
            self._prepare_logs()
            channels = sorted(self._executors)
            if not channels:
                raise RuntimeError('没有已加载工序的通道')
            for ch in channels:
                ex = self._executors[ch]
                thread = self._threads.get(ch)
                snapshot = ex.lifecycle_snapshot()
                if thread and thread.is_alive():
                    raise RuntimeError(f'CH{ch} 采样线程仍在运行，拒绝整机重复启动')
                if snapshot['state'] in (ExecState.FINISHED, ExecState.ABORTED, ExecState.ERROR):
                    raise RuntimeError(f'CH{ch} 处于 {snapshot["state"].value} 终态，需重新加载工序后再启动')
                if not snapshot['has_procedure']:
                    raise RuntimeError(f'CH{ch} 尚未加载工序')
            started = []
            try:
                for ch in channels:
                    # ★ _prepare=False：本次开工已在上面统一过了一遍配额。
                    #   逐通道再过一遍会去动**别人刚打开**的记录文件（见 start_channel 注释）。
                    self.start_channel(ch, _prepare=False)
                    started.append(ch)
            except Exception:
                for ch in started:
                    flag = self._stop_flags.get(ch)
                    if flag:
                        flag.set()
                for ch in started:
                    thread = self._threads.get(ch)
                    if thread and thread is not threading.current_thread():
                        thread.join(timeout=max(2.0, self.sample_interval_s + 1.0))
                    ex = self._executors.get(ch)
                    if ex:
                        ex.stop()
                raise

    def start_channel(self, ch: int, _prepare=True, from_index: Optional[int] = None):
        with self._lock:
            self._validate_channel(ch)
            # ★ 只在**独立开工**（用户单独点某个工位）时过配额。
            #   为什么要有 `_prepare` 开关（这是自测暴露出来的真实缺陷）：
            #   `start_all()` 已经统一过了一遍配额，然后循环调 `start_channel()`。
            #   而 `ex.start()` 在这一行**下面**才打开记录文件 —— 于是第二个通道
            #   调 `_prepare_logs()` 时，CH0 刚打开的记录文件已经在盘上了，
            #   却被 `_active_record_paths()` 视为"未知文件"而当成可归档对象：
            #   Windows 上 ⇒ 归档必然失败（文件被占用），轮转形同失效；
            #   Unix 上 ⇒ 更糟，文件被搬走而写入继续落到无路径的 inode。
            #   ⇒ 批量开工必须由 `start_all()` 统一把关一次，逐通道不再重复。
            # ★ 2026-11-10（J：P2 选定工步启动）：`from_index`（0 基，可选）=
            #   本次运行直接从该步开始；终态（跑完/中止/出错）+ 带步号 ⇒ 自动重载
            #   本工位上一次载入的**同一工序**（免现场再点一次「载入」）；
            #   终态 + 不带步号 ⇒ 维持原报错（普通重启仍走"先载入"口径）。
            if _prepare:
                self._prepare_logs()
            ex = self._get_or_create_executor(ch)
            thread = self._threads.get(ch)
            if thread and thread.is_alive():
                raise RuntimeError(f'CH{ch} 采样线程仍在运行，拒绝重复启动')
            snapshot = ex.lifecycle_snapshot()
            if snapshot['state'] in (ExecState.FINISHED, ExecState.ABORTED, ExecState.ERROR):
                if from_index is not None and ch in self._loaded:
                    _lp, _li = self._loaded[ch]
                    ex.load_procedure(_lp, _li)
                else:
                    raise RuntimeError(f'CH{ch} 处于 {snapshot["state"].value} 终态，需重新加载工序后再启动'
                                       + (f'（原因：{snapshot["error"]}）' if snapshot['error'] else ''))
            if ex.state == ExecState.IDLE:
                ex.start(from_index=from_index)
            flag = self._stop_flags.setdefault(ch, threading.Event())
            flag.clear()
            thread = threading.Thread(target=self._channel_loop, args=(ch, flag),
                                      name=f'ATS922-CH{ch}', daemon=True)
            self._threads[ch] = thread
            thread.start()

    # ─────────────────────────── 未开工只读轮询 ───────────────────────────
    # ★ 为什么需要（建 标准试验台 档案时暴露的通用性缺口）：
    #   参照端客户口径「插上电池无论在不在充放电必须能够看到电池电压和温度」
    #   （`legacy-ref/dist/demo-multi-ch/web/index.html:2114`），参照卡片上也写着
    #   「未开工：内核只读轮询…不落库、不判定、不报警」（同文件 3119 行）。
    #   而本框架的 `Executor.tick()` 在 IDLE 时直接 return ⇒ **开工前屏幕全空**。
    #   通用台架 上被"反正要先开工"掩盖了；接到 标准试验台 这种 349 通道试验台就成硬伤。
    # ★ 为什么用**一个线程轮询全部通道**，而不是给每通道起一个线程：
    #   通用台架 只有 4/8 个通道，标准试验台 有 **349** 个。
    #   349 个 daemon 线程各持一个驱动句柄，光是上下文切换就够呛，
    #   而且监视只需要"屏幕上有个数"，不需要与作业同频。
    #   ⇒ 单线程、慢一档、轮流采。
    # ★ 边界（与 `Executor.tick()` 严格区分）：
    #   只调 `monitor_tick()` —— 它内部保证不写输出、不判定、不落库、不报警。
    def start_monitor(self):
        """启动未开工只读轮询（幂等）。已开工的通道由 `_channel_loop` 负责，这里跳过。"""
        with self._lock:
            if self._monitor_thread and self._monitor_thread.is_alive():
                return
            self._monitor_stop = threading.Event()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop, args=(self._monitor_stop,),
                name='ATS922-Monitor', daemon=True)
            self._monitor_thread.start()

    def stop_monitor(self):
        ev = self._monitor_stop
        if ev:
            ev.set()
        th = self._monitor_thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(2.0, self.monitor_interval_s + 1.0))
        self._monitor_thread = None
        self._monitor_stop = None

    def _monitor_loop(self, stop_flag: threading.Event):
        while not stop_flag.is_set():
            snapshot = self.get_all_status()
            for ch, st in snapshot.items():
                # ★ 只在**未开工**时采：RUNNING/PAUSED 归 `_channel_loop`，
                #   终态（FINISHED/ABORTED/ERROR）不采 —— 那三种都有确定结论了，
                #   继续采只会让"已经结束"的通道看起来还在动。
                if st.get('state') != ExecState.IDLE.value:
                    continue
                ex = self._executors.get(ch)
                if ex is None:
                    # ★ 默认不主动创建执行器：349 个执行器各自要加载阈值/计算/安全配置，
                    #   那是"开工"时才付的代价。默认只采**已经存在**的执行器
                    #   （即：操作员点过、或工序载入过的那些通道）。
                    if not self.monitor_watch_all:
                        continue
                    with self._lock:
                        try:
                            ex = self._get_or_create_executor(ch)
                        except Exception:                     # noqa: BLE001
                            continue
                try:
                    ex.monitor_tick()
                except Exception:                             # noqa: BLE001
                    # 监视拍永不改变通道状态（见 monitor_tick 的边界说明）。
                    pass
            stop_flag.wait(self.monitor_interval_s)

    def _channel_loop(self, ch: int, stop_flag: threading.Event):
        ex = self._executors.get(ch)
        if not ex:
            return
        while not stop_flag.is_set():
            try:
                ex.tick()
            except Exception as e:
                with ex._state_lock:
                    ex.state = ExecState.ERROR
                    ex._error = str(e)
            state = ex.lifecycle_snapshot()['state']
            if state in (ExecState.FINISHED, ExecState.ABORTED, ExecState.ERROR):
                break
            stop_flag.wait(self.sample_interval_s)

    def stop_all(self):
        errors = []
        for ch in range(self.num_channels):
            try:
                self.stop_channel(ch)
            except Exception as exc:
                errors.append(f'CH{ch}: {exc}')
        if errors:
            raise RuntimeError('部分通道停止失败：' + '；'.join(errors))

    def stop_channel(self, ch: int):
        with self._lock:
            self._validate_channel(ch)
            flag = self._stop_flags.get(ch)
            if flag:
                flag.set()
            thread = self._threads.get(ch)
            if thread and thread is not threading.current_thread():
                thread.join(timeout=max(2.0, self.sample_interval_s + 1.0))
                if thread.is_alive():
                    raise RuntimeError(f'CH{ch} 采样线程未能在限定时间内停止')
            ex = self._executors.get(ch)
            if ex:
                ex.stop()

    def pause_channel(self, ch: int):
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            if ex:
                ex.pause()

    def resume_channel(self, ch: int):
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            if ex:
                ex.resume()

    def apply_stop_voltage(self, ch: int, stop_v):
        """把受试件构型的终止电压应用到该工位执行器。

        ★ 未实例化的通道直接忽略：登记可以发生在"还没载工序"之前，
          那时执行器尚不存在；等 load_procedure 时会读同一份登记值。
        """
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            if ex:
                ex.set_battery_stop_voltage(stop_v)

    def pause_all(self):
        for ch in range(self.num_channels):
            self.pause_channel(ch)

    def resume_all(self):
        for ch in range(self.num_channels):
            self.resume_channel(ch)

    def advance_channel(self, ch: int) -> dict:
        """★ 2026-11-09（审计 H1）：返回 {'advanced': bool, 'reason': str}，
          让 UI 能如实回报"推进了/没推进"（原先静默 no-op + 恒回 ok）。"""
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            if ex:
                advanced, why = ex.advance_step()
                return {'advanced': advanced, 'reason': why}
            return {'advanced': False, 'reason': '通道不存在'}

    def seek_channel(self, ch: int, idx: int) -> dict:
        """★ 2026-11-10（J：P2 工步进行中可选上一步/某一步，点「下一步」抓当前数据）：
        手动跳到指定步，跳转前**原子地**抓取被离开一步的实测值。
        返回 `Executor.seek_to` 的字典（ok/from/to/captured 或 ok=False+error）。"""
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            if ex is None:
                return {'ok': False, 'error': '通道不存在'}
            return ex.seek_to(idx)

    def capture_channel(self, ch: int) -> bool:
        """★ 手动抓取本工位当前测试点的实测值（照 标准试验台 Loop-4）。

        ★ 为什么要经监督器而不让 UI 直接抓：抓取值来自采样线程维护的
          实时值与稳定窗口 ⇒ 由采样线程下一拍消费才保证**同一拍**。
          （见 `Executor.request_capture` 的说明。）
        ★ 返回"是否受理"：没开工/没载工序 ⇒ False（UI 如实提示，不造假记录）。
        """
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            if ex is None:
                return False
            return ex.request_capture('manual')

    def abort_channel(self, ch: int, reason: str = ''):
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            if ex:
                ex.abort(reason)
            flag = self._stop_flags.get(ch)
            if flag:
                flag.set()

    def get_all_status(self) -> dict[int, dict]:
        with self._lock:
            return {ch: (self._executors[ch].get_status() if ch in self._executors
                         else self._idle_status(ch))
                    for ch in range(self.num_channels)}

    @staticmethod
    def _idle_status(ch: int) -> dict:
        return {
            'channel': ch, 'state': ExecState.IDLE.value, 'error': None,
            'stop_note': '', 'procedure': '', 'paragraph': '', 'paragraph_name': '',
            'test_point': '', 'msg': '', 'progress': [0, 0], 'values': {}, 'raw': {},
            'age_s': None, 'ts': None, 'result': '', 'csv_file': '',
            'step_params': [], 'calc_values': {}, 'calc_dangling': [],
            'judge_summary': {'overall': 'UNKNOWN'}, 'safety_events': [],
            'safety_level': 'OK', 'loops': [],
        }

    def get_channel_status(self, ch: int) -> Optional[dict]:
        with self._lock:
            self._validate_channel(ch)
            ex = self._executors.get(ch)
            return ex.get_status() if ex else None

    def _validate_channel(self, ch: int):
        if isinstance(ch, bool) or not isinstance(ch, int) or not 0 <= ch < self.num_channels:
            raise ValueError(f'通道号超出范围: {ch!r}')

    def _get_or_create_executor(self, ch: int) -> Executor:
        self._validate_channel(ch)
        if ch not in self._executors:
            cfg = ExecConfig(channel_index=ch, machine_id=self.machine_id,
                             profile_dir=self.profile_dir, output_dir=self.output_dir,
                             driver_type=self.driver_type,
                             driver_config=dict(self.hardware),
                             sample_interval_s=self.sample_interval_s,
                             sim_auto_ack=self.sim_auto_ack)
            self._executors[ch] = Executor(cfg)
        return self._executors[ch]
