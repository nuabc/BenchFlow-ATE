# -*- coding: utf-8 -*-
"""BenchFlow 通道定义与加载 — 读 channels.csv → 生成通道对象

照 标准试验台 的 .hdwr 三段式（定义/寻址/校准）合并为一张 CSV。
每个通道是一个 Channel 对象，框架通过名字查找、通过序号遍历。

设计决策：
- 通道名是"逻辑槽位"，可自由分配（照 标准试验台）
- 寄存器地址是"物理坑位"，硬件决定（照 标准试验台）
- 用"字段是否为空"区分物理量与内部量，不加类型字段（照 标准试验台）
"""
from __future__ import annotations

import csv
import io
import os
import re
import struct
from dataclasses import dataclass, field
from typing import Optional


def tolerance_ok(measured: float, nominal: float, tol_type: str, tol_value,
                 low_range: float, high_range: float) -> bool:
    """容差判定（无状态：不碰任何对象属性）。

    ★ 2026-11-10 Gemini 体检 M 抽出：原逻辑只在 `Channel.check_tolerance` 里，
      而 judge 为了用它被迫**先写回** `ch.tol_type/tol_value`（改共享对象）⇒
      同通道后一个无容差声明的参数会吃到前一步骤写进来的容差（判定用错依据），
      且 /api 读到的通道容差也被污染。无状态版本让调用方直接传参。
    """
    if not tol_type or tol_value is None:
        return True
    dev = measured - nominal
    if tol_type == 'EGU':
        return abs(dev) <= tol_value
    if tol_type == '%FS':
        return abs(dev) <= abs(high_range - low_range) * tol_value / 100
    if tol_type == '%RD':
        return abs(dev) <= abs(measured) * tol_value / 100 if measured != 0 else True
    return True


