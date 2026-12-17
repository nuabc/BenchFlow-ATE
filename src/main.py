# -*- coding: utf-8 -*-
"""BenchFlow ATE 通用测控框架 — 启动入口

用法:
  python src/main.py                       # 默认 SIM 驱动, 端口 8080
  python src/main.py --driver modbus_rtu   # 真硬件
  python src/main.py --machine M8          # 8 通道
  python src/main.py --profile demo-bench --machine 标准试验台 --driver opcua

★ 档案怎么选（2026-10-08 接上「载入 → 校验 → 应用」这条链）：
  ① `--profile` **显式给了** ⇒ 用它（现场/脚本要确定性的场合，不听标记）；
  ② 没给 ⇒ 读 `config/active_profile`（P12「设备接入」里标记的那份）；
  ③ 标记指向的档案**不在了**（被删/改名）⇒ **报错退出，不静默回退**。
     ★ 为什么不回退到默认值：那会造成"我在界面上切到了 A，起来却是 B"，
       而操作员**看不出发生了替换** —— 没有报错的错误是最坏的一类。
"""
import argparse, io, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from framework.ui_server import ATS922Server
from framework import profiles as profile_tools
from framework import pkg_guard   # ★ docs/14 分发包守卫（开发环境无 dist.json ⇒ 零行为变化）

