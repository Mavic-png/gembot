# 一键打开 VMware 虚拟机图形界面（用于首次扫码登录微信小号或查看群聊状态）
param([switch]$NoPause)
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$envFile = Join-Path $Root '.env'
$envMap = @{}
if (Test-Path $envFile) {
    foreach ($line in (Get-Content -Path $envFile -Encoding UTF8)) {
        $t = $line.Trim()
        if ($t -and -not $t.StartsWith('#') -and $t.Contains('=')) {
            $idx = $t.IndexOf('=')
            $envMap[$t.Substring(0, $idx).Trim()] = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
        }
    }
}
$vmCtl = Join-Path $PSScriptRoot 'vmware_ctl.ps1'
& $vmCtl -Action gui -VmxPath ($envMap['VMWARE_VMX'] + '') -VmrunPath ($envMap['VMWARE_VMRUN'] + '')
if (-not $NoPause -and $Host.Name -eq 'ConsoleHost') { Read-Host '按回车关闭' | Out-Null }
