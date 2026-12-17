# -*- coding: utf-8 -*-
"""BenchFlow 驱动接口 — 照 标准试验台 的 wireflow 模式（Init/Read/Write/Close/IsOnline）

设计原则：
- 统一的是驱动接口，不是总线（标准试验台 的 MTS 7000 有串口和 TCP 两套实现、接口一致）
- 驱动层只做 I/O，不做判定、不做计算
- 必须提供 Simulated 驱动（无硬件也能开发和测试）
- 每通道独立进程 → 每进程一个驱动实例
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Optional


class DriverError(Exception):
    pass


class DriverTimeout(DriverError):
    pass


class DriverOffline(DriverError):
    pass


class DriverBase(ABC):
    """驱动接口（照 标准试验台 的 wireflow：Init/Capture/Close + IsOnline）"""

    @abstractmethod
    def init(self, config: dict) -> None:
        """初始化硬件连接。config 来自 profile.json 的 hardware 段。"""

    @abstractmethod
    def read_raw(self, ch) -> float | bool:
        """读一个通道的原始值（未换算）。ch 是 Channel 对象。"""

    @abstractmethod
    def write_raw(self, ch, value: float | bool) -> None:
        """写一个通道的原始值。"""

    @abstractmethod
    def close(self) -> None:
        """关闭连接。"""

    @abstractmethod
    def is_online(self) -> bool:
        """硬件是否在线。"""

    def read(self, ch) -> float | bool:
        """读并换算为工程值。数字量返回 bool（支持通道反相 inverse）。"""
        raw = self.read_raw(ch)
        if ch.is_digital:
            b = bool(raw)
            return (not b) if getattr(ch, 'inverse', False) else b
        return ch.raw_to_engineering(raw)

    #: 驱动是否支持**批量读**（一次 I/O 拿一组通道）。
    #  ★★ 2026-10-08 新增（需求方裁定 B3：把 `machines.*.polls` 接上）。
    #  ★ 为什么需要"批量"而不只是"逐条读也行"：
    #    逐条读**每条一帧**，一组 8 个通道就是 8 次往返。两次读数之间隔着
    #    好几帧的时间 ⇒ **同一组数据不是同一时刻的**。
    #    对"分组物理量映射"这种场景（电压/电流是一组，要一起解释）有实质影响：
    #    读到的 8 个值分属 8 个瞬间，算出来的功率/效率就不准。
    #    `machines.*.polls` 声明的正是"一帧读 N 个"，本方法就是它的承接点。
    #  ★ 默认 False ⇒ 未实现的驱动（SIM / OPC UA）自然退回逐条读，
    #    调用方据此决定走哪条路（**不假装支持**）。
    supports_batch_read: bool = False

    def read_batch(self, channels: list) -> dict:
        """**批量读**一组通道 → `{通道名: (raw, 工程值)}`。

        ★ 默认实现 = 逐条读（等价于原来的行为）⇒ 未实现批量读的驱动**零回归**。
        ★ 返回的 dict **必须**包含传入的每个通道名（读失败的填 `(None, None)`）——
          调用方按"缺键 = 配置错误、值为 None = 本次无读数"区分，不能靠猜。
        """
        out = {}
        for ch in channels:
            try:
                out[ch.name] = self.read_with_raw(ch)
            except DriverError:
                out[ch.name] = (None, None)
        return out

    def read_with_raw(self, ch) -> tuple:
        """一次 I/O 同时拿到 **(原始码值, 工程值)**。

        ★ 为什么需要它：界面读数格的副行要显示「raw 0741 · 12 s 前 ●」
          （照 通用台架 UI-001 §5.3）——「这个数是怎么来的」必须能当场自证，
          否则现场分不清"换算错了"还是"传感器坏了"。
        ★ 为什么不让上层自己调 read_raw + raw_to_engineering：
          换算只应在驱动层发生一次。上层各写一遍，迟早两处不一致。
        """
        raw = self.read_raw(ch)
        # ★ `None` 是合法返回（"这一路本次没有读数"），必须原样透传而不是去换算。
        #   自测踩到：模拟器/真实传感器把某路置空后，`ch.raw_to_engineering(None)`
        #   直接 `TypeError: unsupported operand type(s) for *: 'NoneType' and 'float'`，
        #   而这个异常**不是 DriverError** ⇒ 会被 executor 的宽 except 接成
        #   "Unexpected"，把整台工位打成 ERROR 终态。
        #   语义上"没有读数"是**正常业务状态**（界面显示破折号 + 斜纹），
        #   不该升级成"设备故障"。所以在这里就把它挡住。
        if raw is None:
            return None, None
        if ch.is_digital:
            b = bool(raw)
            return raw, ((not b) if getattr(ch, 'inverse', False) else b)
        return raw, ch.raw_to_engineering(raw)

    def write(self, ch, value: float | bool) -> None:
        """工程值 → 原始值 → 写入（数字量支持通道反相 inverse）。"""
        if ch.is_digital:
            b = bool(value)
            if getattr(ch, 'inverse', False):
                b = not b
            raw = 1 if b else 0
        else:
            raw = ch.engineering_to_raw(float(value))
        self.write_raw(ch, raw)


class SimulatedDriver(DriverBase):
    """模拟驱动 — 无硬件时开发和测试用。

    ★★ 2026-10-08 重做（原实现有**保真度缺口**，实测抓到）：
      旧实现对所有模拟量一律返回**量程中点**。
      本机充电电流量程是 0–0.52 A ⇒ 中点 = **0.26 A**，
      而工序「标准充电」要求 0.5 A（0.48–0.52）⇒ **模拟器永远够不着**，
      于是"明明正常开工"也被如实判成**不合格**（判定逻辑没错，是模拟器不真实）。

      现在改为**按档案标称值建模**（做法与参照项目 `tools/battery_sim.py` 一致：
      它取 `cmm_limits.charge_current_nominal_ma` 等作为模型输入）：
        · 充电中（充电继电器合）⇒ 充电电流 ≈ 标称值，放电电流 ≈ 0
        · 放电中（放电继电器合）⇒ 放电电流 ≈ 标称值，充电电流 ≈ 0
        · 都不合      ⇒ 两个电流都 ≈ 0（开路，读数就是 0，不是"没数据"）
        · 电压   —— 按 SOC 在 [终止电压, 满电电压] 间缓慢变化（充电升、放电降）
        · 温度   —— 一阶弛豫到环境温度 + 充/放稳态温升
      标称值来源优先级：**通道自带范围 → profile 的 cmm_limits → 兜底**。
      ★ 纪律不变：驱动层**只造数据、不做判定**；判定仍在 judge.py。
      ★ 兼容：`set_value()` 注入的值**优先**于模型（测试要固定读数时用）。
    """

    #: 环境温度（℃）。与现场常温一致，可用 `--ambient` 类参数覆盖。
    AMBIENT_C = 25.0
    #: 温度弛豫时间常数（秒）
    TAU_T = 60.0
    #: 满电电压默认值（V）——仅当通道上没有量程上限时才用
    V_FULL_DEFAULT = 7.68

    def __init__(self):
        self._values: dict[str, float | bool] = {}
        self._online = True
        self._config: dict = {}
        self._fault_inject: dict[str, Exception] = {}
        self._t0 = time.monotonic()
        #: 继电器状态（由 write_raw 驱动，模拟"设备真的在充/放电"）
        self._relay: dict[str, bool] = {}
        #: 每通道的 SOC 与温度（0..1 / ℃），惰性初始化
        self._soc: dict[int, float] = {}
        self._temp: dict[int, float] = {}
        #: 本驱动的通道索引 → 通道对象（init 时建立，供模型反查）
        self._chans: list = []
        self._cmm: dict = {}

    def init(self, config: dict) -> None:
        self._config = config or {}
        self._online = True
        chans = self._config.get('channels') or []
        self._chans = list(chans)
        self._cmm = self._config.get('cmm_limits') or {}

    # ---------- 模型参数（全部来自档案，不写死设备数值） ----------
    def _by_suffix(self, ch) -> str:
        """通道名的尾段，如 AI_CH0_CHARGE_CURR → CHARGE_CURR（用于分类）。"""
        n = str(getattr(ch, 'name', '') or '').upper()
        parts = n.split('_')
        return '_'.join(parts[2:]) if len(parts) > 2 else n

    def _ch_index(self, ch) -> int:
        n = str(getattr(ch, 'name', '') or '')
        for i in range(64):
            if f'CH{i}_' in n:
                return i
        return 0

    def _nominal(self, ch, suffix: str, fallback_key: str, fallback: float) -> float:
        """取该量的**标称值**：档案 cmm_limits 优先，其次通道量程上限，最后兜底。"""
        v = self._cmm.get(fallback_key)
        if isinstance(v, (int, float)) and v:
            return float(v)
        hi = getattr(ch, 'high_range', None)
        if isinstance(hi, (int, float)) and hi:
            return float(hi)
        return float(fallback)

    def _relay_on(self, ch, kind: str) -> bool:
        """该通道的充/放电继电器是否合上。

        ★ 通道命名以**档案的 channels.csv 为准**（这里按实测到的实际名字写，
          不臆造）：`DO_CH{n}_CHARGE_CMD`（描述「充电继电器 CH0」）/
          `DO_CH{n}_DISCHARGE_CMD` / `DO_CH{n}_PLC_CHARGE_CMD` / `DO_CH{n}_PLC_DISCHARGE_CMD`。
          设备侧是"充电继电器 + PLC 充电组"并联控制同一路输出，
          所以**任一合上就算在充电**（与现场接线一致）。
        ★ 用 `kind`（'CHARGE'/'DISCHARGE'）判定，不绑定具体后缀，
          这样以后通道改名（如 RELAY→CMD）不会静默失效。
        """
        idx = self._ch_index(ch)
        flags = self._relay
        if kind == 'CHARGE':
            return bool(flags.get(f'CH{idx}_CHARGE') or flags.get(f'CH{idx}_PLC_CHARGE'))
        return bool(flags.get(f'CH{idx}_DISCHARGE') or flags.get(f'CH{idx}_PLC_DISCHARGE'))

    def _battery_voltage(self, ch, idx: int) -> float:
        """端电压：按 SOC 在 [终止电压, 满电] 间取值，充/放时向目标缓慢移动。"""
        lo = getattr(ch, 'low_range', 0.0) or 0.0
        hi = getattr(ch, 'high_range', None) or self.V_FULL_DEFAULT
        soc = self._soc.get(idx, 0.5)
        span = max(1e-6, hi - lo)
        # 充/放电让 SOC 变化（速率取"几分钟跑完一轮"的量级，便于观察）
        chg = self._relay_on(ch, 'CHARGE')
        dis = self._relay_on(ch, 'DISCHARGE')
        if chg:
            soc = min(1.0, soc + 0.0006)
        elif dis:
            soc = max(0.0, soc - 0.0006)
        self._soc[idx] = soc
        return lo + span * (0.15 + 0.7 * soc)

    def _temperature(self, idx: int) -> float:
        """温度：一阶弛豫到「环境 + 充/放稳态温升」。"""
        target = self.AMBIENT_C
        t = self._temp.get(idx, self.AMBIENT_C)
        t += (target - t) * 0.01
        self._temp[idx] = t
        return t

    def _model_value(self, ch):
        """按通道语义给出**工程值**（调用方再反算成原始码值）。

        ★★ 真实缺陷（本轮实测抓到，经典子串陷阱）：
          原先按 `'CHARGE_CURR' in suffix` / `'DISCHARGE_CURR' in suffix` 顺序判断，
          而 **`'CHARGE_CURR'` 是 `'DISCHARGE_CURR'` 的子串** ⇒
          `AI_CH0_DISCHARGE_CURR` 会先命中**充电**分支，去查充电继电器（没合）⇒ 返回 0，
          放电时电流读数恒为 0（"合了放电继电器却读不到电流"）。
          ⇒ 判据必须**先排除**再匹配，或直接比相等。
          这里改成 `endswith` + 先判 DISCHARGE，两条一起用，避免以后再踩。
        """
        suffix = self._by_suffix(ch)
        idx = self._ch_index(ch)
        t = time.monotonic() - self._t0

        # ★ 顺序要紧：先 DISCHARGE（它是 CHARGE 的超串），再 CHARGE。
        if suffix.endswith('DISCHARGE_CURR'):
            if self._relay_on(ch, 'DISCHARGE'):
                nom = self._nominal(ch, suffix, 'discharge_current_nominal_ma', 6000.0)
                # 档案里若是 mA 口径而通道是 A 口径，按通道量程归一
                hi = getattr(ch, 'high_range', None)
                if isinstance(hi, (int, float)) and hi and nom > hi * 10:
                    nom = nom / 1000.0
                return nom + 0.004 * nom * ((t % 7) / 7 - 0.5)
            return 0.0

        if suffix.endswith('CHARGE_CURR'):
            if self._relay_on(ch, 'CHARGE'):
                nom = self._nominal(ch, suffix, 'charge_current_nominal_ma', 500.0)
                hi = getattr(ch, 'high_range', None)
                if isinstance(hi, (int, float)) and hi and nom > hi * 10:
                    nom = nom / 1000.0
                return nom + 0.004 * nom * ((t % 7) / 7 - 0.5)
            return 0.0

        if 'VOLT' in suffix:
            return self._battery_voltage(ch, idx)

        if 'TEMP' in suffix:
            return self._temperature(idx)

        # 其余未建模的量：保持"量程中点 + 微漂"（原行为，不给假语义）
        scale = getattr(ch, 'scale', 1.0) or 1.0
        eng_lo = getattr(ch, 'low_range', 0.0) or 0.0
        eng_hi = getattr(ch, 'high_range', None) or 1.0
        if eng_hi <= eng_lo:
            eng_lo, eng_hi = 0.0, 1.0
        mid = (eng_lo + eng_hi) / 2.0
        return mid + 0.02 * (eng_hi - eng_lo) * ((t % 10) / 10 - 0.5)

    def read_raw(self, ch) -> float | bool:
        if ch.name in self._fault_inject:
            raise self._fault_inject[ch.name]
        if not self._online:
            raise DriverOffline('SimulatedDriver: offline')
        # 注入值优先（测试要固定读数时用）
        if ch.name in self._values:
            return self._values[ch.name]
        if ch.is_digital:
            # ★ 数字量默认：**工位上插着电池**（`DI_CH{n}_BATTERY_PRESENT` = True）。
            #   为什么默认 True 而不是 False：模拟器的定位是"冒充一台**装着电池、正在作业**
            #   的设备"（参照项目 battery_sim 同样默认建一块 SOC0 的电池）。
            #   若默认 False，界面一律显示"未插底座"，看不出正常开工长什么样 ——
            #   那不是"诚实"，是**没法用它观察正常流程**。
            #   ★ 要模拟"空位"仍可：`set_value(name, False)` 或 fault 注入。
            n = str(getattr(ch, 'name', '') or '').upper()
            if 'BATTERY_PRESENT' in n or 'IN_PLACE' in n:
                return True
            return False
        # ★ 必须返回【原始值】而不是工程量 —— read() 会再做 raw*scale+offset。
        #   若无脑返回工程中值，会被 scale 再乘一次（如放电电流 6.6A 变成 121A）。
        eng = self._model_value(ch)
        scale = getattr(ch, 'scale', None) or 1.0
        offset = getattr(ch, 'offset', 0.0) or 0.0
        return (eng - offset) / scale

    def write_raw(self, ch, value):
        """写原始值。★ 继电器（DO）的写入**同时更新模型状态** ——
        这样"上位机合上充电继电器 ⇒ 模拟器的电流/电压真的开始动"，
        否则界面点了开工、读数却一直不动，看不出"到底有没有生效"。

        ★ 通道名以档案为准（实测名）：`DO_CH{n}_CHARGE_CMD` / `_DISCHARGE_CMD` /
          `_PLC_CHARGE_CMD` / `_PLC_DISCHARGE_CMD`。用**名字里含哪个语义词**判定，
          不按固定后缀匹配 —— 归档里改一次命名就不会静默失效。
        """
        self._values[ch.name] = value
        if ch.is_digital:
            idx = self._ch_index(ch)
            n = str(getattr(ch, 'name', '') or '').upper()
            on = bool(value)
            if 'CHARGE' in n and 'DISCHARGE' not in n:
                # PLC 充电组与充电继电器并联控制同一路 → 分开记，任一合上即在充电
                key = f'CH{idx}_PLC_CHARGE' if 'PLC' in n else f'CH{idx}_CHARGE'
                self._relay[key] = on
            elif 'DISCHARGE' in n:
                key = f'CH{idx}_PLC_DISCHARGE' if 'PLC' in n else f'CH{idx}_DISCHARGE'
                self._relay[key] = on

    def close(self):
        self._values.clear()

    def is_online(self) -> bool:
        return self._online

    def degraded_reason(self) -> str:
        """模拟器的降级原因。

        ★ 为什么模拟器也要有：`/api/status` 的链路横幅靠它给出**可读解释**。
          自测时模拟器没有这个方法 ⇒ 注入 offline 后界面只显示
          "中断 1 个工位"却**不带原因**，运维看不出是模拟注入还是真掉线。
          接口一致（与 ModbusRTUDriver 同名同语义）比"模拟器可以偷懒"重要 ——
          否则"注入故障 → 看界面"这条最常用的自检路径本身就是残的。
        """
        if self._online:
            return ''
        return '模拟器已被置为离线（/api/sim/fault mode=offline；仅模拟驱动可用）'

    def set_value(self, channel_name: str, value):
        self._values[channel_name] = value

    def set_offline(self):
        self._online = False

    def set_online(self):
        self._online = True

    def inject_fault(self, channel_name: str, error: Exception):
        self._fault_inject[channel_name] = error

    def clear_fault(self, channel_name: str):
        self._fault_inject.pop(channel_name, None)


class ModbusRTUDriver(DriverBase):
    """Modbus RTU 驱动 — 走蓝牙 485。

    复用 legacy-ref 的 modbus.py 通信层。
    每通道独立进程 → 每进程一个驱动实例。

    ★★ 通信韧性（标准试验台 对标 P0，原先**完全没有**）★
      修复前的实测行为：链路一断（拔蓝牙/对端掉电/线松），`read_raw` 抛
      `DriverError` 之后：
        ① `_online` **没有任何地方复位** ⇒ `is_online()` 永远返回 False；
        ② **不重连** ⇒ 即使链路自己恢复了，驱动也再不会去碰串口。
      结果 = **一次抖动 = 该工位到进程结束为止彻底失能**，操作员只能重启软件。
      这对"跑几小时的充放电测试"是不可接受的（一次瞬时干扰废掉整轮）。

      现在的行为（三段式，全部可配置，不改代码换参数 —— R4）：
        ① **退避重连**：失败后按 `reconnect_backoff_s` 递增等待并尝试重连，
           最多 `reconnect_max_attempts` 次；重连成功 ⇒ 恢复在线、计数器清零；
        ② **降级标记**：在退避窗口内 `is_online()` 返回 False 且
           `degraded_reason()` 说明原因 —— 让上层/UI 能显示"为什么没数据"，
           而不是一个没有解释的空洞；
        ③ **不掩盖**：重连期间**照常抛 DriverError**（不返回上一次的旧值）。
           这一点是刻意的：记录 CSV 是判定证据本体，用旧值冒充新值
           = 伪造证据，比缺失更危险。
    """

    def __init__(self):
        self._transport = None
        self._transports: dict = {}
        self._slave_port: dict[int, str] = {}
        self._config: dict = {}
        self._online = False
        self._reconnect_attempts = 0
        self._next_retry_at = 0.0
        self._last_error = ''
        self._consecutive_failures = 0
        self._reconnect_count = 0
        #: 传输层工厂 —— 唯一的**可替换点**，用于：
        #  ① 无硬件时的自动化测试（注入假串口，不让测试依赖真实 COM 口）；
        #  ② 将来换总线（TCP/其他）时不必改驱动逻辑。
        #  ★ 默认 None ⇒ `init()` 用真实的 SerialTransport（生产路径不变）。
        self._transport_factory = None

    def _make_transport(self, config: dict):
        if self._transport_factory is not None:
            return self._transport_factory(config)
        from framework.driver_modbus_impl import SerialTransport
        return SerialTransport(
            port=config.get('port'),
            baudrate=int(config.get('baudrate', 9600)),
            bytesize=int(config.get('bytesize', 8)),
            parity=config.get('parity', 'N'),
            stopbits=int(config.get('stopbits', 1)),
            timeout=float(config.get('timeout_s', 1.0)),
            retries=int(config.get('retries', 1)),
        )

    def _transport_for(self, slave: int):
        """按从站号路由到对应串口传输层（支持多串口拓扑，缺省回退主端口）。"""
        pname = self._slave_port.get(int(slave))
        if pname and pname in self._transports:
            return self._transports[pname]
        return self._transport

    def init(self, config: dict) -> None:
        self._config = config
        ports = config.get('ports') or {}
        port = config.get('port') or ports.get('data')
        if not port:
            raise DriverError('Modbus configuration requires hardware.port or hardware.ports.data')
        cfg = dict(config)
        cfg['port'] = port
        self._transport = self._make_transport(cfg)
        self._transport.acquire()
        self._transports = {str(port): self._transport}
        self._slave_port = {}
        # 多串口支持：若 ports 中含不同物理口且 polls 声明了 slave→port_role，则为其它口建传输层
        for role, pval in (ports.items() if isinstance(ports, dict) else ()):
            pstr = str(pval or '').strip()
            if pstr and pstr not in self._transports:
                pcfg = dict(config)
                pcfg['port'] = pstr
                tr = self._make_transport(pcfg)
                tr.acquire()
                self._transports[pstr] = tr
        for poll in (config.get('polls') or []):
            if isinstance(poll, dict) and poll.get('slave') is not None:
                role = str(poll.get('port') or 'data')
                pstr = str(ports.get(role) or port).strip()
                if pstr in self._transports:
                    self._slave_port[int(poll['slave'])] = pstr
        self._online = True
        self._next_retry_at = 0.0
        self._last_error = ''
        # ★★ `_reconnect_attempts` / `_consecutive_failures` 在这里**故意不复位**。
        #    自测时这里复位了，症状是"达到重连上限后不放弃"：
        #    每次重连"成功"（串口能打开）就把计数清零，紧接着读又超时；
        #    于是 `reconnect_max_attempts=2` 永远到不了 ⇒ 上限形同虚设，
        #    驱动会**永远**按固定间隔重试。
        #    关键区别：**"串口能打开"不等于"链路能用"**。
        #    计数要表达的是"连续多少次没能真正读到数据"，
        #    因此只能在**读成功**时清零（见 read_raw/write_raw 的成功分支）。

    # ---- 通信韧性辅助 -------------------------------------------------
    def _backoff_seconds(self) -> float:
        """指数退避（带上限）。第 n 次失败等 base * 2^(n-1)，封顶 max_s。

        ★ 为什么必须封顶：不封顶的话，链路断 10 分钟后重试间隔会长到数小时，
          操作员插回线缆也等不到恢复 —— "自动恢复"就变成了"永不恢复"。
        """
        base = float(self._config.get('reconnect_backoff_s', 1.0))
        cap = float(self._config.get('reconnect_backoff_max_s', 30.0))
        return min(cap, base * (2 ** max(0, self._reconnect_attempts - 1)))

    def _try_reconnect(self) -> bool:
        """尝试重建链路。成功 ⇒ True 并恢复在线。"""
        if not self._transport:
            # 没有 transport（init 从未成功或已 close）⇒ 用原配置重来一次
            if not self._config:
                return False
            try:
                self.init(self._config)
                self._reconnect_count += 1
                return True
            except Exception:                                 # noqa: BLE001
                return False
        try:
            # 若传输层支持 force_reopen（真实共享 SerialTransport），直接重开底层句柄，
            # 避免多通道共享同一 COM 口时单通道 release 因 ref_count>0 无法真正关闭卡死串口
            if hasattr(self._transport, 'force_reopen') and self._transport_factory is None:
                for tr in list(self._transports.values()) or [self._transport]:
                    tr.force_reopen()
                self._online = True
                self._next_retry_at = 0.0
                self._last_error = ''
                self._reconnect_count += 1
                return True
            # 关掉旧的再开新的：串口可能已被对端占用/处于半死状态
            for tr in list(self._transports.values()) or [self._transport]:
                try:
                    tr.release()
                except Exception:                                 # noqa: BLE001
                    pass
            self._transport = None
            self._transports = {}
            self.init(self._config)
            self._reconnect_count += 1
            return True
        except Exception:                                     # noqa: BLE001
            return False

    def _note_failure(self, exc: Exception):
        """记录一次通信失败，并决定是否/何时重连。"""
        self._consecutive_failures += 1
        self._last_error = str(exc)
        self._online = False
        max_attempts = int(self._config.get('reconnect_max_attempts', 0))
        # ★ 已达上限 ⇒ 明确置为"不可恢复"（UI 能看出这是需要人工介入的状态，
        #   而不是"还在自动重试、等一会儿就好"）。0 表示不限次数。
        if 0 < max_attempts <= self._reconnect_attempts:
            self._next_retry_at = float('inf')
            return
        self._reconnect_attempts += 1
        self._next_retry_at = time.monotonic() + self._backoff_seconds()

    def _maybe_reconnect(self):
        """退避窗口到了就试一次重连。**在真正的 I/O 之前调用。**"""
        if self._online:
            return
        if self._next_retry_at == float('inf'):
            return                                     # 已到上限、明确放弃
        now = time.monotonic()
        if now < self._next_retry_at:
            return                                     # 还在退避窗口内，别打串口
        if self._try_reconnect():
            # ★ 只把"**在线**"标回来，**不**清零失败计数：
            #   串口打开了 ≠ 链路能用（见 init() 的注释）。
            #   真正的清零在 read_raw/write_raw 读**成功**之后。
            self._online = True
            self._next_retry_at = 0.0
            return
        # ★ 重连也失败 ⇒ **必须**继续推进计数与退避。
        #   自测时这里漏了，症状是"达到上限后不放弃"：
        #   `_reconnect_attempts` 永远停在 1、`_next_retry_at` 永远是
        #   "0.0s 后重试"，于是驱动**永远**按同一间隔无休止重试 ——
        #   上限形同虚设，且 UI 上那句"0.0s 后重试"是假的（它其实刚失败过）。
        self._reconnect_attempts += 1
        max_attempts = int(self._config.get('reconnect_max_attempts', 0))
        if 0 < max_attempts <= self._reconnect_attempts:
            self._next_retry_at = float('inf')
        else:
            self._next_retry_at = time.monotonic() + self._backoff_seconds()

    def degraded_reason(self) -> str:
        """给 UI 的"为什么没数据"解释。在线时返回空串。"""
        if self._online:
            return ''
        if self._next_retry_at == float('inf'):
            return f'通信已放弃重连（达到上限）：{self._last_error}'
        left = max(0.0, self._next_retry_at - time.monotonic())
        return (f'通信中断（连续 {self._consecutive_failures} 次失败）：'
                f'{self._last_error}；{left:.1f}s 后重试'
                if self._last_error else '通信未建立')

    @staticmethod
    def _decode_registers(ch, values):
        """把寄存器列表交给通道解码（无 decode_registers 时退回第一个字）。

        ★ 兼容旧通道对象：`SimulatedDriver` 等路径传进来的对象未必是
          `Channel`，此时按原行为取第一个寄存器。
        """
        decoder = getattr(ch, 'decode_registers', None)
        if callable(decoder):
            return decoder(values)
        return values[0]

    def read_raw(self, ch) -> float | bool:
        self._maybe_reconnect()
        if not self._transport or not self._online:
            raise DriverOffline(
                f'Modbus not connected for {ch.name}：{self.degraded_reason()}')
        slave = ch.slave_addr
        addr = ch.register_int
        tr = self._transport_for(slave)
        try:
            width = max(1, int(getattr(ch, 'register_width', 1) or 1))
            if ch.register_type == 'coil':
                out = tr.read_coil(slave, addr)
            elif ch.register_type == 'discrete':
                out = tr.read_discrete(slave, addr)
            elif ch.register_type == 'input' or int(ch.func_code) == 4:
                out = self._decode_registers(ch, tr.read_input(slave, addr, width))
            elif ch.register_type == 'holding' or int(ch.func_code) == 3:
                out = self._decode_registers(ch, tr.read_holding(slave, addr, width))
            else:
                raise DriverError(f'Unsupported register type {ch.register_type!r} for {ch.name}')
        except DriverError as exc:
            # ★ 只把**通信类**故障计入断链；"寄存器类型不支持"这类配置错误
            #   重连一万次也没用，不该让驱动进入退避状态（否则真正的配置错误
            #   会被伪装成"通信不稳"，排障方向被带偏）。
            if isinstance(exc, DriverOffline) or 'Unsupported register type' not in str(exc):
                self._note_failure(exc)
            raise
        # ★ 成功 ⇒ 这才是"链路确实能用"的证据，在这里**一并**清掉全部失败痕迹
        #   （含 `_reconnect_attempts`）。放在这里而不是"重连成功时"，
        #   是因为"串口打开了"不等于"链路能用"（见 init() 注释）。
        self._consecutive_failures = 0
        self._reconnect_attempts = 0
        self._next_retry_at = 0.0
        self._last_error = ''
        return out

    #: Modbus **支持**批量读（FC03/FC04 天然支持"起始地址 + 数量"一次读 N 个）。
    supports_batch_read = True

    def read_batch(self, channels: list) -> dict:
        """**一帧读一组**（需求方裁定 B3：把 `machines.*.polls` 接上）。

        ★ 2026-11-05 补齐：按通道的**寄存器宽度**切段（`float32` 占 2 个寄存器）。
        ★ 2026-12-06 修：
          1) 进入前走 `_maybe_reconnect()` + 在线检查（与 read_raw 一致，不再绕过退避窗口）；
          2) 切段遵守 Modbus 单帧上限（寄存器 ≤125、位 ≤2000）；
          3) 仅在有段成功且无失败时才清零失败计数（原实现在 except 之后无条件清零，破坏退避状态机）。
        """
        self._maybe_reconnect()
        if not self._transport or not self._online:
            raise DriverOffline(
                f'Modbus not connected for batch read：{self.degraded_reason()}')
        out = {}
        # ① 按 (从站, 类型, 功能码) 分组 —— 只有同组才能一帧读
        buckets: dict = {}
        for ch in channels:
            key = (int(getattr(ch, 'slave_addr', 0) or 0),
                   str(getattr(ch, 'register_type', 'holding') or 'holding').lower(),
                   int(getattr(ch, 'func_code', 3) or 3))
            buckets.setdefault(key, []).append(ch)

        any_ok = False
        any_fail = False
        for (slave, rtype, func), chs in buckets.items():
            # ② 段内按地址排序，切成**连续且不超协议上限**的段（宽度感知）
            def _addr(c):
                try:
                    return c.register_int
                except Exception:                             # noqa: BLE001
                    return None
            usable = []
            for c in chs:
                a = _addr(c)
                if a is None:
                    out[c.name] = (None, None)
                    continue
                w = max(1, int(getattr(c, 'register_width', 1) or 1))
                usable.append((a, w, c))
            usable.sort(key=lambda t: t[0])
            is_digital = rtype in ('coil', 'discrete')
            max_span = 2000 if is_digital else 125
            segs, cur = [], []
            for a, w, c in usable:
                if cur:
                    seg_start = cur[0][0]
                    next_end = max(max(x + y for x, y, _ in cur), a + w)
                    if a != cur[-1][0] + cur[-1][1] or (next_end - seg_start) > max_span:
                        segs.append(cur)
                        cur = []
                cur.append((a, w, c))
            if cur:
                segs.append(cur)

            # ③ 每段一次读（span = 段内最后一个通道的末地址 − 段首地址）
            tr = self._transport_for(slave)
            for seg in segs:
                start = seg[0][0]
                span = max(a + w for a, w, _ in seg) - start
                try:
                    if rtype == 'coil':
                        vals = tr.read_coil_batch(slave, start, span)
                    elif rtype == 'discrete':
                        vals = tr.read_discrete_batch(slave, start, span)
                    elif rtype == 'input' or func == 4:
                        vals = tr.read_input(slave, start, span)
                    elif rtype == 'holding' or func == 3:
                        vals = tr.read_holding(slave, start, span)
                    else:
                        raise DriverError(
                            f'Unsupported register type {rtype!r} for batch read')
                except Exception as exc:                      # noqa: BLE001
                    any_fail = True
                    # 整段失败 ⇒ 该段每个通道都是"本次无读数"
                    for _, _, c in seg:
                        out[c.name] = (None, None)
                    if isinstance(exc, DriverError):
                        if (isinstance(exc, DriverOffline)
                                or 'Unsupported register type' not in str(exc)):
                            self._note_failure(exc)
                    # ★ 离线时**向上抛**（让调用方知道"链路没了"）；其它
                    #   DriverError 已在本层消化为逐通道的 `(None, None)`。
                    if isinstance(exc, DriverOffline):
                        raise
                else:
                    any_ok = True
                    for a, w, c in seg:
                        chunk = vals[a - start: a - start + w]
                        if not chunk:
                            out[c.name] = (None, None)
                            continue
                        if is_digital:
                            raw = bool(chunk[0])
                            eng = (not raw) if getattr(c, 'inverse', False) else raw
                            out[c.name] = (raw, eng)
                        else:
                            raw = (c.decode_registers(chunk)
                                   if hasattr(c, 'decode_registers') else chunk[0])
                            out[c.name] = (raw, c.raw_to_engineering(raw))
        if any_ok and not any_fail:
            # 仅在确实读成功且无段失败时清掉失败痕迹
            self._consecutive_failures = 0
            self._reconnect_attempts = 0
            self._next_retry_at = 0.0
            self._last_error = ''
        return out

    def write_raw(self, ch, value):
        self._maybe_reconnect()
        if not self._transport or not self._online:
            raise DriverOffline(
                f'Modbus not connected for {ch.name}：{self.degraded_reason()}')
        slave = ch.slave_addr
        addr = ch.register_int
        tr = self._transport_for(slave)
        try:
            if ch.register_type == 'coil':
                tr.write_coil(slave, addr, bool(value))
            elif ch.register_type == 'holding':
                if str(getattr(ch, 'data_type', '') or '').lower() == 'float32':
                    raise DriverError(
                        f'Channel {ch.name}: float32 写入（FC16 双寄存器）尚未实现；'
                        '须按设备手册确认字序后补齐，不得猜测')
                raw_int = int(value) & 0xFFFF
                tr.write_single(slave, addr, raw_int)
            else:
                raise DriverError(f'Channel {ch.name} is not writable via {ch.register_type}')
        except DriverError as exc:
            # ★ 写失败**必须**计入断链：控制命令没送出去而界面还显示"在线"，
            #   是最危险的组合（操作员以为继电器已闭合）。
            if 'is not writable via' not in str(exc):
                self._note_failure(exc)
            raise
        self._consecutive_failures = 0
        self._reconnect_attempts = 0
        self._next_retry_at = 0.0
        self._last_error = ''
        return None

    def close(self):
        seen = set()
        for tr in list(self._transports.values()) + ([self._transport] if self._transport else []):
            if tr is not None and id(tr) not in seen:
                seen.add(id(tr))
                try:
                    tr.release()
                except Exception:
                    pass
        self._transports = {}
        self._transport = None
        self._online = False

    def is_online(self) -> bool:
        # ★ 注意：这里**不**触发重连（`is_online` 是查询，不该有副作用）。
        #   重连只在真正的读写之前发生 —— 否则 UI 每秒轮询一次状态
        #   就会把退避逻辑打乱（每个轮询都重置计时）。
        return self._online


class OpcNodeMissing(DriverError):
    """通道**没有声明 OPC 节点** —— 这是**配置缺失**，不是通信故障。

    ★★ 为什么要单独一个异常类型（2026-10-08 建 标准试验台 档案时暴露的真实缺陷）：
      原先"没有节点"与"链路断了"都抛 `DriverError` ⇒
      `Executor._read_channels()` 把它们**一视同仁**记成 `LINK LOST`。
      而 标准试验台 源表里实测 **30/349 条通道根本没有 OPC 节点**
      ⇒ 工位一开工，日志就报"链路中断"，**指向完全错误的方向**
      （运维会去查网络，而其实是"这份通道表缺 30 个节点地址"）。
    ★ 这是本项目第二次踩同一形态：上一轮是"没数据一律说成断链"（界面），
      这一轮是同一个错在**驱动层**又来一遍。
      ⇒ 归因必须分层：**配置缺失**（改档案能修）≠ **通信故障**（要查链路）。
    """


class OPCUADriver(DriverBase):
    """OPC UA 驱动 —— 按**节点 id** 寻址（标准试验台 对标：它就是 OPC UA 寻址）。

    ★★ 为什么必须新增这个驱动（而不是把节点串塞进寄存器列）：
      实测 标准试验台 的 349 条通道里 **319 条用 OPC UA 节点**（`ns=3;s=AI_Frequency`）寻址，
      **没有寄存器地址**。而本框架原先只有 `simulated` / `modbus_rtu` 两种驱动，
      `channels.csv` 的地址列叫「寄存器地址(hex)」——
      ⇒ 标准试验台 的寻址方式**在本框架里没有合法表达**。

    ★ 三种模式（`config['opcua_mode']`）：
      `sim`  —— **默认**。不连真服务器，按节点名回一个**确定性**的值。
                目的：让 349 通道的**显示/工位/判定/记录**链路能在无 PLC 时跑通。
                ★ 值必须**确定性**（同节点同值），否则趋势、判稳、判定全都不可复现。
      `stub`—— 结构与寻址校验用：**只记录访问过的节点**，不返回值正确性承诺。
      `live`—— 真连 OPC UA（需 `asyncua`）；**未实现**，调用即抛错并说明原因。
                ★ 不假装支持：写了"能连"却连不上，比明说"没实现"更误事。

    ★ 关于 `live` 为什么不做：本工程**没有 标准试验台 的 PLC**（`plc-host:4840`
      是原厂的台架，我们的环境里不存在）。实现一个连不上的客户端**无法验证**，
      而"未验证的代码"按本工程纪律必须标出来 —— 所以这里**显式拒绝**，
      而不是给一个看起来能用的空壳。
    """

    def __init__(self):
        self._config: dict = {}
        self._online = False
        self._mode = 'sim'
        #: stub/sim 模式下记录被访问过的节点（诊断与自检用）
        self.accessed: dict = {}
        self._last_error = ''

    def init(self, config: dict) -> None:
        self._config = config or {}
        self._mode = str(self._config.get('opcua_mode', 'sim') or 'sim').lower()
        if self._mode == 'live':
            # fail-closed：不提供"看起来能用"的空壳
            raise DriverError(
                'OPC UA live 模式未实现：本工程没有可连的 OPC UA 服务器'
                '（标准试验台 的 PLC 在 plc-host:4840，属原厂台架、不在本环境）。'
                '请用 opcua_mode=sim（默认，用于显示/判定链路验证）或 stub。')
        if self._mode not in ('sim', 'stub'):
            raise DriverError(f'未知的 opcua_mode: {self._mode!r}（可用：sim / stub）')
        self._online = True

    def _node_of(self, ch) -> str:
        node = str(getattr(ch, 'opc_node', '') or '')
        if not node:
            # ★ 抛**配置缺失**专用异常，不抛通用 DriverError（见类文档的说明）：
            #   否则上层会把它记成"链路断了"，把运维引向错误方向。
            raise OpcNodeMissing(
                f'通道 {ch.name} 没有声明 OPC 节点（`OPC节点` 列为空）'
                f'—— 这是**通道表缺配置**，不是通信故障')
        return node

    def read_raw(self, ch) -> float | bool:
        if not self._online:
            raise DriverOffline('OPCUADriver: offline')
        node = self._node_of(ch)
        self.accessed[node] = self.accessed.get(node, 0) + 1
        if self._mode == 'stub':
            # stub 不承诺值的正确性，只证明"寻址链路通了"
            raise DriverOffline(
                f'OPCUADriver stub 模式不返回值（节点 {node}）—— '
                f'stub 只用于校验寻址结构')
        # ★ sim：按节点名生成**确定性**值 —— 同节点永远同值。
        #   不随机：随机会让趋势/判稳/判定全部不可复现，
        #   而"可复现"是这套测试能不能当证据的前提。
        #   取值范围按通道量程中值，数字量按名字里的语义给 TRUE/FALSE。
        if ch.is_digital:
            up = node.upper()
            # 安全相关信号给"安全侧"（ESTOP 未触发 = FALSE 才安全）
            if 'ESTOP' in up or 'FAULT' in up or 'ALARM' in up:
                return False
            return True
        lo = float(getattr(ch, 'low_range', 0.0) or 0.0)
        hi = float(getattr(ch, 'high_range', 0.0) or 0.0)
        mid = (lo + hi) / 2.0
        # ★★ 2026-10-08 修（建 标准试验台 档案时，截图里看出**一排读数全一样**）。
        #   ★ 原实现：`h = sum(ord(c) for c in node)`，偏移取 `h % 100`
        #     ⇒ 只有 **100 个**可能的偏移值。通用台架 只有 4/8 个通道时看不出来；
        #       标准试验台 有 **349** 个通道 ⇒ 大量节点落到同一个 `h % 100`
        #       ⇒ 屏幕上出现"压力 1/2/3 全是 2940.0"这种**看起来像接错线**的画面。
        #   ★ 更根本的一点：`sum(ord(c))` 对**同类命名**几乎不敏感 ——
        #     通道名都是 `..._CH16_...`/`..._CH17_...`，数字位只差 1
        #     ⇒ 和只差 1 ⇒ 偏移几乎相同。**值的区分度必须来自整个名字，而不是字符和**。
        #   ★ 修法：用**位置加权**的滚动哈希（等价于把名字当一个 base-131 的数），
        #     并且用**取模于一个大质数**而不是 100
        #     ⇒ 不同名字几乎必然落到不同偏移，同类命名的相邻通道也被拉开。
        #   ★ 仍然**确定性**（同节点永远同值）：这是趋势/判稳/判定可复现的前提，
        #     换随机数会让这套测试失去当证据的资格。
        #   ★ 幅度仍是 ±2% 量程：不改变"值要落在量程内"这条既有约束
        #     （`SimulatedDriver` 的既有断言依赖它）。
        h = 0
        for c in node:
            h = (h * 131 + ord(c)) & 0xFFFFFFFF
        span = (hi - lo) or 1.0
        frac = ((h % 9973) / 9973.0) - 0.5          # ∈ [-0.5, 0.5)
        return mid + span * 0.02 * frac

    def write_raw(self, ch, value) -> None:
        if not self._online:
            raise DriverOffline('OPCUADriver: offline')
        node = self._node_of(ch)
        self.accessed[node] = self.accessed.get(node, 0) + 1
        if self._mode == 'sim':
            self._written = getattr(self, '_written', {})
            self._written[node] = value
            return
        raise DriverError(f'stub 模式不支持写（节点 {node}）')

    def close(self):
        self._online = False

    def is_online(self) -> bool:
        return self._online

    def degraded_reason(self) -> str:
        if self._online:
            return ''
        return self._last_error or '未连接'


def create_driver(driver_type: str, config: dict) -> DriverBase:
    """工厂函数：按配置创建驱动实例（兼容 1.0 单总线与 2.0 Multi-Bus/SCPI/TCP）。"""
    dtype = str(driver_type or 'simulated').lower()
    if dtype == 'simulated':
        return SimulatedDriver()
    elif dtype == 'modbus_rtu':
        return ModbusRTUDriver()
    elif dtype == 'modbus_tcp':
        from framework.driver_modbus_tcp import ModbusTCPDriver
        return ModbusTCPDriver()
    elif dtype in ('scpi', 'scpi_serial', 'scpi_tcp'):
        from framework.driver_scpi import SCPIDriver
        return SCPIDriver()
    elif dtype == 'multibus':
        from framework.driver_multibus import MultiBusDriver
        return MultiBusDriver()
    elif dtype == 'auto':
        import os as _os
        pdir = str((config or {}).get('profile_dir') or '')
        if pdir and _os.path.isfile(_os.path.join(pdir, 'devices.json')):
            from framework.driver_multibus import MultiBusDriver
            return MultiBusDriver()
        return ModbusRTUDriver()
    elif dtype == 'opcua':
        return OPCUADriver()
    else:
        raise DriverError(f'Unknown driver type: {driver_type}')
