param(
  [int]$Port = 18080,
  [string]$StateFile = (Join-Path $env:TEMP "apd-verify-stack.json"),
  [string]$VenvPython = "",
  [string]$EnvFile = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..\..")).Path
if (-not $VenvPython) {
  $VenvPython = if ($env:APD_VENV_PYTHON) { $env:APD_VENV_PYTHON } else { Join-Path $RepoRoot ".venv\Scripts\python.exe" }
}
if (-not $EnvFile) {
  $EnvFile = if ($env:APD_ENV_FILE) { $env:APD_ENV_FILE } else { Join-Path $RepoRoot ".env" }
}

if (-not (Test-Path $StateFile)) {
  Write-Error "No active verification stack state file at $StateFile"
  exit 1
}
$state = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json

foreach ($role in @("api", "worker_online", "worker_eval")) {
  $pidVal = [int]$state.pids.$role
  $proc = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
  if (-not $proc) {
    Write-Error "Verification process '$role' (PID $pidVal) is not running."
    exit 1
  }
  Write-Host "[OK] process $role PID=$pidVal"
}

$health = Invoke-WebRequest -Uri "$($state.url)/healthz" -UseBasicParsing -TimeoutSec 5
if ($health.StatusCode -ne 200) {
  Write-Error "Health check failed: HTTP $($health.StatusCode)"
  exit 1
}
Write-Host "[OK] healthz: $($health.Content)"

$rootHtml = Invoke-WebRequest -Uri "$($state.url)/" -UseBasicParsing -TimeoutSec 5
if ($rootHtml.StatusCode -ne 200) {
  Write-Error "Frontend root failed: HTTP $($rootHtml.StatusCode)"
  exit 1
}
Write-Host "[OK] frontend SPA served ($($rootHtml.Content.Length) bytes)"

$edge = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if (-not (Test-Path $edge)) {
  Write-Error "Microsoft Edge executable not found at $edge"
  exit 1
}
Write-Host "[OK] browser: $edge"

Get-Content $EnvFile | ForEach-Object {
  if ($_ -match "^([A-Za-z0-9_]+)=(.*)$") {
    [Environment]::SetEnvironmentVariable($matches[1], $matches[2], "Process")
  }
}
$PgPort = if ($env:APD_PG_PORT) { $env:APD_PG_PORT } else { "15432" }
$PgUser = if ($env:POSTGRES_USER) { $env:POSTGRES_USER } else { "dev" }
$PgPass = if ($env:POSTGRES_PASSWORD) { $env:POSTGRES_PASSWORD } else { "Dev123456!" }
$VerifyPg = "postgresql://${PgUser}:${PgPass}@127.0.0.1:${PgPort}/$($state.db_name)"

$checkPy = @"
import psycopg
with psycopg.connect(r'''$VerifyPg''') as conn:
    rev = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    users = [r[0] for r in conn.execute("SELECT subject FROM users ORDER BY subject").fetchall()]
    print(f"[OK] db=$($state.db_name) alembic={rev} users={users}")
    assert "admin@local.dev" in users and "user@local.dev" in users, "Missing seeded dev accounts"
"@
$checkPy | & $VenvPython -
if ($LASTEXITCODE -ne 0) { exit 1 }
