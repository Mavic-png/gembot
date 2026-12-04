# Gemini 微信机器人 - 宿主机后台看门狗（自动拉起挂掉的网关/Breeze/RVC/主进程，全程隐藏无弹窗）
param([int]$IntervalSec = 15)
$ErrorActionPreference = 'Continue'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$DataDir = Join-Path $Root 'data'
$LogDir = Join-Path $Root 'logs'
$WdPidFile = Join-Path $DataDir 'watchdog.pid'
$StopFlag = Join-Path $DataDir 'watchdog.stop'
$WdLog = Join-Path $LogDir 'watchdog.log'
New-Item -ItemType Directory -Force -Path $DataDir, $LogDir | Out-Null

function Write-WdLog([string]$msg) {
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    Add-Content -Path $WdLog -Value "[$ts] $msg" -Encoding UTF8 -ErrorAction SilentlyContinue
    if ((Test-Path $WdLog) -and ((Get-Item $WdLog).Length -gt 2MB)) {
        Move-Item -Path $WdLog -Destination "$WdLog.old" -Force -ErrorAction SilentlyContinue
    }
}

function Port-Owner([int]$p) {
    $c = Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return [int]$c.OwningProcess } else { return 0 }
}

function Http-Ok([string]$url, [int]$timeoutSec = 4) {
    try {
        $req = [System.Net.WebRequest]::Create($url)
        $req.Timeout = $timeoutSec * 1000
        $req.Method = 'GET'
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        return ($code -ge 200 -and $code -lt 500)
    } catch [System.Net.WebException] {
        if ($_.Exception.Response) {
            $code = [int]$_.Exception.Response.StatusCode
            $_.Exception.Response.Close()
            return ($code -ge 200 -and $code -lt 500)
        }
        return $false
    } catch { return $false }
}

function Read-DotEnv([string]$path) {
    $map = @{}
    if (-not (Test-Path $path)) { return $map }
    foreach ($line in (Get-Content -Path $path -Encoding UTF8)) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith('#') -or -not $t.Contains('=')) { continue }
        $idx = $t.IndexOf('=')
        $map[$t.Substring(0, $idx).Trim()] = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
    }
    return $map
}

