# Gemini 微信机器人 - 一键启动脚本（带 PID 互斥保护，不干扰 PC 微信）
param([switch]$NoPause, [switch]$SkipVm)
$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$DataDir = Join-Path $Root 'data'
$LogDir = Join-Path $Root 'logs'
$PidFile = Join-Path $DataDir 'bot.pid'
New-Item -ItemType Directory -Force -Path $DataDir, $LogDir | Out-Null

function Port-Open([int]$p) {
    try { $c = New-Object Net.Sockets.TcpClient; $c.Connect('127.0.0.1', $p); $ok = $c.Connected; $c.Close(); return $ok }
    catch { return $false }
}

function Read-DotEnv([string]$path) {
    $map = @{}
    if (-not (Test-Path $path)) { return $map }
    foreach ($line in (Get-Content -Path $path -Encoding UTF8)) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith('#') -or -not $t.Contains('=')) { continue }
        $idx = $t.IndexOf('=')
        $k = $t.Substring(0, $idx).Trim()
        $v = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
        $map[$k] = $v
    }
    return $map
}

function Resolve-Python {
    $candidates = @(
        (Join-Path $Root '.venv\Scripts\python.exe'),
        'F:\zuoc\qq-bot\astrbot-venv\Scripts\python.exe'
    )
    foreach ($p in $candidates) { if (Test-Path $p) { return $p } }
    return 'python'
}

function Resolve-GatewayPython {
    # gateway.py 仅用标准库；避开 .dsh 受限运行时，防止 agy 生图子代理写入 ~/.gemini 报 Access Denied
    foreach ($p in @('F:\ANACONDA\python.exe', 'F:\miniconda\python.exe')) {
        if (Test-Path $p) { return $p }
    }
    $venvPy = Join-Path $Root '.venv\Scripts\python.exe'
    if (Test-Path $venvPy) {
        $cfg = Join-Path $Root '.venv\pyvenv.cfg'
        if (-not ((Test-Path $cfg) -and ((Get-Content $cfg -Raw -ErrorAction SilentlyContinue) -match '\.dsh'))) {
            return $venvPy
        }
    }
    return (Resolve-Python)
}

$envMap = Read-DotEnv (Join-Path $Root '.env')
$channel = if ($envMap['BOT_CHANNEL']) { $envMap['BOT_CHANNEL'] } else { 'ilink' }
$provider = if ($envMap['LLM_PROVIDER']) { $envMap['LLM_PROVIDER'] } else { 'agy_cli' }
$voiceOn = ($envMap['VOICE_ENABLED'] -eq 'true')
$voiceAuto = ($envMap['VOICE_AUTO_START'] -eq 'true')
$vmEnabled = ($envMap['VMWARE_ENABLED'] -eq 'true')
$vmOnly = ($envMap['VMWARE_ONLY'] -ne 'false')
$vmxPath = if ($envMap['VMWARE_VMX']) { $envMap['VMWARE_VMX'] } else { '' }
$vmrunPath = if ($envMap['VMWARE_VMRUN']) { $envMap['VMWARE_VMRUN'] } else { '' }
$vmPass = if ($envMap['VMWARE_PASSWORD']) { $envMap['VMWARE_PASSWORD'] } elseif ($env:VMWARE_PASSWORD_OVERRIDE) { $env:VMWARE_PASSWORD_OVERRIDE } else { '' }
$vmMode = if ($envMap['VMWARE_START_MODE'] -eq 'gui') { 'gui' } else { 'nogui' }
$py = Resolve-Python
$gwPy = Resolve-GatewayPython

Write-Host ''
Write-Host '===== 启动 Gemini 微信机器人 =====' -ForegroundColor Cyan