@dataclass
class Channel:
    """一个测控通道。字段分档：物理量通道全填，命令通道只填名字。"""
    # 通用（所有通道都有）
    name: str                    # 通道名，如 AI_CH0_CELL_VOLT
    channel_index: int           # 通道号 0-N
    channel_type: str            # AI / AO / VAO / DI / DO / CE / CMD
    description: str             # 人看名
    # 物理量（AI/AO 有，DI/DO/CMD 为空）
    unit: str = ''               # 工程单位
    low_range: float = 0.0
    high_range: float = 0.0
    precision: int = 0
    time_avg_ms: int = 0
    # 寻址（照 标准试验台 的 HW Config）
    slave_addr: int = 0          # Modbus 从站地址
    func_code: int = 3           # Modbus 功能码
    register_hex: str = ''       # 寄存器地址（hex 字符串如 "0x0060"）
    register_type: str = 'holding'  # holding / input / coil / discrete
    data_type: str = 'uint16'    # uint16 / int16 / float32 / bool
    #: **地址组名**（可选）—— 声明"本通道属于哪个寄存器组"，地址由档案按机型换算。
    #  ★★ 2026-10-08 新增（需求方裁定 A1：地址改为 profile 声明、框架装载时换算）。
    #  ★ 为什么需要：`channels.csv` 一份表服务 M4/M8，而两机布局**互斥**
    #    （M4 组宽 4、M8 组宽 8，且 M8 的充/放电两组**语义相反**）
    #    ⇒ 静态地址**数学上无法同时正确**（`docs/08` 的 8 处冲突即由此而来）。
    #  ★ 语义：本字段只写"组名"（与机型无关）；组的 `base`/`width`/`slave`
    #    由 `profile.machines.<机型>.address_groups` 声明。
    #    `apply_address_groups()` 装载时把 `register_hex` 算出来并**覆盖**静态值。
    #  ★ 留空 ⇒ 保持 CSV 里的静态地址（零回归：旧档案没有这一列时行为不变）。
    addr_group: str = ''
    #: **OPC UA 节点 id**（如 `ns=3;s=AI_Frequency`）—— 非 Modbus 总线的寻址方式。
    #  ★ 为什么与 `register_hex` **并列而不是复用**（标准试验台 对标时确认的模型缺口）：
    #    标准试验台 实测**不用寄存器**寻址，而是 OPC UA 节点（`ns=3;s=…`，319/349 条有值）。
    #    把 OPC 节点串塞进「寄存器地址(hex)」列是**把两种寻址方式混为一谈** ——
    #    `register_int` 会去 `int(...,16)` 一个节点串、必炸；
    #    更糟的是**校验层无法区分**（会拿 Modbus 的 `^0x[0-9A-F]+$` 去判 OPC 节点，
    #    或反过来放过真正的非法寄存器）。两种寻址各有各的校验，必须分列。
    opc_node: str = ''
    #: 该通道在**原设备软件**里的通道名（如 `AI_E620_Pump_Outlet_Pressure`）。
    #  ★ 为什么保留：本框架要求通道名符合命名契约（`AI_CH0_XXX`），
    #    而 标准试验台 的名字（`AI_Frequency` / `Pump_Outlet_Flow`）全部不合契约。
    #    改名会**丢掉设备自身的命名**，而那是现场对表、查手册的唯一线索
    #    ⇒ 改名的同时必须把原名留在一列里（可追溯性不能因为"改名"而丢）。
    legacy_name: str = ''
    scale: float = 1.0           # 原始值 → 工程值
    offset: float = 0.0
    # 数字量（DI/DO）与安全态
    inverse: bool = False
    state0_desc: str = ''
    state1_desc: str = ''
    #: 安全关断目标值（None = 默认 DO→False / AO→0.0；可在通道表「安全态」列声明）
    safe_state: Optional[float] = None
    # 校准（照 标准试验台 的 CAL Config）
    tol_type: str = ''           # EGU / %FS / %RD
    tol_value: float = 0.0
    cal_days: int = 0
    serial_num: str = ''
    model_num: str = ''
    manufacturer: str = ''
    # 设备接入 2.0（可选列；旧档案留空 ⇒ 100% 零回归）
    device_id: str = ''          # 绑定 devices.json 里的 devices[].id
    protocol_addr: str = ''      # 非 Modbus 协议寻址（如 SCPI 查询/设置命令）
    managed_by: str = ''         # 编译来源标记（如 device:psu_main）；手工通道留空

    @property
    def register_int(self) -> int:
        if not self.register_hex:
            return 0
        return int(self.register_hex, 16)

    @property
    def register_width(self) -> int:
        """该通道在 Modbus 地址空间占几个寄存器：float32 占 2 个，其余 1 个。"""
        return 2 if str(self.data_type or 'uint16').lower() == 'float32' else 1

    def decode_registers(self, values) -> float:
        """把**原始寄存器**（uint16 列表）解码为本通道的原始数值。

        ★ 2026-11-05 补齐「声明≠实现」：本类早就声明了
          `data_type`（uint16 / int16 / float32 / bool），但驱动层原先只按
          uint16 直接乘 `scale` —— 通道一旦声明 int16（如 −20 ℃、双向电流）
          或 float32（两寄存器大端 IEEE-754，电源/负载常见），读出来就是错数：
          0xFFFF 变成 65535 而不是 −1；浮点被拆成两个整数分别乘 scale。
          声明了却不实现，比不声明更危险：配置看起来"支持"，实际静默算错。

        约定：
          - uint16 : 直接取第一个寄存器；
          - int16  : 二进制补码（≥0x8000 减 65536）；
          - float32: 两个寄存器按**大端、高字在前**组合（Modbus 惯例）；
          - bool   : 非零即真。
        """
        dtype = str(self.data_type or 'uint16').lower()
        raw_values = list(values)
        if not raw_values:
            raise ValueError(f'通道 {self.name} 解码需要至少一个寄存器值')
        if dtype == 'float32':
            if len(raw_values) < 2:
                raise ValueError(f'通道 {self.name} 声明 float32，需要 2 个寄存器')
            payload = bytes((
                (int(raw_values[0]) >> 8) & 0xFF, int(raw_values[0]) & 0xFF,
                (int(raw_values[1]) >> 8) & 0xFF, int(raw_values[1]) & 0xFF,
            ))
            return struct.unpack('>f', payload)[0]
        value = int(raw_values[0])
        if dtype == 'int16':
            return value - 0x10000 if value >= 0x8000 else value
        if dtype == 'bool':
            return 1 if value else 0
        return value

    @property
    def is_physical(self) -> bool:
        """有工程量元数据的 = 物理量通道；全空的 = 内部/命令通道。"""
        return bool(self.unit)

    @property
    def is_digital(self) -> bool:
        return self.channel_type in ('DI', 'DO')

    @property
    def short_label(self) -> str:
        """**短显示名** = 描述去掉末尾的 `CH{n}`（如 `电池电压 CH0` → `电池电压`）。

        ★★ 2026-10-08（需求方口径）：界面与报告里"参数"一栏**必须显示人看名**，
          不能显示通道名（`AI_CH0_CELL_VOLT`）—— 现场看不清楚。

        ★ 口径**照抄参照端已确立的做法**（`web/index.html` P1 读数格的 `opts.short`）：
          「参照端用**短名**（电压 / 充电电流 / 放电电流 / 温度）—— P4 描述是
            "电池电压 CH0" 这类带通道后缀的全名，卡头已经写了 CH0，
            格内再重复一遍纯属噪音。★ 只做**后缀剥离**（去掉本通道的 `CH{n}`），
            **不改词、不再造词**。」
          ⇒ 本属性只剥后缀，**不把"电池电压"改成"电压"** —— 那属于改词。

        ★ 为什么放在 `Channel` 上（而不是各页面各写一遍）：
          P1 读数格 / P2 参数表 / P13 测试点表 / 报告模板**都要用同一个短名**，
          四处各写一遍正则必然漂移（本项目已多次吃过"同一个量两种说法"的亏）。
        ★ 描述为空时退回通道名（宁可显示契约名，也不显示空白）。
        """
        desc = (self.description or '').strip()
        if not desc:
            return self.name
        stripped = re.sub(r'\s*CH%d\s*$' % int(self.channel_index), '', desc,
                          flags=re.IGNORECASE).strip()
        return stripped or desc

    #: 哨兵值 —— 原始码值等于它时表示"**本次没有有效读数**"（如探头未插）。
    #  ★★ 2026-10-08 新增（需求方裁定：B 档"声明≠实现"要接上）。
    #  ★ 现场问题：温度从站 3 的**寄存器 0 是恒定哨兵 12000**，
    #    后 4 个（1–4）才是 4 路温度 —— 见
    #    `legacy-ref/reports/09-Modbus通信接口规格书-v0.2.md`：
    #      「5 个温度寄存器中**第 0 个是恒定哨兵值 12000**，后 4 个是 4 路温度」
    #  ★ 不处理的后果（**危险的假数据**）：
    #    12000 × scale(0.01) = **120.00 °C** —— 会被当成一个**真实的高温读数**
    #    参与判定与安全联锁（可能误触发过温停机，或反过来掩盖真实值）。
    #    而"这个槽位没插探头"本是**正常业务状态**，应显示 `—`。
    #  ★ 语义：与"读不到值(None)"一致 —— 都是"本次无有效读数"，
    #    由上层显示为破折号 + 斜纹，**不参与判定**。
    sentinel_raw: Optional[float] = None

    def raw_to_engineering(self, raw: float) -> Optional[float]:
        """原始码值 → 工程值。**哨兵值返回 None**（"无有效读数"）。

        ★ 返回 None 而不是某个数字：调用方（executor/UI/判定）已统一把
          None 当作"无有效值"处理（显示 `—`、不判定、不计入新鲜度）。
          若这里返回一个数字，"没插探头"就会被当成真实读数 —— 正是要避免的。
        """
        if raw is None:
            return None
        # 哨兵：原始码值**精确等于**声明值 ⇒ 本次无有效读数
        if self.sentinel_raw is not None:
            try:
                if float(raw) == float(self.sentinel_raw):
                    return None
            except (TypeError, ValueError):
                pass
        return raw * self.scale + self.offset

    def engineering_to_raw(self, eng: float) -> float:
        if self.scale == 0:
            return 0
        return (eng - self.offset) / self.scale

    def check_tolerance(self, measured: float, nominal: float) -> tuple:
        """返回 (pass: bool, deviation: float)。★ 口径在 `tolerance_ok`（无状态）。"""
        dev = measured - nominal
        ok = tolerance_ok(measured, nominal, self.tol_type, self.tol_value,
                          self.low_range, self.high_range)
        return ok, dev


