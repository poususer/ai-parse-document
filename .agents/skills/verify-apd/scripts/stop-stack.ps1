param(
  [string]$StateFile = (Join-Path $env:TEMP "apd-verify-stack.json")
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path $StateFile)) {
  Write-Host "No active verification stack state file at $StateFile."
  exit 0
}
$state = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
foreach ($role in @("api", "worker_online", "worker_eval")) {
  $pidVal = [int]$state.pids.$role
  $proc = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
  if ($proc) {
    Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue
    Write-Host "Stopped $role (PID $pidVal)"
  } else {
    Write-Host "Already exited: $role (PID $pidVal)"
  }
}
Remove-Item -Path $StateFile -Force -ErrorAction SilentlyContinue
Write-Host "Verification stack stopped; proof artifacts preserved."
