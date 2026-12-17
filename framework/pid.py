# -*- coding: utf-8 -*-
"""ATS922 PID 控制器 — 8 类接口通道化（照 标准试验台 的 PID Config.pid）

照 标准试验台 的做法，一个回路暴露 8 类接口，全部通道化：
  SP  设定值      VAO_CH{n}_xxx_SP        测试程序/操作员写
  FB  反馈        AI_CH{n}_xxx            现场读回
  OUT 输出        AO_CH{n}_xxx            送执行器
  OPR 输出回读    AI_CH{n}_xxx_OPR        ★ 读回执行器实际输出（检出"下了令没动作"）
  INH 抑制        DI_CH{n}_xxx_INH        安全条件不满足时不输出
  MAN 手动值      AI_CH{n}_xxx_MAN
  AM  手/自动     DI_CH{n}_xxx_AM
  FRZ 冻结        DI_CH{n}_xxx_FRZ        保持当前输出不动

关键设计（照 标准试验台 的教训）：
- 输出是【百分比 0-100】而不是工程量 ⇒ 与执行器解耦
- 必须做**输出回读**（OPR），否则无法发现执行器不动作
- **输出限速**（ramp rate）防止阶跃冲击
- 抗积分饱和 + 微分滤波
"""
from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class LoopConfig:
    """回路配置（照 标准试验台 的 PID Config.pid 一条）"""
    name: str
    index: int
    # 8 类接口通道名（用 {n} 代通道号）
    sp_channel: str = ''
    fb_channel: str = ''
    out_channel: str = ''
    opr_channel: str = ''
    inh_channel: str = ''
    man_channel: str = ''
    am_channel: str = ''
    frz_channel: str = ''
    # 整定参数
    p: float = 1.0
    i: float = 0.0
    d: float = 0.0
    td_filt: float = 0.0            # 微分滤波系数
    #: 作用方向。★ 约定（与 loops.json 的 _note 一致，别搞反）：
    #:   True = 正作用 —— 适用于"输出↑ ⟹ PV↑"的**常规过程**（如充电电流环：
    #:          抬控制量 → 电流变大）。此时误差取 SP−PV，PV 高于 SP 就压输出。
    #:   False = 反作用 —— 适用于"输出↑ ⟹ PV↓"的**反向过程**（如放电电流受
    #:          阀开度反向影响、气关阀、冷却回路）。误差取 PV−SP，PV 高于 SP
    #:          反而抬输出，靠过程本身的负增益把 PV 拉回来。
    #: 换句话说 direct 不是"哪个更常见"，而是"这个过程的增益符号"。
    direct: bool = True
    # 量程与安全
    sp_low: float = 0.0
    sp_high: float = 100.0
    out_low: float = 0.0
    out_high: float = 100.0
    setpoint_tolerance: float = 2.0
    ramp_rate: float = 0.0          # 输出变化率上限（%/s），0=不限
    ramp_to_sp: float = 0.0         # SP 斜坡（单位/s），0=直接跳
    max_bump_pct: float = 6.0       # 单次最大输出跳变