# 0. 若启用 VMware 虚拟机模式，自动唤醒虚拟机并拉起宿主机跨网桥接网关 (:8142)
if ($vmEnabled) {
    if ($SkipVm) {
        Write-Host '  [跳过] 按要求跳过 VMware 虚拟机唤醒，仅操作宿主机服务' -ForegroundColor DarkGray
    } else {
        $vmCtl = Join-Path $PSScriptRoot 'vmware_ctl.ps1'
        & $vmCtl -Action start -VmxPath $vmxPath -VmrunPath $vmrunPath -VmPassword $vmPass -StartMode $vmMode
    }
    $gwPort = if ($envMap['VOICE_GATEWAY_PORT'] -match '^\d+$') { [int]$envMap['VOICE_GATEWAY_PORT'] } else { 8142 }
    if (-not (Port-Open $gwPort)) {
        $gwScript = Join-Path $Root 'bot\voice\gateway.py'
        $gwLog = Join-Path $LogDir 'gateway.log'
        $gwErr = Join-Path $LogDir 'gateway.err.log'
        Start-Process -FilePath $gwPy -ArgumentList "`"$gwScript`"", '--port', "$gwPort" -WorkingDirectory $Root `
            -WindowStyle Hidden -RedirectStandardOutput $gwLog -RedirectStandardError $gwErr
        Set-Content -Path (Join-Path $DataDir 'gateway_started.flag') -Value "$gwPort" -Encoding ASCII
        Write-Host "  [启动] 宿主机跨网网关 (0.0.0.0:$gwPort) 已拉起（agy 聊天 + Breeze/RVC 语音桥接）" -ForegroundColor Green
    } else {
        Write-Host "  [就绪] 宿主机跨网网关 (:$gwPort) 已在运行" -ForegroundColor Green
    }
}

# 1. 宿主机主进程互斥检查（当 VMWARE_ENABLED=true 且 VMWARE_ONLY=true 时跳过宿主机 main.py）
if ($vmEnabled -and $vmOnly) {
    Write-Host '  [模式] 当前为 VMware 虚拟机托管模式（机器人由虚拟机内自动运行）' -ForegroundColor DarkGray
} else {
    $runningPid = 0
    if (Test-Path $PidFile) {
        $rawPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($rawPid -match '^\d+$') {
            $proc = Get-Process -Id ([int]$rawPid) -ErrorAction SilentlyContinue
            if ($proc) { $runningPid = [int]$rawPid }
        }
    }
    if ($runningPid -gt 0) {
        Write-Host "  [跳过] 机器人已在运行中 (PID: $runningPid)" -ForegroundColor Yellow
    } else {
        $env:PYTHONUTF8 = '1'
        $env:PYTHONIOENCODING = 'utf-8'
        $stdoutLog = Join-Path $LogDir 'stdout.log'
        $stderrLog = Join-Path $LogDir 'stderr.log'
        $mainPy = Join-Path $Root 'main.py'
        $p = Start-Process -FilePath $py -ArgumentList "`"$mainPy`"" -WorkingDirectory $Root `
            -WindowStyle Hidden -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog -PassThru
        Set-Content -Path $PidFile -Value $p.Id -Encoding ASCII
        Write-Host "  [启动] 机器人主进程已拉起 (PID: $($p.Id)) | 通道: $channel | 引擎: $provider" -ForegroundColor Green
    }
}