def main():
    parser = argparse.ArgumentParser(description='BenchFlow ATE — Open Modular Test & Control Framework')
    parser.add_argument('--profile', default=None,
                        help='档案名。不给则用 config/active_profile 里标记的当前档案；'
                             '两者都没有才回退 demo-dc-bench')
    parser.add_argument('--machine', default=None,
                        help='机型 ID（如 M4/M8/标准试验台）。不给则用档案的 default_machine')
    parser.add_argument('--driver', default='simulated',
                        help='驱动类型：simulated（模拟，默认）/ modbus_rtu（真硬件 RTU）/ '
                             'opcua（OPC UA；标准试验台 这类试验台用）')
    parser.add_argument('--port', type=int, default=8080, help='Web UI port')
    parser.add_argument('--host', default='127.0.0.1',
                        help='监听地址。默认 127.0.0.1 仅本机可访问；'
                             '接口无鉴权，用 0.0.0.0 等于把控制权开放给整个局域网')
    parser.add_argument('--admin-password', default=None,
                        help='首次配置/自动化验证：指定首启 admin 的初始口令（不指定则随机生成）。'
                             '只在用户库为空时生效；仍要求首登改密。日常运行不要带此参数。')
    # ★★ 2026-10-11 新增（第 28 轮完整审查：服务自己死了 3 次、且没有日志落盘）：
    #   **把本进程的 stdout/stderr 同时写进一个文件**。
    #   ★ 为什么由 Python 自己写、而不是让启动器重定向：
    #     ① 启动器若用 `cmd /c "... >> file 2>&1"`，它跟踪到的是 **cmd 的 PID**，
    #        而真正干活的是 cmd 的**子进程** python ⇒ 按 PID 停服会**留下孤儿进程**
    #        （服务还在跑、但已无人监管），启动器自己也管不住它；
    #     ② 重定向到文件时，Windows 上的 Python 默认按 **locale(GBK)** 写
    #        ⇒ 日志里的中文变成乱码（实测踩到）；
    #     ③ 由 Python 自己写：编码明确是 UTF-8、PID 就是服务本身、且**不依赖 shell**。
    parser.add_argument('--log-file', default=None,
                        help='把本进程的 stdout/stderr 同时写入该文件（UTF-8，行缓冲）。'
                             '服务化运行时应指定它 —— 否则服务输出会随控制台一起丢失。')
    parser.add_argument('--sim-auto-ack', action='store_true',
                        help='headless 全流程 E2E（需配 --driver simulated）：'
                             '服务后台起在 --port（E2E 用 8091），按序自动跑完 procedures/ 下'
                             '全部工序——MANUAL 步自动 ack（1 s）、profile 若带 sim_model.py'
                             '则读值走 DUT 物理模型、长步按 R=480 压缩，每工序出 test_report.html。'
                             '全部 FINISHED 且报告落盘 ⇒ 退出码 0，否则 1。跑完自动退出。')
    args = parser.parse_args()

    # ---- 输出落盘（Tee：控制台照旧 + 文件留证）--------------------------------
    if args.log_file:
        try:
            _lf = os.path.abspath(args.log_file)
            os.makedirs(os.path.dirname(_lf), exist_ok=True)

            class _Tee(io.TextIOBase):
                """★ 只覆写 write/flush：够用、且不会破坏 BaseHTTPRequestHandler
                对 stdout 的其它假设（它只用 write）。"""

                def __init__(self, stream, fh):
                    self._s = stream
                    self._f = fh

                def write(self, data):
                    try:
                        self._f.write(data)
                        self._f.flush()          # 崩溃时也要留下最后一行
                    except Exception:            # noqa: BLE001
                        pass
                    return self._s.write(data)

                def flush(self):
                    try:
                        self._s.flush()
                    except Exception:            # noqa: BLE001
                        pass
                    try:
                        self._f.flush()
                    except Exception:            # noqa: BLE001
                        pass

            _fh = io.open(_lf, 'a', encoding='utf-8', newline='\n')
            sys.stdout = _Tee(sys.stdout, _fh)
            sys.stderr = _Tee(sys.stderr, _fh)
            print(f'[日志] 本进程输出同时写入：{_lf}', flush=True)
        except Exception as _le:                                  # noqa: BLE001
            print(f'[警告] --log-file 打不开，输出只到控制台：{_le}', flush=True)

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    profiles_dir = os.path.join(root, 'profiles')
    web_dir = os.path.join(root, 'web')
    output_dir = os.path.join(root, 'logs')
    config_dir = os.path.join(root, 'config')

    # ---------- ★ 分发包守卫（docs/14 · A 档）：dist.json 存在 = 分发模式 ----------
    #   开发环境无 dist.json ⇒ 本块整体不执行，行为零变化（flag-gated）。
    #   分发版三条门（全部 fail-closed，退出码 2）：
    #   ① 禁 --admin-password（用户库由厂商打包预置，客户不能指定 admin 口令）；
    #   ② 档案完整性：profiles/** + config/users.json（身份指纹）对不上 ⇒ 拒启；
    #   ③ 用户库为空 ⇒ 拒启（封死"删 users.json 重启拿新 admin"的 seed 路径）。
    if pkg_guard.is_distribution(root):
        if args.admin_password is not None:
            print('[拒绝] 分发版禁止 --admin-password：用户库由厂商打包预置。'
                  '如需口令问题请联系厂商。', file=sys.stderr)
            return 2
        ok, errs = pkg_guard.verify_manifest(root)
        if not ok:
            print('[拒绝] 档案完整性校验失败，请联系厂商', file=sys.stderr)
            for e in errs[:5]:
                print(f'  - {e}', file=sys.stderr)
            return 2
        if not pkg_guard.users_present(os.path.join(config_dir, 'users.json')):
            print('[拒绝] 用户库为空：分发版不允许自动创建管理员，请联系厂商',
                  file=sys.stderr)
            return 2

    # ---------- ① 定档案：显式 > active_profile 标记 > 默认 ----------
    profile_name = args.profile
    profile_src = 'explicit' if profile_name else ''
    if not profile_name:
        res = profile_tools.resolve_active(config_dir, profiles_dir)
        if res['source'] == 'missing':
            # ★ fail-closed：**不静默回退**。把"标记指向哪份、该怎么办"说清楚，
            #   否则操作员只会看到"启动起来的是另一台设备"而毫无线索。
            print(f'[错误] {res["error"]}', file=sys.stderr)
            print(f'       修法：① 到 P12「设备接入」重新标记一份可用档案；'
                  f'或 ② 显式指定 `--profile <档案名>`。', file=sys.stderr)
            print(f'       现有档案：{sorted(d for d in os.listdir(profiles_dir) if os.path.isdir(os.path.join(profiles_dir, d)))}',
                  file=sys.stderr)
            return 2
        if res['source'] == 'invalid':
            print(f'[错误] {res["error"]}', file=sys.stderr)
            print(f'       修法：删掉 config/active_profile 后重来，或显式指定 --profile。',
                  file=sys.stderr)
            return 2
        if res['name']:
            profile_name = res['name']
            profile_src = 'active'
    if not profile_name:
        profile_name = 'demo-dc-bench'
        profile_src = 'default'

    profile_dir = os.path.join(profiles_dir, profile_name)
    if not os.path.isdir(profile_dir):
        print(f'[错误] 档案 {profile_name!r} 不存在：{profile_dir}', file=sys.stderr)
        print(f'       现有档案：{sorted(d for d in os.listdir(profiles_dir) if os.path.isdir(os.path.join(profiles_dir, d)))}',
              file=sys.stderr)
        return 2

    # ---------- ② 机型：没给就用档案的 default_machine ----------
    machine_id = args.machine
    if not machine_id:
        try:
            with io.open(os.path.join(profile_dir, 'profile.json'), encoding='utf-8') as f:
                machine_id = str((json.load(f) or {}).get('default_machine') or '') or None
        except Exception:                                     # noqa: BLE001
            machine_id = None
    if not machine_id:
        machine_id = 'M4'

    _src_cn = {'explicit': '命令行指定', 'active': 'config/active_profile 标记',
               'default': '内置默认（未指定且无标记）'}.get(profile_src, profile_src)
    # ★ flush=True：这几行是"到底启动了哪台设备"的**唯一现场证据**。
    #   输出被重定向到管道/文件时（服务方式运行、自动化测试），
    #   不 flush 就会**卡在缓冲区里**，表现为"启动日志什么都没有"——
    #   自测踩到：四条解析路径全部打印为空，看起来像解析没执行。
    print(f'ATS922 starting...', flush=True)
    print(f'  Profile: {profile_name}   （来源：{_src_cn}）', flush=True)
    print(f'  Machine: {machine_id}', flush=True)
    print(f'  Driver:  {args.driver}', flush=True)
    print(f'  Listen:  {args.host}:{args.port}', flush=True)

    server = ATS922Server(
        profile_dir=profile_dir,
        machine_id=machine_id,
        web_dir=web_dir,
        output_dir=output_dir,
        port=args.port,
        driver_type=args.driver,
        host=args.host,
        config_dir=config_dir,
        admin_password=args.admin_password,
        # ★ 漏了它 = 开关悬空：server→sup→executor 的 sim_auto_ack 恒为 False
        #   （冒烟实测：驱动未被模型包装、MANUAL 步不自动 ack）。
        sim_auto_ack=args.sim_auto_ack,
    )

    # ---------- ★★ 环境预检（2026-10-11 第 28 轮完整审查的产出）----------
    #   ★ 为什么在这里做：现场最常见的一次故障不是代码，而是"**换了台机器忘 pip install**"。
    #     实测证据：`logs/acceptance/backend.log` 里确有一次运行留下 7 条 FAIL，
    #     全部是 `No module named 'jinja2' / 'requests' / 'serial'`。
    #   ★ 最要紧的是 **jinja2 = 报告引擎**：缺它 ⇒ **报告一份都出不来**，
    #     而服务照样起得来、界面照样能看 ⇒ 正是"界面看着正常、实际缺能力"。
    #   ★ 这里是**告警不拦截**：这台设备可能正在跑试验，因为缺个报告库就拒绝开工，
    #     代价比"报告暂时出不来"大得多。★ 但**必须让人看得见**（打印在启动日志最前面，
    #     并且这条日志是"到底启动了哪台设备"的唯一现场证据，见上面的 flush 说明）。
    #   ★ 拦截放在**测试**侧（`tests/run_all.py`）：那里缺包就该停下来说清楚。
    try:
        _pf_dir = os.path.dirname(os.path.abspath(__file__))
        sys.path.insert(0, os.path.join(os.path.dirname(_pf_dir), 'tools'))
        from preflight import check as _pf_check, render as _pf_render   # noqa: E402
        _pf = _pf_check(kind='生产/SIM', driver=args.driver, with_tests=False)
        if not _pf['ok']:
            print('=' * 66, flush=True)
            print(_pf_render(_pf, '生产/SIM'), flush=True)
            print('★ 服务仍会启动，但**上面缺的能力在本机不可用**。', flush=True)
            print('=' * 66, flush=True)
    except Exception as _pf_exc:                                # noqa: BLE001
        # 预检自己坏掉不该拦住服务（它只是预警），但要说出来
        print(f'[警告] 环境预检未能执行：{_pf_exc}', flush=True)

    # ---------- ★ --sim-auto-ack：headless 全流程 E2E（2026-11-08，R4）----------
    #   一条命令跑完整套工序并出报告，跑完进程自退：
    #     服务后台线程起在 --port（验端口绑定与完整服务栈）⇒
    #     按序 load+start 每个工序（CH0）⇒ 等终态 ⇒ 出 test_report.html ⇒
    #     全部 FINISHED 且报告落盘 ⇒ exit 0，否则 1 ⇒ server.stop()。
    #   ★ 无此开关 ⇒ 不进入本块，走下面原有的前台 serve_forever（行为零变化）。
    if args.sim_auto_ack:
        return _run_sim_auto_ack_e2e(server, profile_dir)

    try:
        server.start()
    except KeyboardInterrupt:
        print('\nShutting down...')
        server.stop()


