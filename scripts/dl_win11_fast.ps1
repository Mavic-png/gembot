param(
    [Parameter(Mandatory = $true)][string]$Url,
    [Parameter(Mandatory = $true)][string]$OutFile,
    [int]$Streams = 12
)
$ErrorActionPreference = 'Stop'
$outDir = Split-Path -Parent $OutFile
$partDir = Join-Path $outDir 'parts'
New-Item -ItemType Directory -Force -Path $outDir, $partDir | Out-Null

# 1. 获取精确总字节数与 Range 支持
$headers = & curl.exe --noproxy '*' --http1.1 --retry 5 -sI -L $Url
$lenLine = ($headers | Where-Object { $_ -match '^content-length:\s*(\d+)' } | Select-Object -Last 1)
if (-not ($lenLine -match '(\d+)')) { throw "无法获取 Content-Length" }
[int64]$total = [int64]$Matches[1]
Write-Output ("总大小: {0:N2} GB ({1} bytes) | 并发流: {2}" -f ($total / 1GB), $total, $Streams)

# 2. 计算 12 个精确连续分段并并发启动 curl
[int64]$chunk = [math]::Floor($total / $Streams)
$parts = @()
$procs = @()
for ($i = 0; $i -lt $Streams; $i++) {
    [int64]$start = $i * $chunk
    [int64]$end = if ($i -eq $Streams - 1) { $total - 1 } else { (($i + 1) * $chunk) - 1 }
    [int64]$expected = $end - $start + 1
    $pf = Join-Path $partDir ("part_{0:D2}.bin" -f $i)
    $parts += [pscustomobject]@{ idx = $i; start = $start; end = $end; expected = $expected; path = $pf }
    if ((Test-Path $pf) -and ((Get-Item $pf).Length -eq $expected)) { continue }
    $args = @('--noproxy', '*', '--http1.1', '--retry', '8', '--retry-delay', '2', '--connect-timeout', '20', '-sS', '-L', '-r', "$start-$end", '-o', $pf, $Url)
    $procs += Start-Process -FilePath 'curl.exe' -ArgumentList $args -NoNewWindow -PassThru
}

# 3. 实时汇报总进度直到所有并发流结束
$sw = [Diagnostics.Stopwatch]::StartNew()
while (($procs | Where-Object { -not $_.HasExited }).Count -gt 0) {
    Start-Sleep -Seconds 5
    [int64]$done = 0
    foreach ($p in $parts) { if (Test-Path $p.path) { $done += (Get-Item $p.path).Length } }
    $sec = [math]::Max(1.0, $sw.Elapsed.TotalSeconds)
    $spd = ($done / 1MB) / $sec
    $pct = ($done / $total) * 100.0
    Write-Output ("[{0:mm\:ss}] 已下载 {1:N1} MB / {2:N1} MB ({3:N1}%) | 平均速度 {4:N1} MB/s" -f $sw.Elapsed, ($done/1MB), ($total/1MB), $pct, $spd)
}

# 4. 逐段精确字节校验，缺损段自动补下（最多 3 轮）
for ($round = 1; $round -le 3; $round++) {
    $bad = @($parts | Where-Object { (-not (Test-Path $_.path)) -or ((Get-Item $_.path).Length -ne $_.expected) })
    if ($bad.Count -eq 0) { break }
    Write-Output "补下 $($bad.Count) 个未完成分段 (第 $round 轮)..."
    foreach ($b in $bad) {
        & curl.exe --noproxy '*' --http1.1 --retry 5 --retry-delay 2 -sS -L -r "$($b.start)-$($b.end)" -o $b.path $Url
    }
}
foreach ($p in $parts) {
    $actual = if (Test-Path $p.path) { (Get-Item $p.path).Length } else { -1 }
    if ($actual -ne $p.expected) { throw "分段 $($p.idx) 校验失败: $actual != $($p.expected)" }
}

# 5. 流式顺序合并并验证总字节数完全一致
Write-Output "12 段全部精确校验通过，正在合并 ISO..."
$outStream = [IO.File]::Create($OutFile)
try {
    foreach ($p in $parts) {
        $inStream = [IO.File]::OpenRead($p.path)
        try { $inStream.CopyTo($outStream, 4MB) } finally { $inStream.Dispose() }
    }
} finally {
    $outStream.Dispose()
}
$finalSize = (Get-Item $OutFile).Length
if ($finalSize -ne $total) { throw "最终大小不匹配: $finalSize != $total" }
Remove-Item -Path $partDir -Recurse -Force -ErrorAction SilentlyContinue
Write-Output ("=== 下载完成！总大小 {0:N2} GB ({1} bytes) | 耗时 {2:mm\:ss} ===" -f ($finalSize / 1GB), $finalSize, $sw.Elapsed)
