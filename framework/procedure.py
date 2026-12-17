# -*- coding: utf-8 -*-
"""BenchFlow 工序引擎 — 数据驱动状态机（照 标准试验台 的 Point Exe 模式）

设计原则（从 标准试验台 的 procedure.py 提炼）：
- 本模块只做纯逻辑：输入状态 → 输出动作，不碰数据库/IPC/UI
- 四种动作：stay（继续等）/ next（进下一步）/ done（工序结束）/ abort（异常中止）
- 四种结束条件：ALWAYS / MANUAL_NEXT / TERMINATE_OR_TIMEOUT / VOLTAGE_STOP_OR_TIMEOUT
- 两种模式：AUTO（自动完整）/ STEP（单步人工）
- 每步带 Msg（操作员指令），前缀 [ OPERATOR ] / [ ATS ] 标注执行者
- ★ 2026-11-08 WP6（照 标准试验台 Agenda 表 12 Branching）：测试点可声明
  判定后的**跳转分支** `on_pass_jump` / `on_fail_jump`（默认 None = 不跳转，
  与旧档案行为逐字节一致）。跳转**向前/向后**均可；单工序累计跳转超过
  `JUMP_LIMIT` 次 ⇒ 返回错误信息（由 executor 转 ERROR，防无限循环）。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Optional


# --- 常量（照 标准试验台） ---
UNTIL_KINDS = ('ALWAYS', 'MANUAL_NEXT', 'TERMINATE_OR_TIMEOUT', 'VOLTAGE_STOP_OR_TIMEOUT')
MODE_AUTO = 'AUTO'
MODE_STEP = 'STEP'
ACT_STAY = 'stay'
ACT_NEXT = 'next'
ACT_DONE = 'done'
ACT_ABORT = 'abort'

# --- ★ 2026-11-08 WP6：跳转分支 ---
#: 单工序**累计跳转次数上限**（含向后跳）。超过 ⇒ `apply_jump` 返回错误信息，
#: executor 把工位打成 ERROR。
# ★ 为什么必须有这个上限：Branching 是 标准试验台 的真实能力（段落级 pass/fail
#   跳转到目标测试点），但跳转目标可以是**已执行过的步**（向后跳）⇒
#   两个互相跳的测试点（A pass→B、B pass→A）在没有上限时会**无限循环**：
#   工序永远跑不完、判定台账无限增长、操作员看不出来"为什么不停"。
#   ★ 64 的量级依据【推断】：一次正常试验的段落往返不该超过十几次；
#   64 已远超任何合理流程，又能把"病态循环"在**分钟级**内拦下
#   （每跳至少一拍 = sample_interval_s）。上限是**防呆**，不是流程能力。
JUMP_LIMIT = 64


@dataclass
class ParamSpec:
    """一个测试参数的限值定义（照 标准试验台 的 TestParameter）"""
    param_link: str          # 引用 ParameterLinks 的 key
    nominal: Optional[float] = None
    low_lim: Optional[float] = None
    high_lim: Optional[float] = None
    display: bool = True
    report: bool = True
    #: ★★ 要求"已稳定多少秒"（照 标准试验台 `TestPoint.TestPointStab`）。
    #  ★ 名称里的 `_s` 是**秒**，不是容差 —— 这是本轮照 标准试验台 原始数据修正的重点：
    #    标准试验台 的 `TestPointStab` 在 13 个程序 2937 个测试点上只取
    #    `{1,2,3,5,10,15,30,60,120}` 全是**整数秒**，而容差是小数
    #    （`SystemConfig.ini [Cal]` 的 `AIStabilityDef=0.002` / `TCStabilityDef=0.25` /
    #      `VIStabilityDef=1` / `CIStabilityDef=0.5`）⇒ **两者量纲不同，不可混用**。
    #    原实现把它当容差用（`极差 > stability_s`）⇒ "已稳定 30 秒"从未生效过。
    stability_s: float = 0
    #: 稳定判据的容差覆盖（照 标准试验台 `TestParameter.Stability`）。
    #  ★ 实测该字段在 标准试验台 的 76961 行里**只有 -1/空/0.00 三种值** ⇒ 现场基本不用；
    #    本框架留这个口子只为"某个量需要单独放宽/收紧稳定判据"时能表达。
    #    留空（None）⇒ 走 `thresholds.json` 的按物理量类型默认，再退到通道自身容差。
    stability_tol: Optional[float] = None


@dataclass
class TestPoint:
    """一个测试点（照 标准试验台 的 TestPoint）"""
    tp_id: str               # 如 "6.A-1"
    order: int = 0
    duration_s: float = 0
    pause: bool = False
    max_time_s: float = -1   # -1 = 无限制
    stability_s: float = 0
    msg: str = ''            # 操作员/程序指令
    txt: str = ''
    # ★★ 2026-10-08（第十八轮）**删除 `auto_save` 字段** —— 它是**幻影字段**。
    #   ★ 依据【确认】原始数据：直读 标准试验台 的 13 个 `Agenda\*.mdb`，
    #     `TestPoint` 表列恒为
    #     `IDTestPoint, LinkPara, OrderNum, TestPointID, HelpPage, TestPointName,
    #      TestPointDur, TestPointStab, Pause, Msg, Txt, TPModifiedDate,
    #      TPModifiedUser, MaxTime` —— **13 份表头完全一致，没有任何一份含 `AutoSave`**。
    #   ★ 来源：本框架的 `auto_save` 来自**文档误记** ——
    #     `20-系统画像.md` / `21-分层模型与层间闭环.md` / `04-测控软件骨架` 都把
    #     真实列 `TestPointStab` 写成了 `AutoSave`；而 `14-L5测试定义层.md` §4.3
    #     给的是**正确**列名（与 mdb 一致）⇒ 源文档之间自相矛盾，以**原始数据**为准。
    #   ★ 为什么必须删而不是留着：本工程反复修的就是"声明≠实现" ——
    #     一个 标准试验台 没有、本框架也**从不读取**的字段留在数据模型里，
    #     下一个人（或下一轮的我）会以为"工序里写了 auto_save 就会自动保存"，
    #     照它去写逻辑，等于在**一个不存在的概念**上盖房子。
    #     解析器对该键保持**静默容忍**（不读即忽略），旧档案不会因此报错。
    #: 结束条件：ALWAYS / MANUAL_NEXT / TERMINATE_OR_TIMEOUT / VOLTAGE_STOP_OR_TIMEOUT。
    #  ★★ 真实缺陷（2026-10-08 实测抓到）：`tick()` 里有 5 处读 `tp.until`，
    #    但**本 dataclass 从来没有这个字段** ⇒ 任何**有时长**的步骤一执行就
    #    `AttributeError: 'TestPoint' object has no attribute 'until'`。
    #    ★ 为什么之前没暴露：标准充电（工序0）的第一步是 `pause` 人工确认步，
    #      `tick()` 在 `if tp.pause` 就返回了，走不到读 `until` 的那几行。
    #      一旦点「下一步」进入 CHARGE（duration_s=57600），立刻炸；
    #      而"替代容量测试"（工序1）第一步就是有时长的 INIT_REST ⇒ **开工即 ERROR**。
    #    ⇒ 这是"代码声明了、数据模型没承接"的又一例（同 LoopBank.update_all 的形态）。
    #    ★ 兜底值取 `ALWAYS`：语义是"到时长就走"，这是**唯一不需要额外输入**的
    #      结束条件 —— 旧档案全都没写 `until`，取它才能让既有工序按"按时长跑完"工作。
    #      取 MANUAL_NEXT 会让每步都停住等人工；取 VOLTAGE_STOP_* 会在没有终止电压时
    #      永远不结束。两害相权，ALWAYS 最符合"时长已经给了就该按时长走"的直觉。
    until: str = 'ALWAYS'
    #: `VOLTAGE_STOP_OR_TIMEOUT` 的**方向**：`up`（充电等电压升到截止）/ `down`（放电等降到截止）。
    #  ★★ 2026-10-08 修（Gemini 扫描 + 验真）：新增该字段，**空 = 未声明**。
    #    ★ 原缺陷：方向存在**引擎级**的 `_stop_direction` 上，而
    #      `set_stop_voltage()` 的两处调用（`load_procedure` / `set_battery_stop_voltage`）
    #      **从不传 direction** ⇒ 它**恒为 `'down'`**。
    #      于是充电步若配了 `VOLTAGE_STOP_OR_TIMEOUT`：开局电压本就低于终止电压 ⇒
    #      `voltage <= stop_voltage` **立刻成立** ⇒ **这一步被瞬间跳过**（静默）。
    #    ★ 为什么方向必须**按步**声明而不是引擎级：同一个工序里充电步要 `up`、
    #      放电步要 `down` —— 一个引擎级的值**必然有一个方向是错的**。
    #    ★ 未声明时**不猜**：退回"只按超时走"（`should_advance` 只由
    #      `elapsed >= duration_s` 决定）—— 这是 **fail-safe** 方向：
    #      步骤会按它声明的时长跑完，而不是被瞬间跳过。
    stop_direction: str = ''
    #: ★★ 2026-11-08（C4，lead 裁定）：MANUAL 步的**声明式物理前态**。
    #   场景：换真包/拆模拟器这类"操作员物理动作"之后、自动 ack 推进之前，
    #   台架该处于什么**物理**状态 —— 由工序数据声明（键是物理量名，如
    #   `psu2_on` / `load_batt_on` / `main_loop`），不是"下一步灯该亮哪个"。
    #   ★ 消费方：executor 的 `--sim-auto-ack` 在暂停步自动 ack 时把该 dict
    #     交给 `driver.sim_model.apply_precondition()`（白名单校验在模型侧，
    #     未知键直接报错）。无开关 / 无 sim_model / 未声明 ⇒ 完全不生效。
    #   ★ 键名纪律：只允许**物理量**（台架电源/继电器/负载设点），禁止灯态、
    #     通道名、步名 —— 声明式前态与 per-tp 特判的边界就在这里。
    sim_precondition: dict = field(default_factory=dict)
    #: ★★ 2026-11-08 WP6（照 标准试验台 Agenda 表 12 Branching 的 PassTP/FailTP）：
    #   本测试点**判 PASS 之后**的跳转。可选 dict：
    #     {'tp_id': '2-1', 'message': '可选的界面消息'}
    #   解析后形态固定为 `{'tp_id': str, 'message': str}`（message 无则为空串）。
    #   ★ 默认 None = 不跳转 —— **缺键零变化**（旧档案/标准试验台 导入程序全部无此键，
    #     行为与纯线性推进逐字节一致）。
    #   ★ 消费时机：executor 在**本步判定出 PASS 的那一拍**调用
    #     `ProcedureEngine.apply_jump(tp, 'pass', now)`；目标定位规则与
    #     累计上限见 `apply_jump` 的说明。
    on_pass_jump: Optional[dict] = None
    #: 判 FAIL 之后的跳转（字段语义与 on_pass_jump 相同，对应 Branching.FailTP）。
    on_fail_jump: Optional[dict] = None
    params: list[ParamSpec] = field(default_factory=list)


@dataclass
class Paragraph:
    """一个段落（照 标准试验台 的 Paragraph）"""
    para_num: str            # 如 "6.A"
    para_name: str
    order: int = 0
    help_file: str = ''
    help_page: int = 0
    special_calc: Optional[str] = None
    test_points: list[TestPoint] = field(default_factory=list)


@dataclass
class Procedure:
    """一个完整工序（照 标准试验台 的 Agenda + Schedule）"""
    procedure_id: str
    equipment: str
    mode: str = MODE_AUTO
    description: str = ''
    doc_number: str = ''
    doc_rev: str = ''
    parameter_links: dict = field(default_factory=dict)
    paragraphs: list[Paragraph] = field(default_factory=list)

    @property
    def all_test_points(self) -> list[tuple[Paragraph, TestPoint]]:
        result = []
        for para in sorted(self.paragraphs, key=lambda p: p.order):
            for tp in sorted(para.test_points, key=lambda t: t.order):
                result.append((para, tp))
        return result

    @property
    def total_steps(self) -> int:
        return len(self.all_test_points)


class ProcedureEngine:
    """工序状态机：管理当前步骤、判定何时进下一步。

    照 标准试验台 的设计：本类只做纯逻辑判定。
    输入：当前时间、步骤已用时、实时测量值
    输出：动作（stay/next/done/abort）
    """

    def __init__(self, procedure: Procedure):
        self.procedure = procedure
        self.steps = procedure.all_test_points
        self.current_idx = 0
        self.step_start_time: Optional[float] = None
        self.finished = False
        self._stop_voltage: Optional[float] = None
        self._paused = False
        # ---- ★ 2026-11-08 WP6：跳转分支（Branching）的运行态 ----
        #: 本工序**累计已发生的跳转次数**（防无限循环，上限 JUMP_LIMIT）。
        #: ★ 计数在"整次运行"生命周期内：`start()` 会清零（重跑同一工序不累加旧次数）。
        self.jump_count = 0
        #: 跳转轨迹（报告/审计用）：每条
        #:   {'from': '3:CHARGE-1', 'to': '1:REST-2', 'kind': 'pass'|'fail',
        #:    'message': str, 't': float}
        #: 只增不删（一次运行内），executor 的 get_status 原样透出。
        self.jump_trace: list = []
        #: 跳转事件消息的显示位（非空 ⇒ `current_msg` 返回它，直到下一次推进/重开）。
        #: ★ 为什么放引擎而不是 executor：消息显示走的既有 msg 通道就是
        #:   `executor.current_msg ← engine.current_msg`；在这里覆盖，
        #:   UI 侧零改动。
        self._msg_override: Optional[str] = None

    @property
    def current_paragraph(self) -> Optional[Paragraph]:
        if self.current_idx < len(self.steps):
            return self.steps[self.current_idx][0]
        return None

    @property
    def current_test_point(self) -> Optional[TestPoint]:
        if self.current_idx < len(self.steps):
            return self.steps[self.current_idx][1]
        return None

    @property
    def current_msg(self) -> str:
        # ★ WP6：跳转消息优先 —— 跳转发生的那一拍起，界面先显示跳转事件消息
        #   （"从 X 跳到 Y"），下一次推进（advance/start）时清除，恢复显示
        #   各步自己的 msg。未发生跳转时该覆盖恒为 None ⇒ 行为与原先一致。
        if self._msg_override:
            return self._msg_override
        tp = self.current_test_point
        return tp.msg if tp else ''

    @property
    def progress(self) -> tuple:
        return (self.current_idx + 1, len(self.steps))

    @property
    def step_key(self) -> str:
        """本步的**唯一键**（给抓取值 / 逐轮台账当字典键用）。

        ★★ 2026-10-08 新增（导入 标准试验台 真实程序时发现的**框架级**问题）：
          **`TestPointID` 不唯一**。实测 标准试验台 的 PROC-001 程序：
          **340 个测试点只有 246 个唯一 ID** ——
            · 跨段落重复：每个段落都有自己的 `SETUP-1/2/3`、`END-1/2/3`、`RAMP-1/2`；
            · **段落内部**也重复：5 个段落里有同 ID 出现两次（如 `4.C.1-ATS-9`）。
          ⇒ 框架原先**按 `tp.tp_id` 存抓取值**（`self._captures[tp.tp_id]`）就会**撞键**：
            后一个同名步骤会读到前一个的抓取值 ⇒ 表现为
            「**这一步明明没抓过，P13 却显示已抓取并带着上一步的数**」，
            而且 `_auto_capture` 会因 `existing` 非空而**不再自动抓取**（静默）。
          ★ 为什么改框架而不是"导入时把 ID 改成唯一"：
            `TestPointID` 是**外部系统的标识**（现场要对 CMM 手册与 标准试验台 界面逐条对号），
            改它等于**为了框架的方便去改源数据的身份**；而"外部 id 可能重复"这件事，
            **框架本来就该容得下**（同 `docs/09` K3 的思路）。
          ★ 键取「**执行序号 : tp_id**」：序号在展开后的步骤序列里天然唯一，
            带上 tp_id 只为**日志可读**（一眼看出是哪一步）。
        """
        tp = self.current_test_point
        return f'{self.current_idx}:{tp.tp_id}' if tp else ''

    @property
    def is_paused(self) -> bool:
        return self._paused

    def start(self, now: float):
        self.current_idx = 0
        self.step_start_time = now
        self.finished = False
        # ★ WP6：重跑同一工序 ⇒ 跳转计数/轨迹/消息覆盖全部清零（新的一次运行）。
        self.jump_count = 0
        self.jump_trace = []
        self._msg_override = None

    def _find_tp_index(self, tp_id: str) -> Optional[int]:
        """定位目标 tp_id 在**执行序列**里的索引。

        ★ 定位规则（**文档化的确定语义**）：取执行序列中**第一个** tp_id 相等
          的步骤。
          ★ 为什么是"第一个"而不是"最近的一个"或"报错"：
            `TestPointID` 在 标准试验台 真实数据里**不唯一**（340 点 / 246 唯一，
            见 `step_key` 的说明）⇒ 同一个 tp_id 可能对应多个步骤。
            "第一个"是**唯一不依赖运行时位置、可预测、可复现**的确定性规则
            （"最近的一个"会因执行路径不同而跳向不同的步，同一份档案跑两次
            结果不一致，比歧义更糟）。
            ★ 需要指向**特定**重名步的档案，应把 tp_id 改成唯一（通用台架 自家
            工序如 `1-1/2-1` 本来就唯一，不受影响）。
        """
        for i, (_para, tp) in enumerate(self.steps):
            if tp.tp_id == tp_id:
                return i
        return None

    def apply_jump(self, tp, kind: str, now: float) -> Optional[dict]:
        """判定后跳转（照 标准试验台 Branching 的 PassTP/FailTP）。

        Args:
            tp: **刚判完的那个**测试点对象（调用方必须传入，理由同
                executor._judge_current_step 的 `tp` 形参 —— tick 可能已推进，
                再读 current_test_point 会拿到新步）。
            kind: 'pass' | 'fail'（由调用方从判定结论映射）。
            now: 当前时间戳（跳转后新步的计时起点）。

        Returns:
            None          —— 未声明该类跳转 / 工序已结束 ⇒ 调用方按原线性逻辑走；
            {'error': str} —— 跳转**被拒绝**（目标不存在 / 超过 JUMP_LIMIT）⇒
                              调用方应把工位打成 ERROR（带 error 文本留证）；
            {'to_idx', 'to_tp', 'kind', 'message'} —— 跳转**已生效**
              （current_idx 已移动、step_start_time 已重置、轨迹已记录）。
              `message` 非空时已设置 `_msg_override`（界面显示跳转消息）。

        ★ 语义要点：
          - 向前/向后均可（目标在当前位置之前或之后都跳）；
          - 跳转到**自己**也允许（纯自环由 JUMP_LIMIT 在 64 跳内拦截转 ERROR）；
          - 跳转后 `step_start_time = now` ⇒ 目标步的 duration_s/stability_s
            **重新计时**（跳回重测的步按全新一步跑，而不是"接着数"）；
          - `finished=True` 时不跳转（工序已完成，不允许被一个迟到的跳转复活）。
        """
        if self.finished or tp is None:
            return None
        spec = tp.on_pass_jump if kind == 'pass' else tp.on_fail_jump
        if not spec:
            return None
        target = str(spec.get('tp_id') or '')
        idx = self._find_tp_index(target)
        if idx is None:
            # ★ fail-closed：目标步不存在 ⇒ **明确报错**而不是静默不跳
            #   （静默不跳 = "声明了但没生效"，正是本工程反复修的那类缺陷）。
            #   JSON 档案没有编译期检查，运行时在这里兜住。
            return {'error': (f'跳转目标测试点不存在：{target!r}'
                              f'（测试点 {tp.tp_id} 的 {kind} 跳转）')}
        if self.jump_count >= JUMP_LIMIT:
            # ★ 防无限循环：计数达到上限后**拒绝下一次**跳转 ⇒ 由上层转 ERROR。
            return {'error': (f'跳转次数超过上限 {JUMP_LIMIT}（疑似跳转循环），'
                              f'已中止（测试点 {tp.tp_id} 的 {kind} 跳转 → {target}）')}
        # ---- 记录轨迹（先记后跳：即使后续异常，轨迹也已留证）----
        _cur = self.current_test_point
        self.jump_trace.append({
            'from': f'{self.current_idx}:{_cur.tp_id}' if _cur else '?',
            'to': f'{idx}:{target}',
            'kind': kind,
            'message': str(spec.get('message') or ''),
            't': now,
        })
        self.jump_count += 1
        # ---- 执行跳转 ----
        self.current_idx = idx
        self.step_start_time = now
        # ★ 跳转目标若是 MANUAL 暂停步：`_paused` 必须在跳转前清掉，
        #   否则上一拍遗留的暂停标志会让目标步**还没进入就停住**（错停一拍）。
        self._paused = False
        if spec.get('message'):
            self._msg_override = str(spec['message'])
        return {'to_idx': idx, 'to_tp': target, 'kind': kind,
                'message': str(spec.get('message') or '')}

    def tick(self, now: float, voltage: Optional[float] = None,
             terminate: bool = False) -> str:
        """每拍调用一次。返回动作。

        Args:
            now: 当前时间戳（秒）
            voltage: 当前电压（用于 VOLTAGE_STOP_OR_TIMEOUT 判定）
            terminate: 外部判定器（如 ΔU）是否已触发终止
        """
        if self.finished:
            return ACT_DONE

        tp = self.current_test_point
        if tp is None:
            self.finished = True
            return ACT_DONE

        elapsed = now - self.step_start_time if self.step_start_time is not None else 0

        # 超过最长时限 → abort（安全）
        if tp.max_time_s > 0 and elapsed > tp.max_time_s:
            return ACT_ABORT

        # 判定是否该进下一步
        should_advance = False

        if tp.pause:
            # 人工确认步骤：标记为暂停，等外部调用 advance()
            self._paused = True
            return ACT_STAY

        if tp.duration_s <= 0:
            # 瞬时步骤：立即完成
            should_advance = True
        else:
            # 有时长的步骤：按 until 条件判定
            if tp.stability_s > 0 and elapsed < tp.stability_s:
                # 还没稳定，继续等
                pass
            elif tp.until == 'ALWAYS':
                should_advance = elapsed >= tp.duration_s
            elif tp.until == 'MANUAL_NEXT':
                pass  # 等人工
            elif tp.until == 'TERMINATE_OR_TIMEOUT':
                should_advance = terminate or elapsed >= tp.duration_s
            elif tp.until == 'VOLTAGE_STOP_OR_TIMEOUT':
                # 方向感知：充电时等电压升到截止，放电时等电压降到截止
                # ★★ 2026-10-08 修（Gemini 扫描 + 验真）：方向**按步取**（`tp.stop_direction`），
                #   未声明时**不猜** —— 原实现恒取引擎级 `_stop_direction`（永远是 'down'）⇒
                #   充电步一开局电压就低于终止电压 ⇒ **这一步被瞬间跳过**（静默）。
                if voltage is not None and self._stop_voltage is not None:
                    _d = (getattr(tp, 'stop_direction', '') or '').strip().lower()
                    if _d == 'down':
                        should_advance = voltage <= self._stop_voltage
                    elif _d == 'up':
                        should_advance = voltage >= self._stop_voltage
                    # else: 未声明方向 ⇒ **不提前跳过**，只按超时走（fail-safe）
                should_advance = should_advance or elapsed >= tp.duration_s

        if should_advance:
            if self.procedure.mode == MODE_STEP:
                # 单步模式：每步满足完成条件后先暂停，待操作员确认推进
                self._paused = True
                return ACT_STAY
            return self.advance(now)

        return ACT_STAY

    def advance(self, now: float) -> str:
        """人工推进到下一步（或自动调用）。"""
        self.current_idx += 1
        self.step_start_time = now
        # ★ WP6：推进即清除跳转消息覆盖 —— 新步恢复显示自己的 msg。
        self._msg_override = None
        if self.current_idx >= len(self.steps):
            self.finished = True
            return ACT_DONE
        return ACT_NEXT

    def goto_index(self, idx: int, now: float, kind: str = 'manual',
                   message: str = '') -> Optional[dict]:
        """手动跳转到**显式下标**指定的步（P2 操作员选步后点「下一步」触发）。

        与 `apply_jump`（pass/fail 分支）共用同一套轨迹/计时重置机制，
        差别只在目标定位：这里是调用方直接给下标，而不是 tp_id 声明。

        Returns:
            None        —— 工序已结束 / 目标就是当前步（无操作）⇒ 调用方如实回报；
            {'error': str} —— 下标越界 ⇒ 调用方把工位报错/提示；
            {'to_idx', 'to_tp', 'kind', 'message'} —— 跳转已生效
              （current_idx 已移动、step_start_time 已重置、轨迹已记录、
              暂停态已清，目标步从 0 开始重新计时）。

        ★ 语义要点：
          - 向前/向后均可（重测上一步、跳到某一步都是合法场景）；
          - **不计** `JUMP_LIMIT`：那个上限防的是**自动** pass/fail 分支死循环；
            这里是人在环——操作员想重测 64 次是合法操作，不能拦。
            （轨迹照常记 `kind='manual'`，审计可区分。）
          - 跳转后 `step_start_time = now` ⇒ 目标步的 duration_s/stability_s
            **重新计时**（与 apply_jump 同口径：跳回去是"全新跑一遍"，不是"接着数"）。
        """
        if self.finished:
            return None
        if not (0 <= idx < len(self.steps)):
            return {'error': f'目标步下标越界：{idx}（本工序共 {len(self.steps)} 步）'}
        if idx == self.current_idx:
            return None  # 跳到当前步 = 无操作，不记轨迹（轨迹是给"真的动了"留证的）
        _cur = self.current_test_point
        self.jump_trace.append({
            'from': f'{self.current_idx}:{_cur.tp_id}' if _cur else '?',
            'to': f'{idx}:{self.steps[idx][1].tp_id}',
            'kind': kind,
            'message': message,
            't': now,
        })
        self.current_idx = idx
        self.step_start_time = now
        # 目标步若自己是暂停步，下一拍 tick 会自己置 _paused；这里先清掉
        # "从旧步带来的暂停态"，让目标步的 until/pause 说了算（全新一步）。
        self._paused = False
        if message:
            self._msg_override = message
        return {'to_idx': idx, 'to_tp': self.steps[idx][1],
                'kind': kind, 'message': message}

    def set_stop_voltage(self, v: float, direction: str = ''):
        """设置终止电压。`direction` 空 = 未声明 ⇒ 判据只看**按步声明**的
        `tp.stop_direction`；两处都没有 ⇒ 不按电压提前结束（只按超时）。

        ★ 默认值由 `'down'` 改为 `''`：原默认值让"没声明方向"被**静默当成放电**，
          充电步因此被瞬间跳过（见 `TestPoint.stop_direction` 的说明）。
        """
        self._stop_voltage = v
        self._stop_direction = direction


def _yaml_sibling(json_path: str) -> Optional[str]:
    """同目录同名 stem 的 .yaml/.yml 工步表源文件（二期，docs/13 §6）；无则 None。"""
    stem = os.path.splitext(json_path)[0]
    for ext in ('.yaml', '.yml'):
        cand = stem + ext
        if os.path.isfile(cand):
            return cand
    return None


def _load_procedure_data(json_path: str):
    """读工序数据（list/dict）。

    ★ 2026-11-08 二期**唯一装载路径接线点**（docs/13-测试工步表-格式与加载器 §6）：
      - 路径本身是 .yaml/.yml            → 经 procedure_yaml 编译（fail-closed）；
      - .json 旁存在同名 .yaml/.yml 源文件 → 先编译 YAML、用编译产物
        （fail-closed：编译失败即拒绝加载，**不回退旧 JSON** —— 规格 §5-7）；
      - 纯 .json（无对应 YAML）           → 照旧直读 JSON，纯 JSON 档案行为零变化。
    延迟 import：无 YAML 的装载路径不触碰 procedure_yaml（零开销）。
    """
    ypath = json_path if json_path.lower().endswith(('.yaml', '.yml')) else _yaml_sibling(json_path)
    if ypath is not None:
        from framework.procedure_yaml import compile_procedure_file
        profile_dir = os.path.dirname(os.path.dirname(os.path.abspath(json_path)))
        return compile_procedure_file(ypath, profile_dir)
    with open(json_path, encoding='utf-8') as f:
        return json.load(f)


def load_procedure(json_path: str, index: int = 0) -> Procedure:
    """从文件加载工序。支持单条或数组（取第 index 条）。
    ★ 二期：.yaml 源文件先编译（docs/13 §6），纯 JSON 行为不变。"""
    data = _load_procedure_data(json_path)
    if isinstance(data, list):
        if index >= len(data):
            raise IndexError(f'Procedure index {index} >= {len(data)} in {json_path}')
        data = data[index]
    return _parse_procedure(data)


def load_procedures(json_path: str) -> list[Procedure]:
    """加载全部工序（数组文件 / 单条 / .yaml 源文件）。"""
    data = _load_procedure_data(json_path)
    if isinstance(data, dict):
        data = [data]
    return [_parse_procedure(d) for d in data]


def _parse_procedure(data: dict) -> Procedure:

    meta = data.get('meta', {})
    proc = Procedure(
        procedure_id=meta.get('procedure_id', ''),
        equipment=meta.get('equipment', ''),
        mode=data.get('mode', MODE_AUTO),
        description=meta.get('description', ''),
        doc_number=meta.get('doc_number', ''),
        doc_rev=meta.get('doc_rev', ''),
        parameter_links=data.get('parameter_links', {}),
    )

    for pdata in data.get('paragraphs', []):
        para = Paragraph(
            para_num=pdata.get('para_num', ''),
            para_name=pdata.get('para_name', ''),
            order=pdata.get('order', 0),
            help_file=pdata.get('help_file', ''),
            help_page=pdata.get('help_page', 0),
            special_calc=pdata.get('special_calc'),
        )
        for tpdata in pdata.get('test_points', []):
            tp = TestPoint(
                tp_id=tpdata.get('tp_id', ''),
                order=tpdata.get('order', 0),
                duration_s=float(tpdata.get('duration_s', 0)),
                pause=tpdata.get('pause', False),
                max_time_s=float(tpdata.get('max_time_s', -1)),
                stability_s=float(tpdata.get('stability_s', 0)),
                msg=tpdata.get('msg', ''),
                txt=tpdata.get('txt', ''),
                # ★ `auto_save` **不再读**（幻影字段，见 dataclass 处的说明）。
                #   旧档案里若还留着这个键，会被静默忽略 —— 不报错、也不生效。
                # ★ 从 JSON 读 `until`（缺省 ALWAYS，与 dataclass 默认一致）。
                #   必须**显式读**：只给 dataclass 默认值的话，
                #   档案一旦写了 `"until": "VOLTAGE_STOP_OR_TIMEOUT"` 就会被**静默忽略**
                #   —— 那比崩溃更糟（工序按错误的结束条件跑完，还看不出问题）。
                until=str(tpdata.get('until') or 'ALWAYS'),
                # ★ `stop_direction` 必须**显式读**：档案写了 `"stop_direction": "up"`
                #   却被静默忽略的话，充电步又会退回"未声明 ⇒ 只按超时"（不至于跳过，
                #   但会失去"电压到截止就停"的能力）—— 同 `until` 的理由。
                stop_direction=str(tpdata.get('stop_direction') or ''),
                # ★ 显式读（同 until/stop_direction 的理由）：声明了却没被读
                #   等于"写了不生效"，比静默忽略更糟。缺键 = 空前态（零变化）。
                sim_precondition=dict(tpdata.get('sim_precondition') or {}),
                # ★ WP6 显式读跳转声明（同上理由：声明了必须生效）。
                #   缺键 = None = 不跳转（零变化）；**写了但格式错 ⇒ 抛 ValueError
                #   拒绝加载**（fail-closed：带着一个"永远跳不成的跳转"开工，
                #   比当场报错更危险）。目标 tp_id 是否存在**不在这里查**
                #   （目标可能在后面段落，解析到本步时还看不到）⇒ 运行时由
                #   `apply_jump` 兜底报错；YAML 路径有编译期检查（procedure_yaml）。
                on_pass_jump=_parse_jump_spec(tpdata.get('on_pass_jump'),
                                              'on_pass_jump', tpdata.get('tp_id', '')),
                on_fail_jump=_parse_jump_spec(tpdata.get('on_fail_jump'),
                                              'on_fail_jump', tpdata.get('tp_id', '')),
            )
            for psdata in tpdata.get('params', []):
                tp.params.append(ParamSpec(
                    param_link=psdata.get('param_link', ''),
                    nominal=_fn(psdata.get('nominal')),
                    low_lim=_fn(psdata.get('low_lim')),
                    high_lim=_fn(psdata.get('high_lim')),
                    display=psdata.get('display', True),
                    report=psdata.get('report', True),
                    stability_s=float(psdata.get('stability_s', 0)),
                    # ★ 稳定判据的容差覆盖（照 标准试验台 `TestParameter.Stability`）。
                    #   留空 ⇒ None ⇒ 走 thresholds.json 的按物理量类型默认。
                    stability_tol=_fn(psdata.get('stability_tol')),
                ))
            para.test_points.append(tp)
        proc.paragraphs.append(para)

    return proc


def _fn(val):
    return float(val) if val is not None else None


def _parse_jump_spec(spec, field_name: str, tp_id: str) -> Optional[dict]:
    """解析 `on_pass_jump` / `on_fail_jump` 声明（WP6）。

    接受的形态：
      - 缺键 / None            → 返回 None（不跳转，零变化）；
      - 字符串 `"2-1"`          → `{'tp_id': '2-1', 'message': ''}`（糖式写法）；
      - mapping `{'tp_id': '2-1', 'message': '…'}` → 原样（message 缺省空串）。

    ★ fail-closed：mapping 但缺 `tp_id`、或形态根本不是 str/dict ⇒
      抛 `ValueError` 拒绝加载整份工序（"声明了但没生效"是本工程的头号缺陷形态）。
    """
    if spec is None:
        return None
    if isinstance(spec, str):
        if not spec.strip():
            raise ValueError(f'测试点 {tp_id} 的 {field_name} 为空字符串'
                             f'（要跳转请给 tp_id，不跳转就别声明）')
        return {'tp_id': spec.strip(), 'message': ''}
    if isinstance(spec, dict):
        tid = str(spec.get('tp_id') or '').strip()
        if not tid:
            raise ValueError(f'测试点 {tp_id} 的 {field_name} 缺 tp_id：{spec!r}')
        return {'tp_id': tid, 'message': str(spec.get('message') or '')}
    raise ValueError(f'测试点 {tp_id} 的 {field_name} 必须是字符串(tp_id)或'
                     f' mapping，实际 {type(spec).__name__}')
