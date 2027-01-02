---
name: verify-apd
description: "Project-local verification skill for AI Parse Document (溯页 / frontend.serve:app + Celery workers + React SPA). Launches an isolated verification stack from an empty PostgreSQL database, verifies stack health, drives the real web UI with Playwright against Edge without cheating, and captures ARIA snapshots, screenshots, and exported PDF proofs."
---

# Verify AI Parse Document (`verify-apd`)

This skill drives the real **溯页 (AI Parse Document)** web application (`frontend.serve:app`, `apd.runtime.worker_online`, `apd.runtime.worker_eval`, and the built Vite React SPA) through a real browser (Microsoft Edge via Playwright) without skipping UI entry points or querying the database for UUID shortcuts.

Before driving any scenario, read [the feature map](./features/README.md) and the matching feature file under `features/`.

## Launch

Verification uses the existing Docker infrastructure (`postgres` on `127.0.0.1:15432`, `redis` on `127.0.0.1:16379`, `minio` on `127.0.0.1:19000`) while **isolating** application state from Docker's `apd` database and Redis DBs `0/1/2`:

- Dedicated PostgreSQL database: `apd_verify` (created fresh and migrated from empty state with `alembic upgrade head`).
- Dedicated Redis DBs: `5` (`APD_REDIS_URL`), `6` (`APD_CELERY_BROKER_URL`), `7` (`APD_CELERY_RESULT_BACKEND`) so Docker's stale workers (`apd-wave2-worker-*` on DB `1`) never consume verification tasks.
- Local API + SPA server: `127.0.0.1:18080` (`frontend.serve:app`) with `PYTHONPATH=<repo>\src;<repo>` and `APD_COOKIE_SECURE=false`.
- Local Celery workers: `worker_online` (`--queues=online --pool=solo`) and `worker_eval` (`--queues=eval --pool=solo`) running the exact checkout code.
- Seeded dev accounts (bootstrapped automatically on `frontend.serve:app` startup when `APD_ENV=development`):
  - Admin: `admin@local.dev` / `Dev123456!` (`ADMIN`, org scope)
  - Operator: `user@local.dev` / `Dev123456!` (`OPERATOR`, org scope, `sensitive.download`)

Start a clean isolated instance from repo root:

```powershell
powershell -ExecutionPolicy Bypass -File .agents\skills\verify-apd\scripts\start-stack.ps1 -BuildFrontend -ResetDb
```

Ready criteria:

1. `http://127.0.0.1:18080/healthz` returns HTTP `200` with `{"status":"ok","redis":true}`.
2. `http://127.0.0.1:18080/` serves the built SPA (`frontend/dist/index.html`).
3. Both Celery workers (`online` and `eval`) are alive and recorded in `$env:TEMP\apd-verify-stack.json`.

Isolation rule: **Do not** run two verification instances against the same port (`18080`) or `apd_verify` database concurrently; `start-stack.ps1` refuses to start while `$env:TEMP\apd-verify-stack.json` exists.

## Doctor

Run the read-only health check whenever anything looks off or before starting a Playwright drive:

```powershell
powershell -ExecutionPolicy Bypass -File .agents\skills\verify-apd\scripts\doctor.ps1
```

It verifies:

- All three recorded PIDs (`api`, `worker_online`, `worker_eval`) are running.
- `GET http://127.0.0.1:18080/healthz` returns `200` (`redis: true`).
- `GET http://127.0.0.1:18080/` returns `200`.
- Microsoft Edge exists at `C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`.
- `apd_verify` has `alembic_version` applied and contains `admin@local.dev` and `user@local.dev`.

## Drive

All automated drives use Playwright (`frontend/e2e/`) with semantic locators (`getByRole`, `getByLabel`, `getByText`, `dialog[aria-label]`) against real sample PDFs:

- Blank fillable template: `docs/Customs_Bond_Client_Application_Fillable空白表格.pdf` (or `APD_TEMPLATE_PDF` / `docs/manual-test-pack/01_template/Enterprise_KYB_Bond_Application_Blank.pdf`)
- Synthetic sample PDFs: `docs/manual-test-pack/02_company_docs/*.pdf` (or override via `APD_SAMPLE_DIR` read-only directory).

Run all 4 end-to-end user journeys:

```powershell
node frontend\e2e\run_all.mjs --artifacts="$env:TEMP\apd-e2e-proof"
```

Run a subset of scenarios (`s1`, `s2`, `s3`, `s4`):

```powershell
node frontend\e2e\run_all.mjs --only=s1,s2 --artifacts="$env:TEMP\apd-e2e-proof"
```

Every run fails on any uncaught `pageerror`, unexpected `console.error`, or HTTP `>= 500` response.

## Evidence（无作弊核心）

- **Real UI path only:** Log in via the `开卷` form (`账号` / `密码`), click real navigation buttons (`功能导航`), upload real files through `<input type="file">`, and submit forms through dialogs.
- **No cheating:** Never query PostgreSQL/MinIO/Redis to copy UUIDs into URLs or forms, never call internal endpoints to bypass UI workflows, and never relax assertions when preconditions are missing. (The sole intentional API check in `s3_admin_rbac.mjs` verifies that the backend still rejects a forged company-scoped `ADMIN` request after proving the UI itself blocks selecting company scope for `ADMIN`.)
- **Action + state + side effect:** Each scenario captures numbered screenshots (`*.png`) and accessibility snapshots (`*.aria.txt`) via `obs.capture(...)` into `--artifacts=<dir>` (outside the Git worktree), plus verifies side effects such as the downloaded `%PDF-` bytes of `填表成品.pdf`, URL query retention across `F5` reloads, and `已冻结` dataset state.

## Cleanup

Stop only the processes started by `start-stack.ps1` using the PIDs stored in `$env:TEMP\apd-verify-stack.json` (never kill by process name):

```powershell
powershell -ExecutionPolicy Bypass -File .agents\skills\verify-apd\scripts\stop-stack.ps1
```

`stop-stack.ps1` preserves all proof artifacts under `--artifacts=<dir>` and removes only the stack state file.

## Helpers

- Start isolated stack (migrate empty DB, flush Redis 5/6/7, build SPA if requested, start API + workers):
  `powershell -ExecutionPolicy Bypass -File .agents\skills\verify-apd\scripts\start-stack.ps1 -BuildFrontend -ResetDb`
- Read-only stack doctor:
  `powershell -ExecutionPolicy Bypass -File .agents\skills\verify-apd\scripts\doctor.ps1`
- Run all 4 Playwright real-user scenarios:
  `node frontend\e2e\run_all.mjs --artifacts="$env:TEMP\apd-e2e-proof"`
- Stop spawned processes cleanly:
  `powershell -ExecutionPolicy Bypass -File .agents\skills\verify-apd\scripts\stop-stack.ps1`
