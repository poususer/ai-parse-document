# Refresh & object lookup

Refresh & object lookup preserves the active batch or fill task across browser `F5` reloads without silently falling back to another record, and lets users find past batches and tasks through Intake lists and Task Center filters.

## Sub-features

- `lookup-batch-list` lists `待补传` (`OPEN`) and `已封存` (`SEALED`) batches in `收件档案`.
- `lookup-batch-f5` retains `batch_id` across `F5` reload on `批次回执`.
- `lookup-tasks-filter` filters `任务中心` by business type, status, company, or keyword and opens the exact linked `FILL` task.
- `lookup-workbench-f5` retains `task_id` across `F5` reload on `智能填表`.

## How to get to it (user POV)

- Open `收件档案` → `资料入库` → `待补传 / 已封存` to reopen open or sealed batches.
- Open `任务中心` (`/tasks`), click `筛选任务`, and click `前往填表` on the target task.

## Driving it with Playwright

Preconditions:

- At least one sealed batch and completed `FILL` task exist for `user@local.dev` (produced by Scenario 1).

- **Recover batch and reload.** Open `收件档案` → `资料入库` → `待补传 / 已封存` → `已封存`, click the target company batch row, confirm URL contains `batch_id=<id>`, press `F5` (`page.reload()`), and assert URL still holds the exact `batch_id` and `批次回执` displays the company name.
- **Filter Task Center and jump to Workbench.** Open `任务中心`, click `筛选任务`, select `业务类型` = `智能填表` and `公司` = target company, click `应用筛选`, select `已结束`, and click `前往填表`. Confirm navigation to `/workbench?task_id=<id>` for that company, press `F5`, and assert `task_id`, company heading, and `签发` button remain unchanged.
- **Automated script.** Run `node frontend/e2e/run_all.mjs --only=s1,s2 --artifacts="$env:TEMP\apd-e2e-proof"`.

## Gotchas

- `s2_refresh_lookup.mjs` depends on the company, batch, and fill task created in `s1_operator_loop.mjs`; pass `--only=s1,s2` rather than `--only=s2` alone on a fresh database.
- Invalid or unauthorized `company_id` / `task_id` query parameters render `Unavailable` (`所选...已失效或超出当前授权范围`) rather than falling back to the first item.
