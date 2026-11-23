<#
DBA Radar 접속 검사 에이전트 (Windows PowerShell 5.1 이상, 추가 설치 없음)

인터넷 PC · 폐쇄망 VDI 에서 각 DB 로 TCP 연결만 시험하고 결과를 JSON 으로 남긴다.
DB 에 로그인하지 않으며, 연결이 맺어지면 바로 끊는다.

사용:
  powershell -ExecutionPolicy Bypass -File netcheck_agent.ps1 -Targets netcheck-targets-inet.json -Out netcheck-result-inet.json
  → 만들어진 결과 파일을 DBA Radar [접속 검사] 화면에서 업로드
#>
param(
  [Parameter(Mandatory = $true)][string]$Targets,
  [string]$Out = "",
  [double]$Timeout = 0,
  [int]$Workers = 32
)
$ErrorActionPreference = "Stop"
$spec = Get-Content -Raw -Encoding UTF8 $Targets | ConvertFrom-Json
if ($Timeout -le 0) { $Timeout = if ($spec.timeout) { [double]$spec.timeout } else { 3 } }
$location = [string]$spec.location
if (-not $Out) { $Out = "netcheck-result-$location.json" }
$list = @($spec.targets)
Write-Host ("대상 {0}개, 연결 대기 {1}초 ..." -f $list.Count, $Timeout)

$check = {
  param($t, $timeout)
  $r = [ordered]@{ key = [string]$t.key; host = [string]$t.host; port = [int]$t.port; status = ""; ip = $null; ms = $null; error = "" }
  try {
    $addr = [System.Net.Dns]::GetHostAddresses($t.host) | Where-Object { $_.AddressFamily -eq 'InterNetwork' } | Select-Object -First 1
    if (-not $addr) { throw "IPv4 주소 없음" }
  } catch {
    $r.status = "dns"; $r.error = $_.Exception.Message; return $r
  }
  $r.ip = $addr.IPAddressToString
  $c = New-Object System.Net.Sockets.TcpClient
  $sw = [System.Diagnostics.Stopwatch]::StartNew()
  try {
    $task = $c.ConnectAsync($addr, [int]$t.port)
    if ($task.Wait([int]($timeout * 1000))) {
      $r.status = "ok"; $r.ms = [math]::Round($sw.Elapsed.TotalMilliseconds, 1)
    } else {
      $r.status = "timeout"; $r.error = "$timeout 초 내 응답 없음"
    }
  } catch {
    $e = $_.Exception
    while ($e.InnerException) { $e = $e.InnerException }
    $code = if ($e -is [System.Net.Sockets.SocketException]) { $e.SocketErrorCode } else { "" }
    if ($code -eq "ConnectionRefused") { $r.status = "refused"; $r.ms = [math]::Round($sw.Elapsed.TotalMilliseconds, 1) }
    elseif ($code -eq "TimedOut") { $r.status = "timeout" }
    else { $r.status = "route" }
    $r.error = $e.Message
  } finally { $c.Close() }
  return $r
}

$pool = [RunspaceFactory]::CreateRunspacePool(1, [math]::Max(1, $Workers)); $pool.Open()
$jobs = foreach ($t in $list) {
  $ps = [PowerShell]::Create().AddScript($check).AddArgument($t).AddArgument($Timeout)
  $ps.RunspacePool = $pool
  [pscustomobject]@{ ps = $ps; h = $ps.BeginInvoke() }
}
$results = foreach ($j in $jobs) { $j.ps.EndInvoke($j.h); $j.ps.Dispose() }
$pool.Close()

$ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
  Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } | ForEach-Object { $_.IPAddress })
$res = [ordered]@{
  location = $location; hostname = $env:COMPUTERNAME; local_ips = $ips
  at = (Get-Date).ToUniversalTime().ToString("o"); timeout = $Timeout; agent = "powershell"
  results = @($results)
}
$json = $res | ConvertTo-Json -Depth 5 -Compress
$outPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Out)
[System.IO.File]::WriteAllText($outPath, $json, (New-Object System.Text.UTF8Encoding $false))
$results | Group-Object status | ForEach-Object { Write-Host ("  {0}: {1}" -f $_.Name, $_.Count) }
Write-Host "저장: $Out"