#: CSV 里用于声明"属于哪个地址组"的列名（可选列）。
#  ★ 用可选列而不是新表：CSV 是**现场照设备资料逐条填**的表，
#    加一列比加一张表更不容易漏填；缺列时退回原来的静态地址（零回归）。
#  ★ 必须定义在 `load_channels` **之前**：虽然 Python 的模块级名字在调用时才解析
#    （放后面也能跑），但"用的东西先声明"能避免读者以为它是别处来的。
ADDR_GROUP_COL = '地址组'


def load_channels(csv_path: str) -> dict[str, Channel]:
    """读 channels.csv → {通道名: Channel}"""
    if not os.path.isfile(csv_path):
        raise FileNotFoundError(f'通道表不存在: {csv_path}')
    channels = {}
    with io.open(csv_path, encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        for row in reader:
            ch = Channel(
                name=row.get('通道名', '').strip(),
                channel_index=int(row.get('通道号', 0)),
                channel_type=row.get('通道类型', 'AI').strip(),
                description=row.get('描述', ''),
                unit=row.get('工程单位', ''),
                low_range=_f(row.get('量程下限')),
                high_range=_f(row.get('量程上限')),
                precision=_i(row.get('精度')),
                time_avg_ms=_i(row.get('时间平均ms')),
                slave_addr=_i(row.get('采集器从站')),
                func_code=_i(row.get('功能码'), 3),
                register_hex=row.get('寄存器地址(hex)', ''),
                register_type=row.get('寄存器类型', 'holding'),
                # 地址组（可选列）：留空 ⇒ 用上面的静态地址（零回归）
                addr_group=(row.get(ADDR_GROUP_COL) or '').strip(),
                data_type=row.get('数据类型', 'uint16'),
                opc_node=(row.get('OPC节点') or '').strip(),
                legacy_name=(row.get('原通道名') or '').strip(),
                scale=_f(row.get('缩放系数'), 1.0),
                offset=_f(row.get('缩放偏移')),
                inverse=row.get('反相', 'FALSE').upper() == 'TRUE',
                safe_state=(_f(row.get('安全态')) if (row.get('安全态') or '').strip() != '' else None),
                tol_type=row.get('容差类型', ''),
                tol_value=_f(row.get('容差值')),
                cal_days=_i(row.get('校准周期天')),
                serial_num=row.get('序列号', ''),
                model_num=row.get('仪表型号', ''),
                manufacturer=row.get('制造商', ''),
                device_id=(row.get('设备ID') or '').strip(),
                protocol_addr=(row.get('协议寻址') or '').strip(),
                managed_by=(row.get('来源标记') or '').strip(),
            )
            if ch.name:
                channels[ch.name] = ch
    return channels


# ─────────────────── 地址组：把"地址"从数据表搬到档案声明 ───────────────────
# ★★ 2026-10-08 新增（需求方裁定 A1：「地址改为 profile 声明、框架装载时换算」）。
#
# ★ 要解决的问题（`docs/08` 记录的 8 处冲突）：
#   `channels.csv` **一份表同时服务 M4 与 M8**，而这两台设备的寄存器布局**互斥**：
#     量         M4（4 宽块）        M8（8 宽块）
#     电压       0x60 + ch          0x60 + ch
#     充电电流   0x64 + ch          0x70 + ch      ← M8 的充电在**后面**
#     放电电流   0x68 + ch          0x68 + ch      ← M8 的放电在**前面**
#   （依据【确认】参照 `legacy-ref/dist/demo-multi-ch/config/machines/{M4,M8}.json`
#     的 `groups`：M4 组宽 4、M8 组宽 8；且 **M8 的 B/C 两组语义是反的**
#     —— M4: B=charge/C=discharge；M8: B=discharge/C=charge。）
#   ⇒ 一份**静态 CSV 数学上无法同时正确**。原先是"把 M4 的步长抄进表里"，
#     结果 M8 有 8 条读到别人的寄存器 —— **界面完全正常，数是错的**。
#
# ★ 解法：CSV 只声明**"这个通道属于哪一组、组内第几个"**（与机型无关），
#   各机型的**基址与组宽**由 `profile.machines.<机型>.address_groups` 声明，
#   装载时按 `机型` 换算成最终地址。
#   ⇒ 同一份 CSV 对 M4/M8 都正确；换设备只改 profile（R4）。
#
# ★ 声明格式（profile.json）：
#   "machines": { "M4": { "address_groups": {
#       "voltage":        {"slave": 2, "type": "holding", "func": 3, "base": "0x0060", "width": 4},
#       "current_charge": {"slave": 2, "type": "holding", "func": 3, "base": "0x0064", "width": 4},
#       "current_discharge": {"slave": 2, "type": "holding", "func": 3, "base": "0x0068", "width": 4},
#       "charge_cmd":     {"slave": 1, "type": "coil", "func": 5, "base": "0x0000", "width": 4},
#       "discharge_cmd":  {"slave": 1, "type": "coil", "func": 5, "base": "0x0004", "width": 4}}}}
#
# ★ 地址算式（与参照的组结构一致）：addr = base + (ch % width) + (ch // width) * width
#   · 4 宽块（M4）：ch0..3 → base+0..3；ch4..7 → 换下一块（M4 只有 4 通道，够用）
#   · 8 宽块（M8）：ch0..7 → base+0..7 —— **同一组连续 8 个**
#   ⇒ 两种布局都由**同一个算式**得出，差别只在档案里声明的 `width`。

#: CSV 里用于声明"属于哪个地址组"的列名（可选列）。
#  ★ 见文件上方 `load_channels` 的说明（常量已上移到 ADDR_GROUP_COL 处）。


def _group_addr(grp: dict, ch_index: int) -> str | None:
    """按组声明 + 通道号算出寄存器地址（hex 字符串）。算不出返回 None。"""
    try:
        base = int(str(grp.get('base')), 16)
    except (TypeError, ValueError):
        return None
    try:
        width = int(grp.get('width') or 0)
    except (TypeError, ValueError):
        width = 0
    if width <= 0:
        return None
    ci = int(ch_index)
    addr = base + (ci % width) + (ci // width) * width
    return f'0x{addr:04X}'


def apply_temperature_config(channels: dict, temp_cfg: dict) -> dict:
    """把档案的 `temperature` 段应用到温度通道：**槽位映射 + 哨兵值**。

    ★★ 2026-10-08 新增（需求方裁定 B 档："声明≠实现"要接上）。
    ★ 原先 `profile.temperature` 声明了三件事，而**代码里零引用**（实测 grep）：
        `sentinel_index: 0` / `sentinel_value: 12000` / `slot_to_channel: {1→2,2→3,3→0,4→1}`
      ⇒ 后果分两层（都危险）：
        ① **哨兵没被处理**：12000 × 0.01 = **120.00 °C** 会被当成真实高温读数
           参与判定与安全联锁（可能误触发过温停机）；
        ② **槽位映射没被应用**：物理探头与逻辑通道**对不上**
           （现场插在槽位 1 的探头，数据显示在 CH2 上）。

    ★ 依据【确认】`legacy-ref/reports/09-Modbus通信接口规格书-v0.2.md`：
      「从站 3 温度：保持寄存器 FC03 起始 **0**、共 **5** 个；
        5 个温度寄存器中**第 0 个是恒定哨兵值 12000**，后 4 个是 4 路温度」
      ⇒ 寄存器布局 = `[哨兵][槽位1][槽位2][槽位3][槽位4]`

    ★ 本函数**只做两件事**，都不改数据、不臆造：
      ① 给**从站=temp.slave** 的通道设上 `sentinel_raw = sentinel_value`
         （它们读到哨兵时 `raw_to_engineering` 返回 None → 界面 `—`）；
      ② 若声明了 `slot_to_channel`，把温度通道的**寄存器地址**按槽位重算
         （`addr = sentinel_index + 槽位号`；槽位号由通道号经映射反查）。
    ★ 零回归：档案没有 `temperature` 段 ⇒ 什么都不做（旧档案行为不变）。
    """
    out = {'applied_sentinel': [], 'remapped': [], 'notes': []}
    if not isinstance(temp_cfg, dict) or not temp_cfg:
        return out
    slave = temp_cfg.get('slave')
    sentinel = temp_cfg.get('sentinel_value')
    s_idx = temp_cfg.get('sentinel_index')
    s2c = temp_cfg.get('slot_to_channel') or {}
    s2c = {str(k): v for k, v in s2c.items()} if isinstance(s2c, dict) else {}
    # ★ 本机型**实际有几位温度探头**（`channel_count`）。
    #   ★ 为什么要它：CSV 里写着 CH0..CH7 的 `_TEMP` 通道，
    #     但 M4 只有 **4** 路温度（`channel_count: 4`）。
    #     若给 CH4–CH7 也设哨兵，它们会被当成"读到哨兵 ⇒ 无读数"，
    #     而真实情况是"**本机型没有这一路**" —— 两者含义不同，
    #     但都会显示 `—`，看起来一样；差别在于**通道号 >= channel_count 的通道
    #     根本不该被装载**（由 `_load_my_channels` 按机型筛选负责）。
    #     这里**不越权**：只对"本机型真有的那几路"设哨兵。
    try:
        _n = int(temp_cfg.get('channel_count')) if temp_cfg.get('channel_count') is not None else None
    except (TypeError, ValueError):
        _n = None

    for name, ch in channels.items():
        # 只作用于**温度从站**上的模拟量通道
        if slave is not None:
            try:
                if int(ch.slave_addr) != int(slave):
                    continue
            except (TypeError, ValueError):
                continue
        elif '_TEMP' not in name:
            continue
        if ch.is_digital:
            continue
        # ★ 本机型没有的通道（通道号 >= channel_count）**不设哨兵、不改地址** ——
        #   它们本来就不该被装载；在这里动它们等于替筛选层做决定。
        if _n is not None:
            try:
                if int(ch.channel_index) >= _n:
                    out['notes'].append(
                        f'{name}: 通道 {ch.channel_index} ≥ 本机型温度路数 {_n}，跳过')
                    continue
            except (TypeError, ValueError):
                pass

        # ① 哨兵
        if sentinel is not None:
            try:
                ch.sentinel_raw = float(sentinel)
                out['applied_sentinel'].append(name)
            except (TypeError, ValueError):
                out['notes'].append(f'{name}: sentinel_value 非数值，未应用')

        # ② 槽位映射 → 重算寄存器地址
        #    `slot_to_channel` 是 {槽位: 逻辑通道}，所以这里要**反查**：
        #    给定逻辑通道号，找它对应的槽位号。
        if s2c and s_idx is not None:
            try:
                ci = int(ch.channel_index)
                slot = None
                for k, v in s2c.items():
                    if int(v) == ci:
                        slot = int(k)
                        break
                if slot is None:
                    out['notes'].append(f'{name}: 通道 {ci} 不在 slot_to_channel 的值里，地址未改')
                    continue
                ch.register_hex = f'0x{(int(s_idx) + slot):04X}'
                out['remapped'].append(f'{name}->槽位{slot}')
            except (TypeError, ValueError):
                out['notes'].append(f'{name}: slot_to_channel/sentinel_index 非法，地址未改')
    return out


def apply_address_groups(channels: dict, groups: dict, machine_id: str = '') -> dict:
    """把档案声明的**地址组**换算成每个通道的最终地址。返回统计信息。

    ★ 只对 CSV 里写了 `地址组` 的通道生效 —— 没写的通道**原样不动**
      （零回归：旧档案没有这一列，行为与从前完全一致）。
    ★ 换算后会**清掉 CSV 里的静态地址**，避免"两处地址并存、以谁为准"的歧义
      （需求方裁定 A1-3：三处声明**以 profile 为准**）。
    ★ 失败不静默：组名未声明 / 算式算不出 ⇒ 记进 `unresolved` 并由调用方报出。
    """
    groups = groups or {}
    applied, unresolved = [], []
    for name, ch in channels.items():
        gname = str(getattr(ch, 'addr_group', '') or '').strip()
        if not gname:
            continue                      # 未声明组 ⇒ 保持 CSV 里的静态地址
        grp = groups.get(gname)
        if not isinstance(grp, dict):
            unresolved.append(f'{name}(组 {gname!r} 未在档案里声明)')
            continue
        addr = _group_addr(grp, ch.channel_index)
        if addr is None:
            unresolved.append(f'{name}(组 {gname!r} 的 base/width 不合法)')
            continue
        # ★ 覆盖静态地址：档案是唯一权威（A1-3）
        ch.register_hex = addr
        if grp.get('slave') is not None:
            try:
                ch.slave_addr = int(grp['slave'])
            except (TypeError, ValueError):
                unresolved.append(f'{name}(组 {gname!r} 的 slave 非法)')
        if grp.get('type'):
            ch.register_type = str(grp['type'])
        if grp.get('func') is not None:
            try:
                ch.func_code = int(grp['func'])
            except (TypeError, ValueError):
                pass
        if grp.get('scale') is not None:
            try:
                ch.scale = float(grp['scale'])
            except (TypeError, ValueError):
                pass
        applied.append(name)
    return {'machine': machine_id, 'applied': applied,
            'groups_used': sorted({str(getattr(channels[n], 'addr_group', ''))
                                   for n in applied}),
            'unresolved': unresolved}


def _machine_max_ch(machine_id: str, default: int = 4) -> int:
    """机型号 → 通道数上限。**只认 `M<数字>` 形态**，其余一律退回默认值。

    ★★ 2026-10-08 修（接「载入→校验→应用」时，被自己的测试档案 MB 撞出来的真实缺陷）。
    ★ 原实现：`int(machine_id[1:]) if machine_id.startswith('M') else 4`
      ⇒ 只要以 `M` 开头就无条件 `int()` 后面那串。
      ⇒ 机型号是 `MB` / `MX` / 单个 `M` 时**抛 ValueError**：
         `invalid literal for int() with base 10: 'B'`。
    ★ 为什么这是真缺陷而不是"我的测试起名不对"：
      `create_profile` 的校验用 `MACHINE_ID_RE`（允许 `M8`、也允许 `MB`、`MX`）
      ⇒ **系统接受了一个自己后面加载不了的机型号**，
        而且崩在 `load_channels_for_machine` 里，**不是建档时拦下**。
        现场表现是"档案建好了、一启动就报一个看不懂的 int 错误"。
      （`标准试验台` 之所以没暴露，只是因为它不以 `M` 开头、恰好走了 else 分支。）
    ★ 修法：能解析成 `M<数字>` 才用数字，否则退回 `default`。
      为什么不直接报错：本函数是**筛选**通道的辅助函数，
      而"机型号怎么解释"的正解已经由 `_load_my_channels`（按工位声明）承担
      （标准试验台 那条路径根本不看机型号）；这里报错反而会把正常档案打死。
      真正该拦的是**建档时的机型号合法性**，那在 profile_tools 里做。
    """
    try:
        if machine_id and len(machine_id) > 1 and machine_id[0] == 'M':
            tail = machine_id[1:]
            if tail.isdigit():
                n = int(tail)
                if n > 0:
                    return n
    except Exception:                                         # noqa: BLE001
        pass
    return default


def load_channels_for_machine(csv_path: str, machine_id: str) -> dict[str, Channel]:
    """读通道表并按通道号筛选（M4 只取 CH0-3，M8 取 CH0-7）。

    ★ 机型号解析见 `_machine_max_ch`（非 `M<数字>` 形态退回默认 4，不再抛异常）。
    """
    all_ch = load_channels(csv_path)
    max_ch = _machine_max_ch(machine_id)
    return {n: c for n, c in all_ch.items()
            if c.channel_index < max_ch or c.channel_type in ('CMD', 'CE')}


def _f(val, default=0.0):
    try:
        return float(val) if val else default
    except (ValueError, TypeError):
        return default


def _i(val, default=0):
    try:
        return int(float(val)) if val else default
    except (ValueError, TypeError):
        return default
