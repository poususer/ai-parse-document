# Operator fill closed loop

Operator fill closed loop lets a single operator account create a company, upload and seal evidence PDFs, trigger form filling, resolve exceptions and supplement missing fields directly in the Workbench, regenerate a new fill task, confirm red alerts, and export the final signed PDF without switching accounts.

## Sub-features

- `op-company` creates a new client company under `收件档案`.
- `op-upload-seal` uploads multiple source PDFs, seals the batch locally, and monitors `PARSE` tasks to completion.
- `op-fill-start` collects `application.*` parameters in `本次申请资料` and launches a `FILL` task.
- `op-correct-supplement` corrects an existing conflicted/abnormal field and supplements at least one missing required field from Workbench using verified PDF evidence.
- `op-refill` triggers `用新版档案重填` to produce a new `task_id`.
- `op-sign-export` checks identity confirmation and every red alert item, then downloads and validates `填表成品.pdf`.

## How to get to it (user POV)

- Sign in as `user@local.dev` and open `收件档案` (`/intake`) to create a company and upload documents.
- Click `按此批次填表` from `批次回执` to jump to `智能填表` (`/workbench?task_id=...`).

## Driving it with Playwright

Preconditions:

- At least one `PUBLISHED` template (`海关担保申请书 · 第 1 版`) exists.
- Sample PDFs under `docs/manual-test-pack/02_company_docs/` (synthetic `Pacific Crest Outdoor Gear LLC`: `01_IRS_CP575A_EIN_Confirmation.pdf`, `02_Oregon_Articles_of_Organization.pdf`, `03_Oregon_Certificate_of_Good_Standing.pdf`) or an external `APD_SAMPLE_DIR` are readable on disk.

- **Create company and upload batch.** On `收件档案`, click `新建公司`, fill `公司名称` and `业务编号`, and submit `创建公司`. Switch to `资料入库`, select `资料归属` and `资料密级` = `敏感`, attach the 3 sample PDFs, and click `封包并在本地解析`. `批次回执` appears with `batch_id` in the URL and `按此批次填表` becomes enabled once all `PARSE` tasks finish.
- **Trigger initial fill.** Click `按此批次填表`, fill `申请服务类型` (`New`), `申请保额` (`50000`), and `期望生效日期` (`2026-10-01`) in dialog `本次申请资料`, and click `确认发起填表`. The browser navigates to `/workbench?task_id=<firstTaskId>` and `签发` appears when `FILL` finishes.
- **In-place correction and supplementation.** Open `全部 166 域` (`复核清单`), locate a conflicted/abnormal field (`修正为` input, e.g. `company.legal_name`), apply or enter the verified value with `处理理由`, click `保存为新版档案`, then close via `完成`. Next select a missing required field (e.g. `授权签字人` / `留空`), click `原地解决`, choose `原件` (`EIN`), `证据页码` = `1`, `原文摘录` = verified signer snippet (e.g. `Marcus Hayes` from synthetic sample, or `APD_SAMPLE_SIGNER`), fill `补录值` and `处理理由`, and click `保存为新版档案`.
- **One-click refill and export.** Click `用新版档案重填`; the URL updates to a distinct `task_id=<secondTaskId>`. Once `签发` appears, open `签发成品`, toggle `已核对公司与模板版本`, check every `.alert-check button.line`, and click `签发并下载`. Assert the saved download starts with `%PDF-`.
- **Automated script.** Run `node frontend/e2e/run_all.mjs --only=s1 --artifacts="$env:TEMP\apd-e2e-proof"`.

## Gotchas

- `Correction` loads `/profile` asynchronously (`正在调阅`); wait for the loading indicator to detach before inspecting `修正为` vs `补录值`.
- Evidence snippets (`原文摘录`) are verified against the parsed IR on the server; arbitrary text not present on that page fails with `FIELD_EVIDENCE_INVALID`.
- `header.top` and the empty-profile CTA both render a `资料入库` button; scope header tab clicks to `header.top`.
