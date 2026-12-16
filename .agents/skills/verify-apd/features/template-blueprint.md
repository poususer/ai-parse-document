# Template blueprint & publish

Template blueprint lets an administrator import a fillable AcroForm PDF template, inspect semantic field mappings, and publish the draft so operators can select it for filling.

## Sub-features

- `tpl-import` uploads a blank fillable PDF and runs asynchronous `TEMPLATE_IMPORT` parsing.
- `tpl-inspect` displays mapped paths, transforms, required indicators, and approval status.
- `tpl-publish` validates required mappings and transitions the draft template to `已发布`.

## How to get to it (user POV)

- Sign in as `admin@local.dev` (lands on `模板管理` `/templates`).
- Click `模板管理` in the `功能导航` sidebar, then choose `导入模板`.

## Driving it with Playwright

Preconditions:

- Stack passes `.agents/skills/verify-apd/scripts/doctor.ps1`.
- Blank fillable PDF exists at `docs/Customs_Bond_Client_Application_Fillable空白表格.pdf`.

- **Sign in as admin.** Fill `账号` with `admin@local.dev`, `密码` with `Dev123456!`, and click `登录`. The `功能导航` sidebar and `模板管理` view appear.
- **Import blank template.** Click `导入模板`. In dialog `导入空白表单`, fill `模板名称` (`Customs-Bond-Client-App`), attach `Customs_Bond_Client_Application_Fillable空白表格.pdf` via `input[type="file"]`, and click `导入并解析`. Progress updates until `发布草稿` becomes visible.
- **Publish draft.** Click `发布草稿`, then in dialog `发布模板草稿` click `确认发布`. The header status changes to `已发布` (`PUBLISHED`).
- **Automated script.** Handled automatically by `ensureTemplatePublished()` in `frontend/e2e/helpers.mjs` before Scenarios 1 and 4.

## Gotchas

- `Customs-Bond-*` template keys display as `海关担保申请书 · 第 N 版` in UI selectors (`templateName()` in `frontend/src/mapping.ts`).
- Non-admin users can browse published templates on `/templates`, but `导入模板` and `发布草稿` are hidden unless `capabilities.can_manage_roles` (`ADMIN`) is true.
