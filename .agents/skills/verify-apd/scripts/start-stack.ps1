param(
  [int]$Port = 18080,
  [string]$DbName = "apd_verify",
  [string]$EnvFile = "",
  [string]$VenvPython = "",
  [string]$StateFile = (Join-Path $env:TEMP "apd-verify-stack.json"),
  [switch]$BuildFrontend,
  [switch]$ResetDb
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..\..")).Path
if (-not $EnvFile) {
  $EnvFile = if ($env:APD_ENV_FILE) { $env:APD_ENV_FILE } else { Join-Path $RepoRoot ".env" }
}
if (-not $VenvPython) {
  $VenvPython = if ($env:APD_VENV_PYTHON) { $env:APD_VENV_PYTHON } else { Join-Path $RepoRoot ".venv\Scripts\python.exe" }
}

if (Test-Path $StateFile) {
  throw "Existing stack state found at $StateFile. Run stop-stack.ps1 before starting another instance."
}
if (-not (Test-Path $VenvPython)) {
  throw "Python venv not found: $VenvPython"
}
if (-not (Test-Path $EnvFile)) {
  throw "Env file not found: $EnvFile"
}

Get-Content $EnvFile | ForEach-Object {
  if ($_ -match "^([A-Za-z0-9_]+)=(.*)$") {
    [Environment]::SetEnvironmentVariable($matches[1], $matches[2], "Process")
  }
}

$PgPort = if ($env:APD_PG_PORT) { $env:APD_PG_PORT } else { "15432" }
$PgUser = if ($env:POSTGRES_USER) { $env:POSTGRES_USER } else { "dev" }
$PgPass = if ($env:POSTGRES_PASSWORD) { $env:POSTGRES_PASSWORD } else { "Dev123456!" }
$RedisPort = if ($env:APD_REDIS_PORT) { $env:APD_REDIS_PORT } else { "16379" }

$env:PYTHONPATH = "$RepoRoot\src;$RepoRoot"
$env:APD_DATABASE_URL = "postgresql+psycopg://${PgUser}:${PgPass}@127.0.0.1:${PgPort}/${DbName}"
$env:APD_REDIS_URL = "redis://127.0.0.1:${RedisPort}/5"
$env:APD_CELERY_BROKER_URL = "redis://127.0.0.1:${RedisPort}/6"
$env:APD_CELERY_RESULT_BACKEND = "redis://127.0.0.1:${RedisPort}/7"
$env:APD_COOKIE_SECURE = "false"

if ($BuildFrontend -or -not (Test-Path "$RepoRoot\frontend\dist\index.html")) {
  Push-Location "$RepoRoot\frontend"
  try {
    npm run build
    if ($LASTEXITCODE -ne 0) { throw "frontend build failed" }
  } finally {
    Pop-Location
  }
}

$AdminPg = "postgresql://${PgUser}:${PgPass}@127.0.0.1:${PgPort}/postgres"
$VerifyPg = "postgresql://${PgUser}:${PgPass}@127.0.0.1:${PgPort}/${DbName}"

$prepScript = @"
import psycopg, redis
with psycopg.connect(r'''$AdminPg''', autocommit=True) as conn:
    exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", ("$DbName",)).fetchone()
    if exists and $($ResetDb.IsPresent):
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", ("$DbName",))
        conn.execute('DROP DATABASE IF EXISTS "$DbName"')
        exists = None
    if not exists:
        conn.execute('CREATE DATABASE "$DbName"')
with psycopg.connect(r'''$VerifyPg''', autocommit=True) as conn:
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
if $($ResetDb.IsPresent):
    for db_num in (5, 6, 7):
        redis.Redis.from_url(f"redis://127.0.0.1:${RedisPort}/{db_num}").flushdb()
"@

Push-Location $RepoRoot
try {
  $prepScript | & $VenvPython -
  if ($LASTEXITCODE -ne 0) { throw "DB/Redis preparation failed" }
  & $VenvPython -m alembic upgrade head
  if ($LASTEXITCODE -ne 0) { throw "alembic upgrade head failed" }

  $logDir = Join-Path $env:TEMP "apd-verify-logs"
  New-Item -ItemType Directory -Force -Path $logDir | Out-Null
  $stamp = Get-Date -Format "yyyyMMdd-HHmmss"

  $apiOut = Join-Path $logDir "api-$stamp.out.log"
  $apiErr = Join-Path $logDir "api-$stamp.err.log"
  $onOut = Join-Path $logDir "worker-online-$stamp.out.log"
  $onErr = Join-Path $logDir "worker-online-$stamp.err.log"
  $evOut = Join-Path $logDir "worker-eval-$stamp.out.log"
  $evErr = Join-Path $logDir "worker-eval-$stamp.err.log"

  $apiProc = Start-Process -FilePath $VenvPython `
    -ArgumentList @("-m", "uvicorn", "frontend.serve:app", "--host", "127.0.0.1", "--port", "$Port", "--no-access-log") `
    -WorkingDirectory $RepoRoot -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput $apiOut -RedirectStandardError $apiErr

  $onlineProc = Start-Process -FilePath $VenvPython `
    -ArgumentList @("-m", "celery", "-A", "apd.runtime.worker_online:celery_app", "worker", "--queues=online", "--concurrency=1", "--prefetch-multiplier=1", "--pool=solo", "--loglevel=INFO", "-n", "online-verify-$stamp@%h") `
    -WorkingDirectory $RepoRoot -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput $onOut -RedirectStandardError $onErr

  $evalProc = Start-Process -FilePath $VenvPython `
    -ArgumentList @("-m", "celery", "-A", "apd.runtime.worker_eval:celery_app", "worker", "--queues=eval", "--concurrency=1", "--prefetch-multiplier=1", "--pool=solo", "--loglevel=INFO", "-n", "eval-verify-$stamp@%h") `
    -WorkingDirectory $RepoRoot -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput $evOut -RedirectStandardError $evErr

  $state = [ordered]@{
    url = "http://127.0.0.1:$Port"
    port = $Port
    db_name = $DbName
    repo_root = $RepoRoot
    started_at = (Get-Date).ToString("o")
    pids = [ordered]@{
      api = $apiProc.Id
      worker_online = $onlineProc.Id
      worker_eval = $evalProc.Id
    }
    logs = [ordered]@{
      api_out = $apiOut
      api_err = $apiErr
      worker_online_out = $onOut
      worker_online_err = $onErr
      worker_eval_out = $evOut
      worker_eval_err = $evErr
    }
  }
  $state | ConvertTo-Json -Depth 4 | Set-Content -Path $StateFile -Encoding UTF8

  $ready = $false
  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    try {
      $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 3
      if ($resp.StatusCode -eq 200) {
        $ready = $true
        break
      }
    } catch { }
  }
  if (-not $ready) {
    throw "Server failed to become healthy on http://127.0.0.1:$Port/healthz. See $apiErr"
  }
  Write-Host "APD verify stack ready at http://127.0.0.1:$Port (state: $StateFile)"
} finally {
  Pop-Location
}
