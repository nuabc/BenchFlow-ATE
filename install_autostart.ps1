# =============================================================================
# BenchFlow ATE 测控平台 —— 开机自启注册 / 注销
#
# ★ 编码约束：本文件**必须保存为 UTF-8 带 BOM**（Windows PowerShell 5.1 读无 BOM 的
#   文件会按 ANSI 解析 ⇒ 中文乱码 ⇒ 解析直接失败）。详见 run_service.ps1 文件头。
#
# ★★ 为什么有这个脚本（2026-10-11，第 28 轮完整审查的产出）：
#   在此之前只能**手工** `python src/main.py`。车间电脑重启之后，**没有人会去敲那行命令**
#   —— 而这不是"操作员忘了"，是**交付物缺了一件**。
#
# 用法（**注册到当前用户**，不需要管理员）：
#   powershell -ExecutionPolicy Bypass -File install_autostart.ps1
#   powershell -ExecutionPolicy Bypass -File install_autostart.ps1 -Port 8081 -Profile demo-dc-bench -Machine M4
#   powershell -ExecutionPolicy Bypass -File install_autostart.ps1 -WhatIfOnly      # 只看会做什么，不注册
#
# 注销：
#   powershell -ExecutionPolicy Bypass -File install_autostart.ps1 -Uninstall
#
# 查看/手动跑一次：
#   Get-ScheduledTask -TaskName 'ATS922-Service' | Get-ScheduledTaskInfo
#   Start-ScheduledTask -TaskName 'ATS922-Service'
#
# ★ 为什么用"计划任务(AtLogOn)"而不是"Windows 服务"或 shell:startup：
#   · **服务**：需要管理员注册，且服务会话里拿不到交互式桌面 —— 而本系统是**给人看的
#     网页界面**，服务化会让"开机就能看到屏幕"这件事变形；
#   · **shell:startup**：登录才跑、没有失败重试也没有状态可查；
#   · **计划任务**：当前用户就能注册、开机登录即起、可查"上次运行结果/下次运行时间"，
#     而且它跑 `run_service.ps1`（自带预检 + 崩溃自愈）—— 三者叠加正好覆盖
#     "重启后没人敲命令"与"进程死了没人知道"这两个现场真问题。
# =============================================================================
[CmdletBinding()]
param(
    [int]    $Port     = 8080,
    [string] $Profile  = '',
    [string] $Machine  = '',
    [ValidateSet('simulated', 'modbus_rtu', 'opcua')]
    [string] $Driver   = 'simulated',
    [string] $TaskName = 'ATS922-Service',
    [switch] $Uninstall,
    [switch] $WhatIfOnly
)

$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
if (-not $Root) { $Root = (Get-Location).Path }
$runner = Join-Path $Root 'run_service.ps1'

# ---------- 注销 -------------------------------------------------------------
if ($Uninstall) {
    $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $t) { Write-Host ("  没有名为 {0} 的计划任务（无需注销）" -f $TaskName); exit 0 }
    if ($WhatIfOnly) { Write-Host ("  [WhatIf] 会注销计划任务 {0}" -f $TaskName); exit 0 }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host ("  已注销计划任务 {0}" -f $TaskName)
    exit 0
}

# ---------- 注册前自检 -------------------------------------------------------
if (-not (Test-Path $runner)) {
    Write-Host ("[失败] 找不到 {0} —— 自启任务要跑的就是它" -f $runner)
    exit 2
}
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path $psExe)) { $psExe = 'powershell.exe' }

# 把要跑的命令行拼出来（参数含空格时用引号，与 run_service.ps1 同一套纪律）
$argParts = @('-ExecutionPolicy', 'Bypass', '-NoProfile', '-File', ('"' + $runner + '"'),
              '-Port', "$Port", '-Driver', $Driver)
if ($Profile) { $argParts += @('-Profile', ('"' + $Profile + '"')) }
if ($Machine) { $argParts += @('-Machine', ('"' + $Machine + '"')) }
$argText = $argParts -join ' '

Write-Host '=== ATS922 开机自启注册 ==='
Write-Host ("  任务名   : {0}" -f $TaskName)
Write-Host ("  触发     : 用户登录时（当前用户）")
Write-Host ("  程序     : {0}" -f $psExe)
Write-Host ("  参数     : {0}" -f $argText)
Write-Host ("  工作目录 : {0}" -f $Root)

if ($WhatIfOnly) { Write-Host '  [WhatIf] 未实际注册。去掉 -WhatIfOnly 才会注册。'; exit 0 }

# ---------- 注册 -------------------------------------------------------------
$action = New-ScheduledTaskAction -Execute $psExe -Argument $argText -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn
# ★ 不设 ExecutionTimeLimit：那是"到点就杀掉"的语义，而这是**常驻服务**，
#   设了它会在几小时后被系统杀掉（这类"跑到一半被干掉"最难查）。
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$settings.ExecutionTimeLimit = [TimeSpan]::Zero      # 0 = 不限时

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host ("  已存在同名任务 ⇒ 先注销旧的再注册（避免参数残留）")
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description 'BenchFlow ATE 测控平台 Web 服务（带环境预检与崩溃自愈）' | Out-Null

$info = Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo
Write-Host ''
Write-Host '  已注册。核对：'
Write-Host ("    状态        : {0}" -f (Get-ScheduledTask -TaskName $TaskName).State)
Write-Host ("    下次运行    : {0}" -f $info.NextRunTime)
Write-Host ''
Write-Host '  ★ 现在可以立刻试跑一次（不必等重启）：'
Write-Host ("      Start-ScheduledTask -TaskName {0}" -f $TaskName)
Write-Host ("    然后看日志：{0}" -f (Join-Path $Root 'logs\service'))
Write-Host ("  ★ 取消自启：powershell -File install_autostart.ps1 -Uninstall")