class PID:
    """单回路 PID 控制器（位置式 + 抗饱和 + 限速）

    用法：
        pid = PID(cfg)
        out = pid.update(sp=6.0, fb=5.8, dt=1.0)
        pid.manual(50.0)      # 手动
        pid.inhibit()         # 抑制
        pid.freeze()          # 冻结
    """

    def __init__(self, cfg: LoopConfig):
        self.cfg = cfg
        self.integral = 0.0
        self.prev_error = 0.0
        self._has_prev_error = False
        self.prev_d = 0.0
        self.output = 0.0
        self.actual_sp = cfg.sp_low
        self.mode = 'AUTO'          # AUTO / MANUAL / INHIBIT / FROZEN
        self._manual_value = 0.0
        self.last_opr = None        # 输出回读
        self.bump_count = 0         # 被限速截断的次数（诊断用）

    # ---------- 主更新 ----------
    def update(self, sp: Optional[float], fb: Optional[float], dt: float,
               inh: bool = False, frz: bool = False, am: str = 'AUTO',
               manual: Optional[float] = None) -> Optional[float]:
        """计算本拍输出（百分比 0-100）。返回 None 表示本拍不应写输出。"""
        cfg = self.cfg

        # 0. 抑制优先级最高：不输出
        if inh:
            self.mode = 'INHIBIT'
            self.integral = 0.0          # 抑制时清积分，防重新使能时爆冲
            self._has_prev_error = False
            self.prev_d = 0.0
            return None
        # 1. 冻结：保持当前输出
        if frz:
            self.mode = 'FROZEN'
            return self.output
        # 2. 手动
        if am == 'MANUAL' or manual is not None:
            self.mode = 'MANUAL'
            v = manual if manual is not None else self._manual_value
            self.output = self._clamp(v, cfg.out_low, cfg.out_high)
            # 无扰切换（bumpless）：反算积分量使 cfg.i * integral == output
            self.integral = (self.output / cfg.i) if cfg.i else 0.0
            self._has_prev_error = False
            self.prev_d = 0.0
            if sp is not None:
                self.actual_sp = sp
            return self.output
        # 3. 自动
        self.mode = 'AUTO'
        if fb is None:
            return None                     # 无反馈不输出（不假装）
        if sp is None:
            return None

        # 3.1 SP 斜坡（防设定值阶跃）
        if cfg.ramp_to_sp > 0 and dt > 0:
            diff = sp - self.actual_sp
            step = cfg.ramp_to_sp * dt
            self.actual_sp += max(-step, min(step, diff))
        else:
            self.actual_sp = sp
        sp_eff = self.actual_sp

        # 3.2 误差（方向）
        error = (sp_eff - fb) if cfg.direct else (fb - sp_eff)

        # 3.3 积分（梯形；首拍用矩形避免 prev_error=0 引入半拍偏差）
        delta_i = ((error + self.prev_error) * 0.5 * dt
                   if self._has_prev_error else error * dt)
        self.integral += delta_i

        # 3.4 微分（带一阶滤波，首拍清零防微分冲击）
        if self._has_prev_error and dt > 0:
            raw_d = (error - self.prev_error) / dt
        else:
            raw_d = 0.0
        alpha = max(0.0, min(1.0, cfg.td_filt)) if cfg.td_filt > 0 else 1.0
        d_term = alpha * raw_d + (1.0 - alpha) * self.prev_d
        self.prev_d = d_term
        self.prev_error = error
        self._has_prev_error = True

        # 3.5 位置式输出
        out = cfg.p * error + cfg.i * self.integral + cfg.d * d_term

        # 3.6 限幅 + 方向感知抗积分饱和（clamping）
        saturated = False
        if out > cfg.out_high:
            out = cfg.out_high
            if delta_i > 0:
                self.integral -= delta_i
                saturated = True
        elif out < cfg.out_low:
            out = cfg.out_low
            if delta_i < 0:
                self.integral -= delta_i
                saturated = True

        # 3.7 输出限速（防止阶跃冲击执行器）
        rate_limited = False
        if cfg.ramp_rate > 0 and dt > 0:
            max_step = cfg.ramp_rate * dt
            delta = out - self.output
            if abs(delta) > max_step:
                out = self.output + (max_step if delta > 0 else -max_step)
                self.bump_count += 1
                rate_limited = True
        # 3.8 单次最大跳变（照 标准试验台 的 Max bump percent）
        elif cfg.max_bump_pct > 0:
            delta = out - self.output
            cap = cfg.max_bump_pct
            if abs(delta) > cap:
                out = self.output + (cap if delta > 0 else -cap)
                self.bump_count += 1
                rate_limited = True

        if rate_limited and not saturated:
            self.integral -= delta_i

        self.output = self._clamp(out, cfg.out_low, cfg.out_high)
        return self.output

    def set_output_readback(self, opr):
        """记录输出回读值（用于检出'下了令没动作'）"""
        self.last_opr = opr

    def output_mismatch(self, tol_pct: float = 5.0) -> bool:
        """指令与实际输出是否偏差过大（>tol_pct 个百分点）"""
        if self.last_opr is None:
            return False
        return abs(self.last_opr - self.output) > tol_pct

    def at_setpoint(self, fb: Optional[float]) -> bool:
        if fb is None:
            return False
        return abs(fb - self.actual_sp) <= self.cfg.setpoint_tolerance

    def reset(self):
        self.integral = 0.0
        self.prev_error = 0.0
        self._has_prev_error = False
        self.prev_d = 0.0
        self.output = 0.0
        self.actual_sp = self.cfg.sp_low
        self.bump_count = 0

    def status(self, fb: Optional[float] = None) -> dict:
        return {
            'name': self.cfg.name, 'index': self.cfg.index, 'mode': self.mode,
            'sp': self.actual_sp, 'fb': fb, 'out': self.output,
            'opr': self.last_opr, 'mismatch': self.output_mismatch(),
            'at_sp': self.at_setpoint(fb), 'bump_count': self.bump_count,
            'p': self.cfg.p, 'i': self.cfg.i, 'd': self.cfg.d,
            'direct': self.cfg.direct,
        }

    @staticmethod
    def _clamp(v, lo, hi):
        return max(lo, min(hi, v))


