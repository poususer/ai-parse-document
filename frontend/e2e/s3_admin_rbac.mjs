import assert from "node:assert/strict";
import {
  ADMIN_EMAIL,
  BASE_URL,
  OPERATOR_EMAIL,
  chooseDropdown,
  createObservedPage,
  login,
  logout,
  openNav,
} from "./helpers.mjs";

export async function runScenario3(browser, artifactsDir, contextData) {
  const obs = await createObservedPage(browser, artifactsDir, "s3-admin-rbac");
  const { page } = obs;
  const { companyName } = contextData;
  const suffix = Date.now().toString().slice(-6);
  const restrictedCompany = `Unauthorized Scope ${suffix} LLC`;

  try {
    // 1. Operator creates a second company so we can test strict company-scope isolation
    await login(page, OPERATOR_EMAIL);
    await openNav(page, "收件档案");
    await page.getByRole("button", { name: "新建公司" }).click();
    const companyDialog = page.getByRole("dialog", { name: "新建公司" });
    await companyDialog.waitFor({ state: "visible", timeout: 10000 });
    await companyDialog.getByLabel("公司名称").fill(restrictedCompany);
    await companyDialog.getByLabel("业务编号").fill(`UNAUTH-${suffix}`);
    await companyDialog.getByRole("button", { name: "创建公司" }).click();
    await companyDialog.waitFor({ state: "hidden", timeout: 10000 });
    await page.waitForFunction(
      () => Boolean(new URLSearchParams(location.search).get("company_id")),
      undefined,
      { timeout: 10000 },
    );
    const restrictedCompanyId = new URL(page.url()).searchParams.get("company_id");
    assert.ok(restrictedCompanyId, "Expected company_id for restricted company");
    await logout(page);

    // 2. Admin logs in and opens Access (权限审计)
    await login(page, ADMIN_EMAIL);
    await openNav(page, "权限审计");
    await page.getByRole("heading", { name: "权限与审计" }).waitFor({
      state: "visible",
      timeout: 15000,
    });

    // 3. Open 授予角色 -> search user in dropdown -> verify frontend rejects company-scoped ADMIN
    await page.getByRole("button", { name: "授予角色" }).first().click();
    const grantDialog = page.getByRole("dialog", { name: "授予角色" });
    await grantDialog.waitFor({ state: "visible", timeout: 10000 });
    await chooseDropdown(grantDialog, "目标用户", "user@local.dev", "user@local.dev");

    await chooseDropdown(grantDialog, "角色", "管理员");
    const scopeChoice = grantDialog
      .locator(".choice")
      .filter({ has: page.locator("small", { hasText: "授权范围" }) })
      .first();
    await scopeChoice.locator("button").first().click();
    const scopeOptionsText = await scopeChoice.locator(".options").textContent();
    assert.ok(
      scopeOptionsText?.includes("整个组织") && !scopeOptionsText.includes("仅指定公司"),
      `Frontend must disallow company-scoped ADMIN, saw scopes: ${scopeOptionsText}`,
    );
    await scopeChoice.locator(".options").getByRole("button", { name: "整个组织" }).click();
    await obs.capture("01-admin-org-only-scope");
    await grantDialog.getByRole("button", { name: "关闭" }).click();
    await grantDialog.waitFor({ state: "hidden", timeout: 10000 });

    // 4. Verify backend also rejects forged company-scoped ADMIN request
    const backendCheck = await obs.expectingHttp4xx(() =>
      page.evaluate(async ({ companyId }) => {
        const csrf =
          document.cookie
            .split("; ")
            .find((c) => c.startsWith("apd_csrf_token="))
            ?.slice("apd_csrf_token=".length) || "";
        const refRes = await fetch("/api/v1/auth/refresh", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
          credentials: "same-origin",
          body: "{}",
        });
        const token = (await refRes.json()).data.access_token;
        const usersRes = await fetch("/api/v1/users?search=user@local.dev", {
          headers: { Authorization: "Bearer " + token },
        });
        const targetUserId = (await usersRes.json()).data.items[0].user_id;
        const grantRes = await fetch(`/api/v1/users/${targetUserId}/roles`, {
          method: "POST",
          headers: {
            Authorization: "Bearer " + token,
            "Content-Type": "application/json",
            "Idempotency-Key": crypto.randomUUID(),
          },
          body: JSON.stringify({
            code: "ADMIN",
            company_id: companyId,
            permissions: [],
          }),
        });
        return { status: grantRes.status, body: await grantRes.json() };
      }, { companyId: restrictedCompanyId }),
    );
    assert.equal(backendCheck.status, 400, `Expected 400 for company-scoped ADMIN, got ${backendCheck.status}`);
    assert.equal(backendCheck.body.code, "REQ_INVALID");

    // 5. Manage grants via UI: revoke org-wide & restricted-company OPERATOR grants, then grant & modify Company A OPERATOR
    async function revokeGrantMatching(matcher) {
      await page.getByRole("button", { name: "管理授权" }).click();
      const dlg = page.getByRole("dialog", { name: "管理授权" });
      await dlg.waitFor({ state: "visible", timeout: 10000 });
      await chooseDropdown(dlg, "目标用户", "user@local.dev", "user@local.dev");
      const card = dlg.locator(".notice").filter({ hasText: matcher }).first();
      if ((await card.count()) > 0) {
        await card.getByRole("button", { name: "撤销" }).click();
        await dlg.getByLabel(/撤销.*理由/).fill("收敛为指定公司授权验证权限隔离");
        await dlg.getByRole("button", { name: "确认撤销" }).click();
        await dlg.waitFor({ state: "hidden", timeout: 10000 });
      } else {
        await dlg.getByRole("button", { name: "关闭" }).click();
        await dlg.waitFor({ state: "hidden", timeout: 10000 });
      }
    }

    await revokeGrantMatching("整个组织");
    await revokeGrantMatching(restrictedCompany);
    await revokeGrantMatching(companyName);

    // Grant OPERATOR scoped ONLY to companyName with sensitive.download OFF first
    await page.getByRole("button", { name: "授予角色" }).first().click();
    const grant2 = page.getByRole("dialog", { name: "授予角色" });
    await grant2.waitFor({ state: "visible", timeout: 10000 });
    await chooseDropdown(grant2, "目标用户", "user@local.dev", "user@local.dev");
    await chooseDropdown(grant2, "角色", "业务员");
    await chooseDropdown(grant2, "授权范围", "仅指定公司");
    await chooseDropdown(grant2, "公司", companyName);
    await grant2.getByRole("button", { name: "确认授予" }).click();
    await grant2.waitFor({ state: "hidden", timeout: 10000 });

    // Modify the grant to toggle 敏感文件下载 ON
    await page.getByRole("button", { name: "管理授权" }).click();
    const manage2 = page.getByRole("dialog", { name: "管理授权" });
    await manage2.waitFor({ state: "visible", timeout: 10000 });
    await chooseDropdown(manage2, "目标用户", "user@local.dev", "user@local.dev");
    await manage2.getByRole("button", { name: "修改授权" }).first().click();
    const sensitiveSwitch = manage2.getByRole("switch", { name: "敏感文件下载" });
    await sensitiveSwitch.waitFor({ state: "visible", timeout: 10000 });
    assert.equal(await sensitiveSwitch.getAttribute("aria-checked"), "false");
    await sensitiveSwitch.click();
    assert.equal(await sensitiveSwitch.getAttribute("aria-checked"), "true");
    await obs.capture("02-modify-grant-sensitive-switch");
    await manage2.getByRole("button", { name: "保存授权" }).click();
    await manage2.waitFor({ state: "hidden", timeout: 10000 });

    // Confirm badge shows 敏感下载
    await page.getByRole("button", { name: "管理授权" }).click();
    const manage3 = page.getByRole("dialog", { name: "管理授权" });
    await manage3.waitFor({ state: "visible", timeout: 10000 });
    await chooseDropdown(manage3, "目标用户", "user@local.dev", "user@local.dev");
    await manage3.getByText(/敏感下载/).waitFor({ state: "visible", timeout: 10000 });
    await obs.capture("03-grant-verified-in-directory");
    await manage3.getByRole("button", { name: "关闭" }).click();
    await logout(page);

    // 6. Log in as restricted OPERATOR: cannot see restrictedCompany, cannot see ADMIN views
    await login(page, OPERATOR_EMAIL);
    const navText = await page.getByRole("navigation", { name: "功能导航" }).textContent();
    assert.ok(!navText?.includes("权限审计"), "Operator must not see 权限审计 nav");
    assert.ok(!navText?.includes("评测数据集"), "Operator must not see 评测数据集 nav");
    assert.ok(!navText?.includes("评测门禁"), "Operator must not see 评测门禁 nav");

    await openNav(page, "收件档案");
    const companyChoice = page
      .locator(".reading .choice")
      .filter({ has: page.locator("small", { hasText: "公司" }) })
      .first();
    await companyChoice.locator("button").first().click();
    const visibleCompanies = await companyChoice.locator(".options").textContent();
    assert.ok(visibleCompanies?.includes(companyName), "Authorized company must be visible");
    assert.ok(
      !visibleCompanies?.includes(restrictedCompany),
      `Unauthorized company ${restrictedCompany} must NOT be visible`,
    );
    await obs.capture("04-operator-restricted-scope");

    // Direct URL visit to unauthorized company & unauthorized admin route must show Unavailable
    await page.goto(`${BASE_URL}/intake?company_id=${restrictedCompanyId}`, {
      waitUntil: "networkidle",
    });
    await page.getByText(/所选公司已失效或超出当前授权范围/).waitFor({
      state: "visible",
      timeout: 10000,
    });
    await page.goto(`${BASE_URL}/datasets`, { waitUntil: "networkidle" });
    await page.getByText(/所选页面或对象已失效或超出当前授权范围/).waitFor({
      state: "visible",
      timeout: 10000,
    });
    await obs.capture("05-unauthorized-url-blocked");
    await logout(page);

    // 7. Admin restores org OPERATOR + grants REVIEWER (org scope) to user@local.dev for Scenario 4
    await login(page, ADMIN_EMAIL);
    await openNav(page, "权限审计");
    await page.getByRole("button", { name: "授予角色" }).first().click();
    const grantRev = page.getByRole("dialog", { name: "授予角色" });
    await grantRev.waitFor({ state: "visible", timeout: 10000 });
    await chooseDropdown(grantRev, "目标用户", "user@local.dev", "user@local.dev");
    await chooseDropdown(grantRev, "角色", "复核员");
    await chooseDropdown(grantRev, "授权范围", "整个组织");
    await grantRev.getByRole("switch", { name: "敏感文件下载" }).click();
    await grantRev.getByRole("button", { name: "确认授予" }).click();
    await grantRev.waitFor({ state: "hidden", timeout: 10000 });
    await logout(page);

    obs.assertNoUnexpectedErrors();
    return { restrictedCompany, restrictedCompanyId };
  } finally {
    await obs.context.close();
  }
}