# 2. 按需拉起本机音频模型服务（复用 F:\zuoc\qq-bot 的 Breeze TTS 与 RVC，全程后台隐藏无弹窗）
$qhStart = 1; $qhEnd = 8
$vConfPath = Join-Path $Root 'config\voice_style.json'
if (Test-Path $vConfPath) {
    try {
        $vj = Get-Content $vConfPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($vj.quiet_hours -and $vj.quiet_hours.Count -eq 2) { $qhStart = [int]$vj.quiet_hours[0]; $qhEnd = [int]$vj.quiet_hours[1] }
    } catch {}
}
$curH = (Get-Date).Hour
$night = if ($qhStart -gt $qhEnd) { ($curH -ge $qhStart -or $curH -lt $qhEnd) } else { ($curH -ge $qhStart -and $curH -lt $qhEnd) }
$audOverride = ''
$audFlag = Join-Path $DataDir 'audio_override.flag'
if (Test-Path $audFlag) {
    $rawOv = (Get-Content $audFlag -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawOv) {
        $ovParts = $rawOv.Trim().Split('|')
        $ovMode = $ovParts[0].ToLower()
        $ovExpired = $false
        if ($ovParts.Count -ge 2 -and $ovParts[1] -match '^\d+$') {
            $nowUnix = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            if ($nowUnix -gt [int64]$ovParts[1]) {
                Remove-Item $audFlag -Force -ErrorAction SilentlyContinue
                $ovExpired = $true
            }
        }
        if (-not $ovExpired -and $ovMode -in @('on', 'off')) { $audOverride = $ovMode }
    }
}
if ($voiceOn -and $voiceAuto) {
    if ($audOverride -eq 'off') {
        Write-Host '  [跳过] 当前处于手动「休眠省显存」模式，不拉起音频模型' -ForegroundColor DarkGray
    } elseif ($night -and $audOverride -ne 'on') {
        Write-Host ("  [跳过] 当前夜间时段 ({0:D2}:00-{1:D2}:00)，不拉起音频模型省显存" -f $qhStart, $qhEnd) -ForegroundColor DarkGray
    } else {
        if (-not (Port-Open 8137)) {
            $bExe = 'F:\zuoc\qq-bot\breeze\bin\breeze-tts-2-v0.1.3-windows-x64-vulkan\breeze-server.exe'
            $bModel = 'F:\zuoc\qq-bot\breeze\models\breeze-tts-2-q8_0.gguf'
            $bVoices = 'F:\zuoc\qq-bot\breeze\voices'
            $bDir = 'F:\zuoc\qq-bot\breeze'
            if ((Test-Path $bExe) -and (Test-Path $bModel)) {
                $bArgs = "`"$bModel`" --host 127.0.0.1 --port 8137 --voices-dir `"$bVoices`" --ws-port -1 --webui"
                Start-Process -FilePath $bExe -ArgumentList $bArgs -WorkingDirectory $bDir `
                    -WindowStyle Hidden -RedirectStandardOutput (Join-Path $LogDir 'breeze.log') -RedirectStandardError (Join-Path $LogDir 'breeze.err.log')
                Set-Content -Path (Join-Path $DataDir 'breeze_started.flag') -Value '1' -Encoding ASCII
                Write-Host '  [启动] Breeze TTS (:8137) 已后台隐藏加载并预热（无弹窗）...' -ForegroundColor Cyan
                for ($i = 0; $i -lt 45; $i++) {
                    if (Port-Open 8137) { break }
                    Start-Sleep -Seconds 1
                }
            } elseif (Test-Path 'F:\zuoc\qq-bot\breeze\start-breeze.cmd') {
                Start-Process -FilePath 'F:\zuoc\qq-bot\breeze\start-breeze.cmd' -WindowStyle Hidden
                Set-Content -Path (Join-Path $DataDir 'breeze_started.flag') -Value '1' -Encoding ASCII
                Write-Host '  [启动] Breeze TTS (:8137) 已后台隐藏加载并预热...' -ForegroundColor Cyan
                for ($i = 0; $i -lt 45; $i++) {
                    if (Port-Open 8137) { break }
                    Start-Sleep -Seconds 1
                }
            }
        } else {
            Write-Host '  [就绪] Breeze TTS (:8137) 已在运行' -ForegroundColor Green
        }
        if (-not (Port-Open 8141)) {
            $rvcSrv = Join-Path $Root 'bot\voice\rvc_server.py'
            if (-not (Test-Path $rvcSrv)) { $rvcSrv = 'F:\zuoc\qq-bot\rvc_tts_server.py' }
            $rvcPy = 'F:\rvc\RVC20240604Nvidia\RVC20240604Nvidia\runtime\python.exe'
            $rvcModel = if ($envMap['VOICE_RVC_MODEL']) { $envMap['VOICE_RVC_MODEL'] } else { 'F:\rvc\RVC20240604Nvidia\Nv Sheng\tianmei\tianmei.pth' }
            if ((Test-Path $rvcSrv) -and (Test-Path $rvcPy) -and (Test-Path $rvcModel)) {
                Start-Process -FilePath $rvcPy -ArgumentList "`"$rvcSrv`"", '--model', "`"$rvcModel`"", '--port', '8141' -WorkingDirectory $Root `
                    -WindowStyle Hidden -RedirectStandardOutput (Join-Path $LogDir 'rvc.log') -RedirectStandardError (Join-Path $LogDir 'rvc.err.log')
                Set-Content -Path (Join-Path $DataDir 'rvc_started.flag') -Value '1' -Encoding ASCII
                Write-Host ("  [启动] RVC 多音色热切换服务 (:8141 | 默认 {0}) 正在后台隐藏加载..." -f (Split-Path $rvcModel -Leaf)) -ForegroundColor Cyan
            }
        } else {
            Write-Host '  [就绪] RVC 换声服务 (:8141) 已在运行' -ForegroundColor Green
        }
    }
}

# 2.5 拉起宿主机后台看门狗（每 15 秒巡检网关/Breeze/RVC/主进程，挂了或卡死自动隐藏拉起）
$wdScript = Join-Path $PSScriptRoot 'watchdog.ps1'
$wdPidFile = Join-Path $DataDir 'watchdog.pid'
$wdStopFlag = Join-Path $DataDir 'watchdog.stop'
Remove-Item $wdStopFlag -Force -ErrorAction SilentlyContinue
$wdAlive = $false
if (Test-Path $wdPidFile) {
    $rawWd = (Get-Content $wdPidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawWd -match '^\d+$' -and (Get-Process -Id ([int]$rawWd) -ErrorAction SilentlyContinue)) { $wdAlive = $true }
}
if ($wdAlive) {
    Write-Host "  [就绪] 宿主机后台看门狗已在运行 (PID: $rawWd)" -ForegroundColor Green
} elseif (Test-Path $wdScript) {
    $wp = Start-Process -FilePath 'powershell.exe' -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', "`"$wdScript`"" `
        -WorkingDirectory $Root -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir 'watchdog.stdout.log') `
        -RedirectStandardError (Join-Path $LogDir 'watchdog.stderr.log') -PassThru
    Set-Content -Path $wdPidFile -Value $wp.Id -Encoding ASCII
    Write-Host "  [启动] 宿主机后台看门狗已拉起 (PID: $($wp.Id) | 日志: logs\watchdog.log)" -ForegroundColor Green
}

# 3. 若使用 ilink 且尚未登录，等待生成扫码图片并自动打开
$stateFile = Join-Path $DataDir 'ilink_state.json'
$qrFile = Join-Path $DataDir 'weixin_login_qr.png'
$hasToken = $false
if (Test-Path $stateFile) {
    try { $st = Get-Content $stateFile -Raw | ConvertFrom-Json; $hasToken = [bool]$st.token } catch {}
}
if (-not ($vmEnabled -and $vmOnly) -and $channel -eq 'ilink' -and -not $hasToken) {
    Write-Host '  [扫码] 首次登录，正在等待生成个人微信二维码...' -ForegroundColor Cyan
    for ($i = 0; $i -lt 15; $i++) {
        if (Test-Path $qrFile) {
            Start-Process $qrFile
            Write-Host "  [提示] 已打开二维码 $qrFile，请用手机微信扫码确认登录" -ForegroundColor Green
            break
        }
        Start-Sleep -Seconds 1
    }
}

Write-Host ''
Write-Host "  日志文件 : $(Join-Path $LogDir 'bot.log')" -ForegroundColor DarkGray
Write-Host "  人设文件 : $(Join-Path $Root 'config\persona.md')（修改后自动生效）" -ForegroundColor DarkGray
Write-Host '  停止方式 : 双击「停止机器人.bat」' -ForegroundColor DarkGray
Write-Host ''
if (-not $NoPause -and $Host.Name -eq 'ConsoleHost') { Read-Host '按回车关闭窗口（机器人继续在后台运行）' | Out-Null }