function Resolve-Python {
    foreach ($p in @((Join-Path $Root '.venv\Scripts\python.exe'), 'F:\zuoc\qq-bot\astrbot-venv\Scripts\python.exe')) {
        if (Test-Path $p) { return $p }
    }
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

function Is-QuietHours([string]$rootDir) {
    $s = 1; $e = 8
    $vf = Join-Path $rootDir 'config\voice_style.json'
    if (Test-Path $vf) {
        try {
            $j = Get-Content $vf -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($j.quiet_hours -and $j.quiet_hours.Count -eq 2) { $s = [int]$j.quiet_hours[0]; $e = [int]$j.quiet_hours[1] }
        } catch {}
    }
    $h = (Get-Date).Hour
    if ($s -gt $e) { return ($h -ge $s -or $h -lt $e) }
    return ($h -ge $s -and $h -lt $e)
}

function Get-AudioOverride([string]$dataDir) {
    $f = Join-Path $dataDir 'audio_override.flag'
    if (-not (Test-Path $f)) { return '' }
    $raw = (Get-Content $f -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $raw) { return '' }
    $parts = $raw.Trim().Split('|')
    $mode = $parts[0].ToLower()
    if ($parts.Count -ge 2 -and $parts[1] -match '^\d+$') {
        $nowUnix = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        if ($nowUnix -gt [int64]$parts[1]) {
            Remove-Item $f -Force -ErrorAction SilentlyContinue
            return ''
        }
    }
    if ($mode -in @('on', 'off')) { return $mode }
    return ''
}

$hist = @{ gateway = @(); breeze = @(); rvc = @(); main = @() }
$fails = @{ gateway = 0; breeze = 0; rvc = 0 }
$graceUntil = @{ gateway = (Get-Date); breeze = (Get-Date); rvc = (Get-Date) }

function Can-Restart([string]$name) {
    $now = Get-Date
    if ($now -lt $graceUntil[$name]) { return $false }
    $recent = @($hist[$name] | Where-Object { ($now - $_).TotalSeconds -lt 600 })
    $hist[$name] = $recent
    if ($recent.Count -ge 5) {
        Write-WdLog "[警告] $name 10分钟内已重启5次，暂停拉起120秒防刷屏"
        $graceUntil[$name] = $now.AddSeconds(120)
        return $false
    }
    $hist[$name] = @($recent + $now)
    return $true
}

function Start-BreezeHidden {
    $bExe = 'F:\zuoc\qq-bot\breeze\bin\breeze-tts-2-v0.1.3-windows-x64-vulkan\breeze-server.exe'
    $bModel = 'F:\zuoc\qq-bot\breeze\models\breeze-tts-2-q8_0.gguf'
    $bVoices = 'F:\zuoc\qq-bot\breeze\voices'
    $bDir = 'F:\zuoc\qq-bot\breeze'
    if ((Test-Path $bExe) -and (Test-Path $bModel)) {
        $bArgs = "`"$bModel`" --host 127.0.0.1 --port 8137 --voices-dir `"$bVoices`" --ws-port -1 --webui"
        Start-Process -FilePath $bExe -ArgumentList $bArgs -WorkingDirectory $bDir `
            -WindowStyle Hidden -RedirectStandardOutput (Join-Path $LogDir 'breeze.log') -RedirectStandardError (Join-Path $LogDir 'breeze.err.log')
    } elseif (Test-Path 'F:\zuoc\qq-bot\breeze\start-breeze.cmd') {
        Start-Process -FilePath 'F:\zuoc\qq-bot\breeze\start-breeze.cmd' -WindowStyle Hidden
    } else { return }
    Set-Content -Path (Join-Path $DataDir 'breeze_started.flag') -Value '1' -Encoding ASCII
    $graceUntil['breeze'] = (Get-Date).AddSeconds(60)
    Write-WdLog '[拉起] Breeze TTS (:8137) 已在后台隐藏重启'
}

function Start-RvcHidden($envMap) {
    $rvcSrv = Join-Path $Root 'bot\voice\rvc_server.py'
    $rvcPy = 'F:\rvc\RVC20240604Nvidia\RVC20240604Nvidia\runtime\python.exe'
    $rvcModel = if ($envMap['VOICE_RVC_MODEL']) { $envMap['VOICE_RVC_MODEL'] } else { 'F:\rvc\RVC20240604Nvidia\Nv Sheng\tianmei\tianmei.pth' }
    if (-not ((Test-Path $rvcSrv) -and (Test-Path $rvcPy) -and (Test-Path $rvcModel))) { return }
    Start-Process -FilePath $rvcPy -ArgumentList "`"$rvcSrv`"", '--model', "`"$rvcModel`"", '--port', '8141' -WorkingDirectory $Root `
        -WindowStyle Hidden -RedirectStandardOutput (Join-Path $LogDir 'rvc.log') -RedirectStandardError (Join-Path $LogDir 'rvc.err.log')
    Set-Content -Path (Join-Path $DataDir 'rvc_started.flag') -Value '1' -Encoding ASCII
    $graceUntil['rvc'] = (Get-Date).AddSeconds(60)
    Write-WdLog '[拉起] RVC 多音色服务 (:8141) 已在后台隐藏重启'
}

function Start-GatewayHidden([string]$py, [int]$port) {
    $gwScript = Join-Path $Root 'bot\voice\gateway.py'
    Start-Process -FilePath $py -ArgumentList "`"$gwScript`"", '--port', "$port" -WorkingDirectory $Root `
        -WindowStyle Hidden -RedirectStandardOutput (Join-Path $LogDir 'gateway.log') -RedirectStandardError (Join-Path $LogDir 'gateway.err.log')
    Set-Content -Path (Join-Path $DataDir 'gateway_started.flag') -Value "$port" -Encoding ASCII
    $graceUntil['gateway'] = (Get-Date).AddSeconds(20)
    Write-WdLog "[拉起] 宿主机跨网网关 (:$port) 已在后台隐藏重启"
}

Set-Content -Path $WdPidFile -Value $PID -Encoding ASCII
Write-WdLog "[看门狗] 已启动 (PID: $PID, 巡检间隔: ${IntervalSec}s)"

while ($true) {
    if (Test-Path $StopFlag) { Write-WdLog '[看门狗] 收到停止信号，退出'; break }
    $envMap = Read-DotEnv (Join-Path $Root '.env')
    $py = Resolve-Python
    $gwPy = Resolve-GatewayPython
    $vmEnabled = ($envMap['VMWARE_ENABLED'] -eq 'true')
    $vmOnly = ($envMap['VMWARE_ONLY'] -ne 'false')
    $voiceOn = ($envMap['VOICE_ENABLED'] -eq 'true')
    $voiceAuto = ($envMap['VOICE_AUTO_START'] -eq 'true')
    $gwPort = if ($envMap['VOICE_GATEWAY_PORT'] -match '^\d+$') { [int]$envMap['VOICE_GATEWAY_PORT'] } else { 8142 }

    # 1. 守护宿主机跨网网关 (:8142)
    if ($vmEnabled) {
        $gwPid = Port-Owner $gwPort
        if ($gwPid -eq 0) {
            $fails['gateway'] = 0
            if (Can-Restart 'gateway') { Start-GatewayHidden $gwPy $gwPort }
        } elseif (-not (Http-Ok "http://127.0.0.1:$gwPort/health" 4)) {
            $fails['gateway']++
            if ($fails['gateway'] -ge 3 -and (Can-Restart 'gateway')) {
                Write-WdLog "[异常] 跨网网关 (:$gwPort PID=$gwPid) 连续无响应，强制重启"
                Stop-Process -Id $gwPid -Force -ErrorAction SilentlyContinue
                Get-CimInstance Win32_Process -Filter "Name='agy.exe'" -ErrorAction SilentlyContinue |
                    Where-Object { $_.CommandLine -match 'agy_sandbox' } |
                    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
                Start-Sleep -Seconds 1
                Start-GatewayHidden $gwPy $gwPort
                $fails['gateway'] = 0
            }
        } else { $fails['gateway'] = 0 }
    }

    # 2. 守护宿主机主进程（非纯虚拟机模式时）
    if (-not ($vmEnabled -and $vmOnly)) {
        $pidFile = Join-Path $DataDir 'bot.pid'
        $alive = $false
        if (Test-Path $pidFile) {
            $raw = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
            if ($raw -match '^\d+$' -and (Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue)) { $alive = $true }
        }
        if (-not $alive -and (Can-Restart 'main')) {
            $env:PYTHONUTF8 = '1'; $env:PYTHONIOENCODING = 'utf-8'
            $p = Start-Process -FilePath $py -ArgumentList "`"$(Join-Path $Root 'main.py')`"" -WorkingDirectory $Root `
                -WindowStyle Hidden -RedirectStandardOutput (Join-Path $LogDir 'stdout.log') -RedirectStandardError (Join-Path $LogDir 'stderr.log') -PassThru
            Set-Content -Path $pidFile -Value $p.Id -Encoding ASCII
            Write-WdLog "[拉起] 宿主机主进程 main.py (PID: $($p.Id))"
        }
    }

    # 3. 守护 Breeze TTS (:8137) 与 RVC (:8141)（夜间 01:00-08:00 主动关闭省显存，支持 /host audio 临时覆盖）
    if ($voiceOn -and $voiceAuto) {
        $audOverride = Get-AudioOverride $DataDir
        $wantAudioOff = if ($audOverride -eq 'on') { $false } elseif ($audOverride -eq 'off') { $true } else { Is-QuietHours $Root }
        if ($wantAudioOff) {
            $qqAlive = (Port-Owner 6185) -gt 0
            $bFlag = Join-Path $DataDir 'breeze_started.flag'
            $rFlag = Join-Path $DataDir 'rvc_started.flag'
            $bPid = Port-Owner 8137
            $rPid = Port-Owner 8141
            if ($bPid -gt 0 -and (-not $qqAlive)) {
                Stop-Process -Id $bPid -Force -ErrorAction SilentlyContinue
                Remove-Item $bFlag -Force -ErrorAction SilentlyContinue
                $fails['breeze'] = 0
                Write-WdLog "[夜间节能] 进入静音时段，已自动关闭 Breeze TTS (:8137 PID=$bPid) 释放显存"
            }
            if ($rPid -gt 0 -and (-not $qqAlive)) {
                Stop-Process -Id $rPid -Force -ErrorAction SilentlyContinue
                Remove-Item $rFlag -Force -ErrorAction SilentlyContinue
                $fails['rvc'] = 0
                Write-WdLog "[夜间节能] 进入静音时段，已自动关闭 RVC (:8141 PID=$rPid) 释放显存"
            }
            $roPid = Port-Owner 8143
            if ($roPid -gt 0 -and (-not $qqAlive)) {
                Stop-Process -Id $roPid -Force -ErrorAction SilentlyContinue
                Write-WdLog "[夜间节能] 进入静音时段，已自动关闭 Roformer 热驻留 (:8143 PID=$roPid) 释放显存"
            }
        } else {
            $bPid = Port-Owner 8137
            if ($bPid -eq 0) {
                $fails['breeze'] = 0
                if (Can-Restart 'breeze') { Start-BreezeHidden }
            } elseif (-not (Http-Ok 'http://127.0.0.1:8137/' 4)) {
                $fails['breeze']++
                if ($fails['breeze'] -ge 3 -and (Can-Restart 'breeze')) {
                    Write-WdLog "[异常] Breeze TTS (:8137 PID=$bPid) 连续卡死，强制隐藏重启"
                    Stop-Process -Id $bPid -Force -ErrorAction SilentlyContinue
                    Start-Sleep -Seconds 2
                    Start-BreezeHidden
                    $fails['breeze'] = 0
                }
            } else { $fails['breeze'] = 0 }

            if ((Port-Owner 8137) -gt 0) {
                $rPid = Port-Owner 8141
                if ($rPid -eq 0) {
                    $fails['rvc'] = 0
                    if (Can-Restart 'rvc') { Start-RvcHidden $envMap }
                } elseif (-not (Http-Ok 'http://127.0.0.1:8141/health' 4)) {
                    $fails['rvc']++
                    if ($fails['rvc'] -ge 3 -and (Can-Restart 'rvc')) {
                        Write-WdLog "[异常] RVC (:8141 PID=$rPid) 连续无响应，强制重启"
                        Stop-Process -Id $rPid -Force -ErrorAction SilentlyContinue
                        Start-Sleep -Seconds 1
                        Start-RvcHidden $envMap
                        $fails['rvc'] = 0
                    }
                } else { $fails['rvc'] = 0 }
            }
        }
    }

    Start-Sleep -Seconds $IntervalSec
}
Remove-Item $WdPidFile -Force -ErrorAction SilentlyContinue
