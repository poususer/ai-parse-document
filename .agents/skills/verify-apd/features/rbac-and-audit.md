# RBAC grants & audit

RBAC grants & audit lets an administrator search users in dropdown selectors, grant or update company/org/batch roles including the `敏感文件下载` switch, reject company-scoped `ADMIN` grants on both UI and API, and isolate unauthorized companies and admin routes from restricted operators.

## Sub-features

- `rbac-search-user` provides an inline `搜索` input inside the `目标用户` dropdown even when fewer than 9 users exist.
- `rbac-admin-org-only` hides `仅指定公司` when `管理员` is selected and rejects forged company-scoped `ADMIN` payloads with HTTP `400` (`REQ_INVALID`).
- `rbac-grant-modify` revokes broad grants, issues company-scoped `OPERATOR`, and toggles `敏感文件下载` via `修改授权`.
- `rbac-scope-isolation` hides unauthorized companies from `收件档案`, hides admin/eval views from `功能导航`, and blocks direct URL navigation with `Unavailable`.

## How to get to it (user POV)

- Sign in as `admin@local.dev` and open `权限审计` (`/access`), then choose `授予角色` or `管理授权`.
- Sign in as a restricted `OPERATOR` to verify visible companies and guarded routes.

## Driving it with Playwright

Preconditions:

- Two companies exist: an authorized company (`companyName`) and an unauthorized second company (`restrictedCompany`).

- **Search user and check ADMIN scope guard.** As `admin@local.dev` on `权限审计`, click `授予角色`, open `目标用户`, search `user@local.dev` in `搜索`, and select it. Select `角色` = `管理员`, open `授权范围`, and verify `仅指定公司` is absent (only `整个组织` appears). Also verify the API returns `400` (`REQ_INVALID`) for `{ code: "ADMIN", company_id }`.
- **Revoke broad grants, grant company scope, and toggle sensitive download.** Under `管理授权` (searching `user@local.dev`), revoke `整个组织` and `restrictedCompany` grants, grant `业务员` with `授权范围` = `仅指定公司` for `companyName` (`敏感文件下载` OFF), then reopen `管理授权` → `修改授权`, toggle `敏感文件下载` ON, click `保存授权`, and confirm `敏感下载` badge appears.
- **Verify restricted operator scope.** Log out and sign in as `user@local.dev`. Assert `功能导航` omits `权限审计`, `评测数据集`, and `评测门禁`; open `收件档案` `公司` dropdown and confirm `companyName` is listed while `restrictedCompany` is absent. Navigate directly to `/intake?company_id=<restrictedCompanyId>` and `/datasets` and verify `Unavailable` alerts render.
- **Restore reviewer capability.** Sign in as `admin@local.dev` and grant org-wide `复核员` (`REVIEWER`) to `user@local.dev` so Scenario 4 can run.
- **Automated script.** Run `node frontend/e2e/run_all.mjs --only=s1,s3 --artifacts="$env:TEMP\apd-e2e-proof"`.

## Gotchas

- Creating a company via `POST /companies` automatically grants the creator `OPERATOR` for that new company; revoke both `整个组织` and the newly created company grant before testing strict single-company isolation.
- Chromium logs a native console error when testing the intentional HTTP `400` backend rejection for company-scoped `ADMIN`; `helpers.mjs` uses `obs.expectingHttp4xx(...)` strictly around that single assertion so real unexpected errors still fail.
