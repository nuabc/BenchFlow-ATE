# =============================================================================
# BenchFlow ATE 测控平台 —— 服务启动器（带**环境预检**与**崩溃自愈**）
#
# ★★ 编码约束：本文件**必须保存为 UTF-8 带 BOM**。
#   Windows PowerShell 5.1 读**无 BOM** 的文件时按 ANSI(GBK) 解析 ⇒ 中文乱码，
#   而且不是"显示乱"——是**解析直接失败**（实测报 `The string is missing the
#   terminator` 与 `Missing closing '}'`，连第一句都没执行到）。
#
# ★★ 兼容性约束：本脚本要能在 **Windows PowerShell 5.1**（现场机器自带的那个）上跑。
#   5.1 跑在 **.NET Framework** 上，**没有** 下面这些 .NET Core 才有的成员 ——
#   实测逐条踩到，写在这里免得后人再踩：
#     · `ProcessStartInfo.ArgumentList`（.NET Core 2.1+）⇒ 在 5.1 上是 **null**，
#       `.Add()` 抛 "You cannot call a method on a null-valued expression"；
#       ★ 后果特别坏：**python 会以"零参数"启动**（进交互模式、打印 >>> 就退出）
#         ⇒ 启动器以为"崩了"⇒ **重启风暴**。所以这里用 5.1 就有的 `.Arguments` 字符串。
#     · `ProcessStartInfo.EnvironmentVariables[...]` 索引 ⇒ 报 "Cannot index into a null array"。
#
# ★★ 为什么有这个脚本（2026-10-11，第 28 轮完整审查的产出）：
#   ★ 实测到的现象：手工起的后台服务**自己死了 3 次**，每次靠人发现并手工拉起。
#     在车间里这意味着"**屏幕黑了没人知道**"，而它可能正停在一次试验中间。
#   ★ 原来只能手工 `python src/main.py`：没有日志落盘、没有重启、没有环境预检。
#   ★ 本脚本补三件：① 环境预检；② 崩溃自愈（退避重启）；③ 日志落盘。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File run_service.ps1
#   powershell -ExecutionPolicy Bypass -File run_service.ps1 -Port 8081 -Profile demo-dc-bench -Machine M4
#   powershell -ExecutionPolicy Bypass -File run_service.ps1 -Driver modbus_rtu     # 真硬件
#   powershell -ExecutionPolicy Bypass -File run_service.ps1 -NoSupervise          # 只起一次（调试）
#
# 停止：Ctrl+C；或 `Stop-Process -Id (Get-Content logs\service\service.pid)`。
# 开机自启：见 install_autostart.ps1。
# =============================================================================
[CmdletBinding()]
param(
    [int]    $Port       = 8080,
    [string] $Profile    = '',
    [string] $Machine    = '',
    [ValidateSet('simulated', 'modbus_rtu', 'opcua')]
    [string] $Driver     = 'simulated',
    [string] $BindHost   = '127.0.0.1',
    [int]    $MaxRestart = 20,
    # ★ 秒退保护：进程活不够这么久就算"起不来"（而不是"跑着跑着崩了"）。
    #   起不来的服务重启 20 次也起不来，只会把真正的原因淹在噪声里。
    [int]    $FastExitSeconds = 10,
    [int]    $MaxFastExit     = 3,
    [switch] $NoSupervise
)

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
if (-not $Root) { $Root = (Get-Location).Path }
Set-Location $Root

$LogDir = Join-Path $Root 'logs\service'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$script:LogFile = Join-Path $LogDir ('service_{0}.log' -f (Get-Date -Format 'yyyyMMdd_HHmmss'))

