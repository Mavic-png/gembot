# Gemini 微信机器人 - 一键停止脚本（仅停止本目录进程，绝不影响 PC 微信与 QQ 机器人）
param([switch]$StopAudio, [switch]$NoPause, [switch]$SkipVm, [switch]$KeepAudio)
$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$DataDir = Join-Path $Root 'data'
$PidFile = Join-Path $DataDir 'bot.pid'

function Port-Owner([int]$p) {
    $c = Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return [int]$c.OwningProcess } else { return 0 }
}

Write-Host ''
Write-Host '===== 停止 Gemini 微信机器人 =====' -ForegroundColor Cyan

# 0. 优先停止宿主机看门狗，防止停服过程中把服务重新拉起
$wdPidFile = Join-Path $DataDir 'watchdog.pid'
$wdStopFlag = Join-Path $DataDir 'watchdog.stop'
Set-Content -Path $wdStopFlag -Value '1' -Encoding ASCII
if (Test-Path $wdPidFile) {
    $rawWd = (Get-Content $wdPidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawWd -match '^\d+$') {
        $wdProc = Get-Process -Id ([int]$rawWd) -ErrorAction SilentlyContinue
        if ($wdProc) {
            Stop-Process -Id $wdProc.Id -Force -ErrorAction SilentlyContinue
            Write-Host "  [停止] 宿主机后台看门狗 (PID: $($wdProc.Id))" -ForegroundColor Yellow
        }
    }
    Remove-Item $wdPidFile -Force -ErrorAction SilentlyContinue
}
$wdMatch = [Regex]::Escape((Join-Path $PSScriptRoot 'watchdog.ps1'))
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match $wdMatch } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# 若启用了 VMware 模式，优先挂起虚拟机（保存微信登录态并立刻释放 4GB 内存）
$envFile = Join-Path $Root '.env'
if (Test-Path $envFile) {
    $envMap = @{}
    foreach ($line in (Get-Content -Path $envFile -Encoding UTF8)) {
        $t = $line.Trim()
        if ($t -and -not $t.StartsWith('#') -and $t.Contains('=')) {
            $idx = $t.IndexOf('=')
            $envMap[$t.Substring(0, $idx).Trim()] = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
        }
    }
    if ($envMap['VMWARE_ENABLED'] -eq 'true') {
        if ($SkipVm) {
            Write-Host '  [跳过] 按要求保持 VMware 虚拟机运行，仅停止宿主机服务' -ForegroundColor DarkGray
        } else {
            $vmPass = if ($envMap['VMWARE_PASSWORD']) { $envMap['VMWARE_PASSWORD'] } elseif ($env:VMWARE_PASSWORD_OVERRIDE) { $env:VMWARE_PASSWORD_OVERRIDE } else { '' }
            $vmCtl = Join-Path $PSScriptRoot 'vmware_ctl.ps1'
            & $vmCtl -Action suspend -VmxPath ($envMap['VMWARE_VMX'] + '') -VmrunPath ($envMap['VMWARE_VMRUN'] + '') -VmPassword $vmPass
        }
    }
}

$stopped = $false
if (Test-Path $PidFile) {
    $rawPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawPid -match '^\d+$') {
        $proc = Get-Process -Id ([int]$rawPid) -ErrorAction SilentlyContinue
        if ($proc) {
            Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
            Write-Host "  [停止] 机器人主进程 (PID: $($proc.Id))" -ForegroundColor Yellow
            $stopped = $true
        }
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

# 按命令行精准兜底（严格只匹配本目录的 main.py，绝不误伤其他项目）
$mainMatch = [Regex]::Escape((Join-Path $Root 'main.py'))
$extra = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match $mainMatch }
foreach ($e in $extra) {
    Stop-Process -Id $e.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "  [停止] 残留主进程 (PID: $($e.ProcessId))" -ForegroundColor Yellow
    $stopped = $true
}
if (-not $stopped) {
    Write-Host '  [跳过] 机器人当前未运行' -ForegroundColor DarkGray
}

# 音频服务安全收尾：仅当 QQ 机器人(6185)没在跑，且由本脚本拉起或显式指定 -StopAudio 时才停
$qqAlive = (Port-Owner 6185) -gt 0
$breezeFlag = Join-Path $DataDir 'breeze_started.flag'
$rvcFlag = Join-Path $DataDir 'rvc_started.flag'

if ($KeepAudio) {
    Write-Host '  [保留] 保持 Breeze/RVC 音频模型常驻显存，省去重新加载' -ForegroundColor DarkGray
} else {
    if ($StopAudio -or (-not $qqAlive -and (Test-Path $breezeFlag))) {
        $p8137 = Port-Owner 8137
        if ($p8137 -gt 0) {
            Stop-Process -Id $p8137 -Force -ErrorAction SilentlyContinue
            Write-Host '  [停止] Breeze TTS (:8137)' -ForegroundColor Yellow
        }
        Remove-Item $breezeFlag -Force -ErrorAction SilentlyContinue
    }
    if ($StopAudio -or (-not $qqAlive -and (Test-Path $rvcFlag))) {
        $p8141 = Port-Owner 8141
        if ($p8141 -gt 0) {
            Stop-Process -Id $p8141 -Force -ErrorAction SilentlyContinue
            Write-Host '  [停止] RVC 换声服务 (:8141)' -ForegroundColor Yellow
        }
        Remove-Item $rvcFlag -Force -ErrorAction SilentlyContinue
    }
    $p8143 = Port-Owner 8143
    if ($p8143 -gt 0 -and ($StopAudio -or (-not $qqAlive))) {
        Stop-Process -Id $p8143 -Force -ErrorAction SilentlyContinue
        Write-Host '  [停止] Roformer 人声分离热驻留 (:8143)' -ForegroundColor Yellow
    }
}
$gwFlag = Join-Path $DataDir 'gateway_started.flag'
$gwPort = 8142
if (Test-Path $gwFlag) {
    $rawP = (Get-Content $gwFlag -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawP -match '^\d+$') { $gwPort = [int]$rawP }
}
$pGw = Port-Owner $gwPort
if ($pGw -gt 0) {
    Stop-Process -Id $pGw -Force -ErrorAction SilentlyContinue
    Write-Host "  [停止] 宿主机跨网网关 (:$gwPort)" -ForegroundColor Yellow
}
# 同步清理网关拉起的沙箱常驻 agy.exe，防止强杀网关后留下孤儿进程
Get-CimInstance Win32_Process -Filter "Name='agy.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'agy_sandbox' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Remove-Item $gwFlag -Force -ErrorAction SilentlyContinue

Write-Host ''
Write-Host '已安全停止。你的 PC 微信与其他服务均不受影响。' -ForegroundColor Cyan
Write-Host ''
if (-not $NoPause -and $Host.Name -eq 'ConsoleHost') { Read-Host '按回车关闭' | Out-Null }