def _run_sim_auto_ack_e2e(server, profile_dir: str) -> int:
    """--sim-auto-ack headless E2E。返回进程退出码（0=全 FINISHED 且报告落盘）。"""
    import threading
    import time as _time

    t = threading.Thread(target=server.start, name='ATS922-HTTP', daemon=True)
    t.start()
    # 等端口绑定完成：start() 失败会打印 [FATAL] 并 SystemExit(3)（线程内死亡）。
    for _ in range(100):
        if server._httpd is not None:
            break
        if not t.is_alive():
            print('[E2E] 服务启动失败（端口占用/配置错误），见上方输出', file=sys.stderr)
            return 1
        _time.sleep(0.1)
    else:
        print('[E2E] 等待服务端口超时', file=sys.stderr)
        server.stop()
        return 1

    procs_dir = os.path.join(profile_dir, 'procedures')
    proc_files = sorted(f for f in os.listdir(procs_dir)
                        if f.endswith('.json') and not f.startswith('_'))
    if not proc_files:
        print(f'[E2E] {procs_dir} 下没有工序 JSON', file=sys.stderr)
        server.stop()
        return 1

    ok_all = True
    t_all = _time.monotonic()
    try:
        for fname in proc_files:
            path = os.path.join(procs_dir, fname)
            with io.open(path, encoding='utf-8') as f:
                data = json.load(f)
            n_proc = len(data) if isinstance(data, list) else 1
            for i in range(n_proc):
                pid = ''
                try:
                    m = (data[i] if isinstance(data, list) else data).get('meta', {})
                    pid = m.get('procedure_id') or f'#{i}'
                except Exception:                                    # noqa: BLE001
                    pass
                print(f'{"=" * 62}', flush=True)
                print(f'[E2E] {fname} 工序 {i + 1}/{n_proc}: {pid}', flush=True)
                t0 = _time.monotonic()
                server.sup.load_procedure_for_channel(path, i, 0)
                server.sup.start_channel(0)
                state = 'timeout'
                while _time.monotonic() - t0 < 900:
                    st = server.sup.get_channel_status(0)
                    state = (st or {}).get('state', '')
                    # ★ ExecState 枚举值是大写（FINISHED/ABORTED/ERROR）。
                    if state in ('FINISHED', 'ABORTED', 'ERROR'):
                        break
                    _time.sleep(1.0)
                else:
                    # 单工序 900 s 兜底：中止并如实记 timeout（不假装完成）。
                    server.sup.abort_channel(0, 'E2E timeout 900s')
                    _time.sleep(2.0)
                rname = server.generate_test_report(0)
                rpath = os.path.join(server._reports_dir, rname) if rname else None
                ex = server.sup._executors.get(0)
                summ = ex._judge_report.summary() if ex is not None else {}
                fails = [(it['paragraph'], it['test_point'], it['channel'],
                          it.get('measured'), it.get('reason'))
                         for it in (ex._judge_report.items if ex is not None else [])
                         if it['verdict'] == 'FAIL']
                print(f'[E2E] {pid}: state={state}  判定={summ.get("overall")} '
                      f'(PASS={summ.get("pass")} FAIL={summ.get("fail")} '
                      f'UNKNOWN={summ.get("unknown")})  '
                      f'耗时={(_time.monotonic() - t0) / 60.0:.1f} min', flush=True)
                if fails:
                    print(f'[E2E] FAIL 明细（{len(fails)} 条）：', flush=True)
                    for r in fails:
                        print(f'  - {r[0]}/{r[1]} {r[2]} 实测={r[3]}  原因={r[4]}',
                              flush=True)
                # ★ C5-B 留痕（lead 约束 2）：首 tick 跳过判定的行，可追溯。
                skips = getattr(ex, '_first_tick_skips', []) if ex is not None else []
                if skips:
                    from collections import Counter
                    cc = Counter(f'{a}/{b}' for a, b, _c in skips)
                    _detail = '、'.join(f'{k}×{v}' for k, v in cc.items())
                    print(f'[E2E] 首tick跳过判定 {len(skips)} 行（明细：{_detail}）',
                          flush=True)
                if rpath:
                    print(f'[E2E] 报告: {rpath}', flush=True)
                else:
                    print('[E2E] 报告未生成（无判据行？）', flush=True)
                if state != 'FINISHED' or rpath is None:
                    ok_all = False
    finally:
        server.stop()

    print(f'{"=" * 62}', flush=True)
    print(f'[E2E] 总耗时={(_time.monotonic() - t_all) / 60.0:.1f} min  '
          f'结论={"PASS（全 FINISHED 且报告落盘）" if ok_all else "FAIL"}', flush=True)
    return 0 if ok_all else 1

if __name__ == '__main__':
    # ★★ 必须把 main() 的返回码**真的变成进程退出码**（2026-10-08 自测抓到）。
    #   ★ 缺陷：原先写 `main()`，而 `main()` 里 fail-closed 分支是 `return 2`
    #     ⇒ 返回值被丢弃、进程**退出码仍是 0**
    #     ⇒ 服务管理器/批处理/自动化脚本会认为"启动成功"，
    #       而实际上什么都没起（悬空标记、档案不存在这两条路径都这样）。
    #   ★ 这正是"没有报错的失败"的一种：控制台上明明打印了错误，
    #     但机器读到的是"一切正常"—— 现场只会看到"服务不起来但日志说启了"。
    sys.exit(main())