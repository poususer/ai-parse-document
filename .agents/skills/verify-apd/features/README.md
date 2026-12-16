# AI Parse Document (溯页) Verification Map

This directory is the maintained source for verifying user-facing behavior of **溯页 (AI Parse Document)**. Read this index first, then follow the matching feature recipe.

## Baseline preconditions

- Launch the isolated stack at `http://127.0.0.1:18080` via `.agents/skills/verify-apd/scripts/start-stack.ps1 -BuildFrontend -ResetDb`.
- Run `.agents/skills/verify-apd/scripts/doctor.ps1` and require HTTP `200` on `/healthz`, running `online` and `eval` workers, and seeded `admin@local.dev` / `user@local.dev` accounts.
- Never drive Docker's shared `apd` port `18100` or stale Docker workers; always drive the local `18080` instance started for the verification run.
- Keep `docs/Customs_Bond_Client_Application_Fillable空白表格.pdf` and `C:\agent_project\ai-parse-document\docs\2026092404BrightCrate Global LLC\*.pdf` read-only.

## Driving conventions

- Start from the baseline login screen (`http://127.0.0.1:18080/`) unless a feature builds on an earlier journey's company/batch.
- Prefer ARIA roles, accessible labels, and dialog titles (`getByRole`, `getByLabel`, `getByText`) over CSS selectors or DOM positions.
- Drive Playwright through `frontend/e2e/run_all.mjs` (or individual `s1`–`s4` modules) using Microsoft Edge.
- Capture proof artifacts outside the Git repo (e.g. `$env:TEMP\apd-e2e-proof`); never commit `.env`, sample PDFs, or proof artifacts.

## Proof and skip reporting

- Capture both the user action and the resulting state, not only a final screen.
- UI proof consists of a `.png` screenshot and a `main` ARIA snapshot (`.aria.txt`) plus zero uncaught `pageerror`, `console.error`, or HTTP `>= 500` responses.
- Download/export proof verifies the saved file exists on disk, is non-empty, and starts with `%PDF-`.
- If a required precondition or sample file is missing, report the unmet precondition and fail; never skip or weaken assertions to make a run pass.

## Feature entry contract

Each feature file begins with an H1 title and one summary paragraph, followed by exactly four H2 sections in order:

1. `Sub-features` lists short IDs with one line per behavior.
2. `How to get to it (user POV)` lists every user-facing entry point.
3. `Driving it with Playwright` begins with `Preconditions:` and pairs each user action with exact UI handles/commands and observable outcomes.
4. `Gotchas` documents known pitfalls and invariants.

## Features

- [Template blueprint & publish](./template-blueprint.md) covers admin PDF template import, mapping inspection, and draft publishing.
- [Operator fill closed loop](./operator-fill-loop.md) covers single-user upload, seal, parse, fill, in-place correction & missing-field supplementation, refill, red-alert confirmation, and PDF export.
- [Refresh & object lookup](./refresh-and-lookup.md) covers URL state retention across `F5` reloads and lookup from Intake batch lists and Task Center filters.
- [RBAC grants & audit](./rbac-and-audit.md) covers searchable user selection, role grant/modify with sensitive download toggle, company-scoped `ADMIN` rejection, and scope isolation.
- [Eval release queue & freeze](./eval-release-queue.md) covers independent reviewer rejection, draft sample removal/replacement, re-approval, and dataset freeze.
