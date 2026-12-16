# Eval release queue & freeze

Eval release queue & freeze lets an independent reviewer inspect pending redacted samples, reject noisy or unredacted samples from the queue, let an administrator delete or replace rejected samples on the dataset page, re-approve the replacement, and freeze the dataset once every redacted copy is approved.

## Sub-features

- `eval-add-samples` creates a `GOLDEN` draft dataset and uploads `redacted_copy` samples with `gold.json`.
- `eval-queue-reject` lets an independent `REVIEWER` reject bad samples and approve clean samples from `待复核副本`.
- `eval-remove-replace` blocks freezing while any sample is pending or rejected, and allows deleting or replacing rejected draft samples.
- `eval-reapprove-freeze` sends replaced samples back to `PENDING`, accepts independent re-approval, and locks the dataset to `已冻结`.

## How to get to it (user POV)

- Admin creates datasets and manages samples in `评测数据集` (`/datasets`).
- Independent reviewer opens `副本复核` (`/access` when non-admin, or `副本复核` button in `权限审计` header) → `待复核副本`.

## Driving it with Playwright

Preconditions:

- At least one `PUBLISHED` template exists.
- `user@local.dev` holds `REVIEWER` role (and is a different user from `admin@local.dev`, who creates the dataset/samples).

- **Create dataset and upload 3 redacted samples.** As `admin@local.dev` on `评测数据集`, click `新建黄金集`, enter a unique name, and upload `good-sample`, `bad-sample`, and `drop-sample` via `添加样本` → `上传脱敏副本` + `选择真值标注` (`fields` / `expected_nulls` / `allowed_evidence` JSON). Click `冻结版本` and verify the warning `待复核或已被驳回` appears while `确认冻结` is disabled.
- **Reject bad samples from reviewer queue.** Sign in as `user@local.dev`, open `副本复核` → `开始复核`. Select `bad-sample` and `drop-sample`, fill `复核理由`, and click `驳回`; select `good-sample`, fill `复核理由`, and click `批准副本`.
- **Remove and replace rejected samples.** Sign in as `admin@local.dev`, open `评测数据集` → `查看样本`, verify `副本被驳回` + rejection reason are visible, click `移除` → `确认移除` on `drop-sample`, then click `替换样本` on `bad-sample`, upload clean redacted copy + valid `gold.json`, and click `确认替换样本`. Verify `bad-sample` returns to `副本待复核` and `确认冻结` stays disabled.
- **Re-approve and freeze dataset.** Sign in as `user@local.dev`, approve `bad-sample` in `待复核副本` (asserting it leaves the pending queue), then sign back in as `admin@local.dev`, click `冻结版本` → `确认冻结 2 份样本并锁定版本`, and verify dataset status becomes `已冻结` with `发起模型回归` enabled.
- **Automated script.** Run `node frontend/e2e/run_all.mjs --only=s4 --artifacts="$env:TEMP\apd-e2e-proof"`.

## Gotchas

- Self-review is forbidden (`SELF_REVIEW_FORBIDDEN`): the user who uploaded/created the sample cannot approve or reject it.
- The `冻结版本` button on the main dataset card opens the `冻结` dialog so the admin can read blocking reasons; the actual disabled guard is on `确认冻结 N 份样本并锁定版本` inside that dialog.
- `gold.json` must follow the `EvalGoldManifest` schema (`{"fields": {...}, "expected_nulls": [], "allowed_evidence": {}}`), not a flat key-value object.