function Write-Svc([string]$Msg) {
    $line = ('[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Msg)
    Write-Host $line
    Add-Content -LiteralPath $script:LogFile -Value $line -Encoding UTF8
}

# ★ Windows 命令行引号规则（给 .Arguments 用；`ArgumentList` 在 5.1 上没有，见文件头）
#   规则：含空格/引号才加引号；内部的 `"` 要转义；**结尾的连续反斜杠要翻倍**
#   （否则 `C:\dir\` + `"` 会被解析成转义引号）。这是 CreateProcess 的既定规则。
function Quote-Arg([string]$a) {
    if ($null -eq $a) { return '""' }
    if ($a -eq '') { return '""' }
    if ($a -notmatch '[\s"]') { return $a }
    $s = [regex]::Replace($a, '(\\*)"', '$1$1\"')
    $s = [regex]::Replace($s, '(\\+)$', '$1$1')
    return '"' + $s + '"'
}

Write-Svc '=== ATS922 服务启动器 ==='
Write-Svc ("根目录 : {0}" -f $Root)
Write-Svc ("参数   : Port={0} Profile='{1}' Machine='{2}' Driver={3}" -f $Port, $Profile, $Machine, $Driver)
Write-Svc ("PowerShell : {0} ({1})" -f $PSVersionTable.PSVersion, $PSVersionTable.PSEdition)

# ---- 找 Python -------------------------------------------------------------
$Py = $null
foreach ($cand in @('python', 'py')) {
    $c = Get-Command $cand -ErrorAction SilentlyContinue
    if ($c) { $Py = $c.Source; break }
}
if (-not $Py) {
    Write-Svc '[失败] 找不到 Python —— 请先安装 Python 3.9+ 并确保在 PATH 里'
    exit 2
}
Write-Svc ("Python : {0}" -f $Py)

# ---- ① 环境预检 ------------------------------------------------------------
Write-Svc '--- 环境预检 ---'
$pre = Join-Path $Root 'tools\preflight.py'
$preOk = $true
if (Test-Path $pre) {
    # ★★ 抓子进程输出要**两端都设 UTF-8**（实测踩到）：
    #   PowerShell 用 `[Console]::OutputEncoding` 解码**子进程 stdout**；
    #   本机控制台是 GBK，只设一边 ⇒ 日志里中文变 `Ԥ` 那种乱码。必须同时：
    #     ① Python 侧 `PYTHONUTF8=1`；② PowerShell 侧 OutputEncoding=UTF8。
    $prevOutEnc = [Console]::OutputEncoding
    $prevPyUtf8 = $env:PYTHONUTF8
    try {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        $env:PYTHONUTF8 = '1'
        & $Py $pre --driver $Driver 2>&1 | ForEach-Object { Write-Svc ('  ' + $_) }
        if ($LASTEXITCODE -ne 0) { $preOk = $false }
    } finally {
        [Console]::OutputEncoding = $prevOutEnc
        if ($null -eq $prevPyUtf8) { Remove-Item Env:\PYTHONUTF8 -ErrorAction SilentlyContinue }
        else { $env:PYTHONUTF8 = $prevPyUtf8 }
    }
} else {
    Write-Svc '  [警告] 找不到 tools/preflight.py（跳过预检）'
}
if (-not $preOk) {
    # ★ 与 src/main.py 同一口径：**告警不拦截**。
    #   这台设备可能正在跑试验，因为缺个报告库就拒绝开工，代价更大；
    #   但必须让人看得见 —— 日志里留一段显眼的横幅。
    Write-Svc '*** 环境缺必需件：服务仍会启动，但上面缺的能力在本机不可用 ***'
    Write-Svc '*** 修法：pip install -r requirements.txt                        ***'
}

# ---- ② 组装参数 ------------------------------------------------------------
$argList = @('-u', 'src\main.py', '--port', "$Port", '--driver', $Driver, '--host', $BindHost)
if ($Profile) { $argList += @('--profile', $Profile) }
if ($Machine) { $argList += @('--machine', $Machine) }

# ---- ③ 启动 + 崩溃自愈 -----------------------------------------------------
# ★★ 直接起 python，**不绕 cmd.exe**（2026-10-11 自测改掉的一版设计）：
#   原版用 `cmd /c "... >> file 2>&1"`，三个问题逐个都踩到了：
#     ① 跟踪到的是 **cmd 的 PID**，真正干活的是它的**子进程** python
#        ⇒ `service.pid` 指向的不是服务；**杀 cmd 会把 python 变成孤儿**；
#     ② `cmd /c` 对"首尾都是引号"的串有**去引号**规则，本机 Python 在
#        `C:\Program Files\...` ⇒ 被切成 `C:\Program`；
#     ③ 重定向到文件时 Python 按 **locale(GBK)** 写 ⇒ 日志中文乱码。
#   ⇒ 现在：**直接起 python**，输出落盘交给 `src/main.py --log-file`（UTF-8、行缓冲），
#     PID 就是服务本身。三条问题一次消失。
$attempt = 0
$fastCount = 0
do {
    $attempt++
    Write-Svc ("--- 第 {0} 次启动 ---" -f $attempt)

    $childLog = Join-Path $LogDir ('child_{0}_try{1}.log' -f (Get-Date -Format 'yyyyMMdd_HHmmss'), $attempt)
    $thisRun = $argList + @('--log-file', $childLog)
    Write-Svc ("命令   : {0} {1}" -f $Py, (($thisRun | ForEach-Object { Quote-Arg $_ }) -join ' '))
    Write-Svc ("服务输出: {0}" -f (Split-Path $childLog -Leaf))

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Py
    $psi.WorkingDirectory = $Root
    $psi.UseShellExecute = $false
    # ★ 用 .Arguments（字符串），**不是** .ArgumentList —— 见文件头的兼容性约束
    $psi.Arguments = (($thisRun | ForEach-Object { Quote-Arg $_ }) -join ' ')

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        [void]$proc.Start()
    } catch {
        Write-Svc ("[失败] 启动进程出错：{0}" -f $_.Exception.Message)
        exit 2
    }
    Set-Content -LiteralPath (Join-Path $LogDir 'service.pid') -Value $proc.Id -Encoding ASCII
    Write-Svc ("已启动 pid={0}" -f $proc.Id)

    while (-not $proc.HasExited) { Start-Sleep -Milliseconds 500 }
    $sw.Stop()
    $code = $proc.ExitCode
    $alive = [Math]::Round($sw.Elapsed.TotalSeconds, 1)
    Write-Svc ("进程退出，退出码 = {0}，存活 {1} 秒" -f $code, $alive)

    if ($NoSupervise) { break }

    # ★ 退出码 2 = 启动配置问题（见 src/main.py 的 fail-closed 分支：档案不存在 /
    #   active_profile 标记悬空）。这一类**重启没有意义**。
    if ($code -eq 2) {
        Write-Svc '退出码 2 = 启动配置问题（档案不存在 / 标记悬空）⇒ **不自动重启**。'
        Write-Svc '修法：到 P12「设备接入」重新标记档案，或用 -Profile 显式指定。'
        break
    }
    # ★★ 第 29 轮修：**3 = 端口被占**，与上面的"配置问题"分开。
    #   ★ 为什么必须分开（本轮实测踩到）：端口被占原先也返回 2，
    #     于是本脚本把它报成"档案不存在 / 标记悬空" ⇒ **错误的诊断比没有诊断更坏**：
    #     操作员会去 P12 折腾档案，而真正要做的只是停掉旧进程。
    #   ★ 这一类同样**不自动重启** —— 占着端口的是另一个实例，重启多少次都占着。
    if ($code -eq 3) {
        Write-Svc '退出码 3 = **端口被占**（很可能已有一个本系统实例在跑）⇒ **不自动重启**。'
        Write-Svc ("修法：① 先停旧实例（看 logs\service\service.pid，或 Get-NetTCPConnection " +
                   "-LocalPort $Port -State Listen）；或 ② 换端口：-Port 8081。")
        break
    }
    # ★★ 秒退保护（本轮实测踩到"重启风暴"才加的）：
    #   第一次跑这个脚本时，`ArgumentList` 在 PS 5.1 上是 null ⇒ python 以**零参数**
    #   启动（进交互模式、打印 >>> 就退出）⇒ 启动器以为是崩溃 ⇒ **连着重启 20 次**，
    #   日志被刷满、真正的原因（参数没传进去）反而看不见。
    #   ⇒ "起不来"和"跑着跑着崩了"要分开：起不来就**尽早停**，并直接指出看哪份日志。
    if ($alive -lt $FastExitSeconds) {
        $fastCount++
        Write-Svc ("★ 秒退（存活 {0}s < {1}s）：第 {2}/{3} 次" -f $alive, $FastExitSeconds, $fastCount, $MaxFastExit)
        if ($fastCount -ge $MaxFastExit) {
            Write-Svc '★★ 连续秒退 ⇒ **停止重启**。这类问题重启治不好，必须先看原因。'
            Write-Svc ("   请打开这一份看最后几行：{0}" -f $childLog)
            break
        }
    } else {
        $fastCount = 0
    }
    if ($attempt -ge $MaxRestart) {
        Write-Svc ("已达最大重启次数 {0}，停止。请查上面的服务日志定位根因。" -f $MaxRestart)
        break
    }
    # 退避：2,4,6,... 最多 30 秒。★ 不退避会把日志刷爆、把 CPU 占满。
    $wait = [Math]::Min(2 * $attempt, 30)
    Write-Svc ("{0} 秒后重启（第 {1}/{2} 次）" -f $wait, $attempt, $MaxRestart)
    Start-Sleep -Seconds $wait
} while ($true)

Write-Svc '=== 启动器结束 ==='