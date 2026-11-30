# VMware Workstation 一键控制助手（start / gui / suspend / status）
param(
    [ValidateSet('start', 'gui', 'suspend', 'status')]
    [string]$Action = 'status',
    [string]$VmxPath = '',
    [string]$VmrunPath = '',
    [string]$VmPassword = '',
    [ValidateSet('nogui', 'gui')]
    [string]$StartMode = 'nogui'
)
$ErrorActionPreference = 'Continue'

function Resolve-Vmrun([string]$cfg) {
    if ($cfg -and (Test-Path $cfg)) { return $cfg }
    foreach ($reg in @(
        'HKLM:\SOFTWARE\WOW6432Node\VMware, Inc.\VMware Workstation',
        'HKLM:\SOFTWARE\VMware, Inc.\VMware Workstation'
    )) {
        $ip = (Get-ItemProperty $reg -ErrorAction SilentlyContinue).InstallPath
        if ($ip) {
            $cand = Join-Path $ip 'vmrun.exe'
            if (Test-Path $cand) { return $cand }
        }
    }
    foreach ($p in @(
        'C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe',
        'C:\Program Files\VMware\VMware Workstation\vmrun.exe',
        'F:\vm\vmrun.exe'
    )) { if (Test-Path $p) { return $p } }
    $cmd = Get-Command vmrun -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return ''
}

$vmrun = Resolve-Vmrun $VmrunPath
if (-not $vmrun) {
    Write-Host '  [!!] 未找到 VMware vmrun.exe，请先安装 VMware Workstation Pro 或在 .env 中设置 VMWARE_VMRUN' -ForegroundColor Red
    exit 1
}
if (-not $VmxPath -or -not (Test-Path $VmxPath)) {
    Write-Host "  [!!] 找不到虚拟机文件 VMWARE_VMX: $VmxPath" -ForegroundColor Red
    exit 1
}

$normVmx = (Resolve-Path $VmxPath).Path.ToLowerInvariant()
$runningList = (& $vmrun list 2>$null | Out-String).ToLowerInvariant()
$isRunning = $runningList.Contains($normVmx)

function Invoke-Vmrun([string[]]$ExtraArgs) {
    $all = @('-T', 'ws')
    if ($VmPassword) { $all += @('-vp', $VmPassword) }
    $all += $ExtraArgs
    & $vmrun @all | Out-Null
    return $LASTEXITCODE
}

switch ($Action) {
    'status' {
        if ($isRunning) { Write-Host "  [运行中] VMware 虚拟机: $VmxPath" -ForegroundColor Green }
        else { Write-Host "  [未运行] VMware 虚拟机: $VmxPath" -ForegroundColor DarkGray }
    }
    'start' {
        if ($isRunning) {
            Write-Host '  [跳过] VMware 虚拟机已在运行中' -ForegroundColor DarkGray
        } else {
            Write-Host "  [启动] 正在以 $StartMode 模式唤醒 VMware 虚拟机（约 3~5 秒）..." -ForegroundColor Cyan
            $code = Invoke-Vmrun @('start', $VmxPath, $StartMode)
            if ($code -eq 0) {
                Write-Host "  [就绪] VMware 虚拟机已后台启动 ($StartMode)" -ForegroundColor Green
            } else {
                Write-Host '  [!!] VMware 虚拟机启动失败（如启用了 Win11 TPM 加密，请在 .env 填写 VMWARE_PASSWORD）' -ForegroundColor Red
                exit 1
            }
        }
    }
    'gui' {
        $vmwareExe = Join-Path (Split-Path $vmrun -Parent) 'vmware.exe'
        if (Test-Path $vmwareExe) {
            Start-Process -FilePath $vmwareExe -ArgumentList "`"$VmxPath`""
            Write-Host '  [打开] 已在 VMware 窗口中打开虚拟机画面' -ForegroundColor Green
        } else {
            Invoke-Vmrun @('start', $VmxPath, 'gui') | Out-Null
        }
    }
    'suspend' {
        if (-not $isRunning) {
            Write-Host '  [跳过] VMware 虚拟机当前未运行' -ForegroundColor DarkGray
        } else {
            Write-Host '  [挂起] 正在保存 VMware 虚拟机现场并释放内存...' -ForegroundColor Yellow
            $code = Invoke-Vmrun @('suspend', $VmxPath)
            if ($code -eq 0) {
                Write-Host '  [完成] VMware 虚拟机已安全挂起（下次启动秒恢复微信登录态）' -ForegroundColor Green
            } else {
                Write-Host '  [!!] VMware 挂起返回异常，请手动检查 VMware 窗口' -ForegroundColor Yellow
            }
        }
    }
}
