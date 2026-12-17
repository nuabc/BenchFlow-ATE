# -*- coding: utf-8 -*-
"""环境预检 —— 让"缺包"报成**环境问题**，而不是**测试失败**。

★★ 为什么要有这个文件（2026-10-11，第 28 轮完整审查的产出）：
  ★ 实测到的现象：`logs/acceptance/backend.log` 里**确有一次**运行留下 **7 条 FAIL**，
    全部是 `No module named 'jinja2' / 'requests' / 'serial'` ——
    也就是**换一台没装依赖的机器**，验收门禁就变红，而**红的原因不是代码**。
  ★ 更严重的是 `jinja2`：它是**报告引擎**（`framework/recorder.py`）。
    现场缺它 ⇒ **报告一份都出不来**，而服务照样起得来、界面照样能看
    ⇒ 这正是本项目最忌讳的"**界面看着正常、实际缺能力**"。
  ★ 处置：把"环境够不够"**单独判**，并在三处用同一个判据：
    ① 服务启动时（`src/main.py`）—— 打一条**显眼的告警**，不拦启动；
    ② 测试启动时（`tests/run_all.py`）—— **拦下来**并说明"这是环境问题、不是代码问题"；
    ③ 人工随时可跑 `python tools/preflight.py`。

用法：
  python tools/preflight.py                  # 生产环境（报告 + 默认驱动）
  python tools/preflight.py --driver modbus_rtu   # 真硬件（要 pyserial）
  python tools/preflight.py --tests               # 测试环境（要 requests，浏览器部分还要 node+playwright）
  python tools/preflight.py --quiet               # 只给退出码（给脚本用）

退出码：0 = 够用；1 = 缺**必需**件（脚本/服务管理器据此判定，见 `src/main.py` 的退出码说明）
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import sys

# ★★ 必须在**任何输出之前**兜住编码（2026-10-11 自测抓到）：
#   本工具是用来诊断现场环境的，而现场控制台很可能是 **GBK**。
#   第一版用了 \u2713/\u2717（✓/✗）⇒ 在 GBK 控制台上直接
#   UnicodeEncodeError **崩掉** —— 一个诊断工具在它要诊断的机器上崩溃，等于没用。
#   两道保险：① 输出只用 **ASCII 标记**（下面改成 [ok]/[--]）；
#             ② 仍然把 stdout 的错误处理设成 replace（别的字符也不会崩）。
try:
    sys.stdout.reconfigure(errors='replace')
    sys.stderr.reconfigure(errors='replace')
except Exception:                                          # noqa: BLE001
    pass

#: 必需件：`(import 名, pip 名, 用途, 什么时候必需)`
#  ★ 判据是**能力**而不是"习惯"：少一个就有一个能力真的不可用，所以写成用途而不是名字。
REQUIRED = (
    ('jinja2', 'Jinja2', '报告渲染（测试报告 / 校准报告）', 'always'),
    ('serial', 'pyserial', 'Modbus RTU 串口驱动（真硬件）', 'modbus'),
    ('requests', 'requests', 'HTTP 测试用例（tests/run_all.py）', 'tests'),
)

#: 可选件：缺了不影响生产，但**某些测试/工具跑不了**
OPTIONAL = (
    ('node', None, 'Node.js：浏览器验收（tests/ui_smoke.mjs）与截图工具', 'node'),
    ('playwright', None, 'Playwright：浏览器验收（npx playwright install chromium）', 'node'),
)


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _need(kind: str, when: str) -> bool:
    """这个件在当前场景下是不是**必需**。"""
    if when == 'always':
        return True
    if when == 'modbus':
        return kind == 'modbus'
    if when == 'tests':
        return kind == 'tests'
    return False


def check(kind: str = 'prod', driver: str = 'simulated', with_tests: bool = False) -> dict:
    """返回 {ok, missing, optional_missing, lines}。★ 不打印，由调用方决定怎么呈现。"""
    need_modbus = (driver or '').lower() in ('modbus_rtu', 'modbus', 'rtu')
    missing, opt_missing, lines = [], [], []

    v = sys.version_info
    lines.append('Python %d.%d.%d  (%s)' % (v.major, v.minor, v.micro, sys.executable))
    # ★ 代码用了 `list[dict]` 这类内建泛型标注与 `from __future__ import annotations`
    #   ⇒ 需要 **3.9+**（3.8 会在运行期解析标注时报错）。
    if v < (3, 9):
        missing.append(('python', 'Python 3.9+', 'Python 版本过低', 'always'))

    for mod, pkg, why, when in REQUIRED:
        required = (when == 'always'
                    or (when == 'modbus' and need_modbus)
                    or (when == 'tests' and with_tests))
        ok = _has_module(mod)
        if required and not ok:
            missing.append((mod, pkg, why, when))
        elif not ok:
            opt_missing.append((mod, pkg, why + f'（仅 {when} 场景需要）'))
        lines.append('  %-9s %-5s %s' % (mod, '[ok]' if ok else '[--]',
                                        why + ('' if required else '（当前场景不需要）')))

    # 可选件（Node / Playwright）
    node_ok = shutil.which('node') is not None
    pw_ok = _has_module('playwright')
    if not node_ok:
        opt_missing.append(('node', None, 'Node.js：浏览器验收与截图工具'))
    if not pw_ok:
        opt_missing.append(('playwright', None, 'Playwright：浏览器验收（npx playwright install chromium）'))
    lines.append('  %-9s %-4s Node.js（浏览器验收/截图）' % ('node', '[ok]' if node_ok else '[--]'))
    lines.append('  %-9s %-4s Playwright（浏览器验收）' % ('playwright', '[ok]' if pw_ok else '[--]'))

    return {'ok': not missing, 'missing': missing, 'optional_missing': opt_missing,
            'lines': lines}


def render(res: dict, kind: str = 'prod') -> str:
    """把检查结果渲染成**可执行**的文字（只报"缺什么"等于让人自己猜 —— 见 R2 纪律）。"""
    out = []
    out.append('环境预检（%s）' % kind)
    out += res['lines']
    if res['missing']:
        out.append('')
        out.append('★ 缺少**必需**件 %d 项 —— 这不是代码问题，是环境问题：' % len(res['missing']))
        for mod, pkg, why, when in res['missing']:
            out.append('   [缺] %-9s %s' % (mod, why))
        pkgs = [p for _, p, _, _ in res['missing'] if p]
        if pkgs:
            out.append('')
            out.append('   修法：pip install -r requirements.txt')
            if any(m == 'python' for m, _, _, _ in res['missing']):
                out.append('         （Python 版本过低要另装 3.9+，pip 改不了这一条）')
            out.append('   缺的具体包：%s' % ' '.join(pkgs))
    else:
        out.append('')
        out.append('[ok] 必需件齐备')
    if res['optional_missing']:
        out.append('（可选件缺 %d 项，不影响生产，只影响浏览器验收/截图）'
                   % len(res['optional_missing']))
    return '\n'.join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description='ATS922 环境预检')
    ap.add_argument('--driver', default='simulated',
                    help='将要使用的驱动：simulated / modbus_rtu / opcua。'
                         '选 modbus_rtu 时 pyserial 变成必需件')
    ap.add_argument('--tests', action='store_true',
                    help='按**测试环境**判：requests 变成必需件')
    ap.add_argument('--quiet', action='store_true', help='只给退出码')
    a = ap.parse_args()

    kind = '测试环境' if a.tests else ('真硬件（%s）' % a.driver if a.driver != 'simulated'
                                       else '生产/SIM')
    res = check(kind=kind, driver=a.driver, with_tests=a.tests)
    if not a.quiet:
        print(render(res, kind))
    return 0 if res['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())