class LoopBank:
    """回路组：管理 N 个回路（照 标准试验台 的 14 路 PID）"""

    def __init__(self, loops: list[LoopConfig], enabled: bool = True,
                 opr_tol_pct: float = 5.0):
        self.loops = {c.index: PID(c) for c in loops}
        #: **OPR 失配判据**：指令与回读相差超过这个百分点 ⇒ 判定"下了令没动作"。
        #  ★ 来自 `loops.json` 的 `opr_tol_pct`（缺省 5.0%）。
        #  ★ 为什么放在**档案**里而不是写死：不同执行器（比例阀/变频器）的
        #    跟随精度差很多，同一个阈值套所有设备必然有一边是错的。
        #  ★ 为什么默认是"点"而不是"百分比"：`PID.output_mismatch` 的历史实现
        #    就是按百分点比较（`abs(opr - out) > tol`），保持语义一致、避免
        #    "看起来改了其实换了个量纲"。档案里写 `opr_tol_pct` 表示百分点。
        try:
            self.opr_tol_pct = float(opr_tol_pct)
        except (TypeError, ValueError):
            self.opr_tol_pct = 5.0
        #: 最近一次 `update_all` 检出的失配回路（供上层/自检读取）
        self.last_mismatch: list = []
        #: ★ WP4（2026-11-08）：**显式互锁状态量**（每回路，照 标准试验台
        #   DI_HMI_PID_n_FRZ / DI_ATS_PID_n_INH / DI_ATS_PID_n_AM 的"状态
        #   显式化"形态）。结构：
        #     {回路号: {'freeze': bool, 'inhibit': bool,
        #               'auto_manual': 'AUTO'/'MANUAL'}}
        #   来源：executor 的互锁状态量，`_drive_loops` 每拍**单向**同步过来
        #   （executor 是唯一持有者；这里只是消费侧，不反向改）。
        #   消费：`update_all` 将其与**现场通道读值 OR 合并**后传给
        #   `PID.update` —— 内部状态或现场 DI 任一要求冻结/抑制 ⇒ 生效
        #   （保守方向；冻结/抑制本身是 `PID.update` **既有**的安全语义，
        #   这里只合并两个既有来源，不引入新行为）。
        #   ★ 默认空 dict ⇒ 无同步时 `update_all` 行为与旧版**逐字节一致**
        #   （零回归：没有调用者设它就完全没有影响）。
        self.interlock: dict = {}
        #: 回路总开关。来自 `loops.json` 的 `enabled`。
        #  ★★ 真实缺陷（2026-10-08 修）：`from_file` **只取 `loops` 键、从不读 `enabled`** ⇒
        #    该字段是个**静默失效点**：档案里写 `false` 却照样会被 `update_all()` 驱动。
        #    ★ 本档案 `enabled=false` 是**诚实的现状**（见下），所以"读了它"不是可有可无：
        #      一旦有人把它改成 true（以为只是"打开开关"），回路会拿 **8 个接口里缺 7 个**
        #      的通道去跑 —— 不报错、算出垃圾输出、还可能真的写到执行器上。
        #    ⇒ 读它 + 在启用时**校验通道齐备**，缺就 fail-closed 拒绝启用（见 `enable_check`）。
        self.enabled = bool(enabled)

    @classmethod
    def from_file(cls, path: str) -> 'LoopBank':
        with io.open(path, encoding='utf-8') as f:
            data = json.load(f)
        cfgs = []
        for item in data.get('loops', []):
            cfgs.append(LoopConfig(**{k: v for k, v in item.items()
                                      if k in LoopConfig.__dataclass_fields__}))
        # ★ 读 `enabled`（缺省 **False**，与"没声明就是没启用"一致，不给静默启用留口子）
        # ★ 同时读 `opr_tol_pct`（OPR 失配判据；缺省 5.0）
        return cls(cfgs, enabled=bool(data.get('enabled', False)),
                   opr_tol_pct=data.get('opr_tol_pct', 5.0))

    def get(self, idx: int) -> Optional[PID]:
        return self.loops.get(idx)

    #: 一个回路要求的 8 类接口（照 标准试验台）。缺任何一类都会让 PID 行为不可预期。
    _REQUIRED = ('sp_channel', 'fb_channel', 'out_channel', 'opr_channel',
                 'inh_channel', 'man_channel', 'am_channel', 'frz_channel')

    def enable_check(self, channel_names) -> list:
        """启用前自检：每个回路的 8 类接口通道是否**都在通道表里**。

        ★ 为什么必须有（这是本档案 `enabled=false` 的**真实原因**）：
          实测 `profiles/demo-dc-bench/loops.json` 的每个回路，
          **8 个接口里有 7 个引用了通道表里不存在的通道**
          （`VAO_*` / `AO_*` / `*_OPR` / `*_INHIBIT` / `*_MANUAL` /
           `*_AUTO_MANUAL` / `*_FREEZE` —— 本设备实测只有 AI=32 / DI=4 / DO=32，
          **一个 AO/VAO 都没有**）。
        ★ 为什么"缺通道"必须拦住而不是照跑：
          `update_all()` 用 `reads.get(name)` 取值，**取不到就是 `None`**，
          PID 会把它当成"没有反馈/没有设定值"继续算 ——
          **不报错、算出垃圾输出、`out_channel` 还可能真的写出去**。
          这正是 标准试验台「24/349 隐性失控通道」的形态：不崩，但控制是假的。
        :returns: 问题清单（空列表 = 可安全启用）
        """
        names = {str(n) for n in (channel_names or ())}
        problems = []
        for idx, pid in sorted(self.loops.items()):
            cfg = pid.cfg
            missing = []
            for key in self._REQUIRED:
                tpl = getattr(cfg, key, '') or ''
                # 回路号替换：`{n}` → 该回路的实际通道号（本档案 {n} 与 index 对应）
                n = str(tpl).replace('{n}', str(idx))
                if n and n not in names:
                    missing.append(f'{key}={n}')
            if missing:
                problems.append(f'回路{idx} 缺 {len(missing)}/8 个接口通道：'
                                + '、'.join(missing[:3]) + ('…' if len(missing) > 3 else ''))
        return problems

    def update_all(self, reads: dict, ctx: dict, dt: float) -> dict:
        """reads: {接口通道名(已替换{n}): 值}；返回 {回路号: 输出}

        ★ `self.enabled is False` ⇒ **直接返回空**（不驱动任何回路）。
          理由见 `__init__` 的注释：`enabled` 是该档案里唯一表达
          "这套回路在本设备上能不能用"的地方，不能读它就无法关。

        ★★ 2026-10-08 补（需求方裁定 C3：接上 标准试验台 理念 7「输出回读 OPR」）：
          原先这里**只把回读值存下来**（`set_output_readback`），
          而 `output_mismatch()` 的结果**无人据此告警或中止** ——
          ⇒ "下了令没动作"这件事**永远不会被发现**。
          这正是理念 7 要防的：**命令发出去了，执行器没动**，
          而界面照常显示"输出中"。
          ⇒ 现在把每个回路的失配状态收集进 `ctx['loop_mismatch']`，
            由上层（executor）决定告警/暂停（本层不做停机决定 —— 那是安全层的职责）。
        """
        if not self.enabled:
            return {}
        out = {}
        mismatched = []
        for idx, pid in self.loops.items():
            cfg = pid.cfg
            g = lambda tpl: reads.get((tpl or '').replace('{n}', str(idx)))
            # ★ WP4：显式互锁状态量（`self.interlock`，executor 单向同步）与
            #   现场通道读值 **OR 合并**：内部状态或现场 DI 任一要求
            #   冻结/抑制/手动 ⇒ 生效（保守方向）。
            #   ★ 不引入新行为：冻结=保持输出、抑制=不输出+清积分、手动=bumpless，
            #     三者都是 `PID.update` **既有**语义（见上）；`interlock` 为空
            #     时 `il.get(...)` 全为 False/'AUTO' ⇒ 行为与旧版逐字节一致。
            il = self.interlock.get(idx) or {}
            am_mode = ('MANUAL' if (g(cfg.am_channel)
                                    or il.get('auto_manual') == 'MANUAL') else 'AUTO')
            # ★ 仅在 MANUAL 模式下传入 manual 值，防止 man_channel 有正常读数时
            #   触发 `manual is not None` 把 AUTO 回路永久锁死在 MANUAL。
            o = pid.update(
                sp=g(cfg.sp_channel), fb=g(cfg.fb_channel), dt=dt,
                inh=bool(g(cfg.inh_channel)) or bool(il.get('inhibit', False)),
                frz=bool(g(cfg.frz_channel)) or bool(il.get('freeze', False)),
                am=am_mode,
                manual=(g(cfg.man_channel) if am_mode == 'MANUAL' else None),
            )
            if o is not None:
                out[idx] = o
            # ★ 只有**真读到**回读值才判失配：读不到（None）是"回读通道没接"，
            #   那是配置问题，不是"下了令没动作"——两者不能混为一谈
            #   （混了会把"没接回读线"报成"执行器故障"，把运维引向错误方向）。
            _opr = g(cfg.opr_channel)
            pid.set_output_readback(_opr)
            if _opr is not None and pid.output_mismatch(self.opr_tol_pct):
                mismatched.append({
                    'loop': idx, 'name': cfg.name,
                    'cmd': pid.output, 'opr': _opr,
                    'diff_pct': abs(_opr - pid.output),
                    'tol_pct': self.opr_tol_pct,
                })
        # ★ 写回 ctx 而不是自己报警：报警/停机是**安全层**的职责，
        #   控制层只负责"如实报告我看到的"。分层不乱，才能一处改动不影响别处。
        if isinstance(ctx, dict):
            ctx['loop_mismatch'] = mismatched
        self.last_mismatch = mismatched
        return out

    def status_all(self, reads: dict) -> list:
        res = []
        for idx, pid in self.loops.items():
            cfg = pid.cfg
            g = lambda tpl: reads.get((tpl or '').replace('{n}', str(idx)))
            res.append(pid.status(g(cfg.fb_channel)))
        return res
