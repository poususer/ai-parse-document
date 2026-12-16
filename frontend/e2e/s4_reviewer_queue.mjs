import assert from "node:assert/strict";
import {
  ADMIN_EMAIL,
  OPERATOR_EMAIL,
  chooseDropdown,
  createObservedPage,
  createTempGoldAndPdfFiles,
  ensureTemplatePublished,
  login,
  logout,
  openNav,
  resolveSamplePaths,
} from "./helpers.mjs";

export async function runScenario4(browser, artifactsDir) {
  const { templatePdf } = resolveSamplePaths();
  const obs = await createObservedPage(browser, artifactsDir, "s4-reviewer-queue");
  const { page, scenarioDir } = obs;
  const suffix = Date.now().toString().slice(-6);
  const datasetKey = `golden-e2e-${suffix}`;
  const goodRef = `good-sample-${suffix}`;
  const badRef = `bad-sample-${suffix}`;
  const dropRef = `drop-sample-${suffix}`;
  const { goodGoldPath, badGoldPath, cleanCopyPath, noisyCopyPath } =
    createTempGoldAndPdfFiles(scenarioDir);

  try {
    await ensureTemplatePublished(page, templatePdf);

    // Ensure user@local.dev has REVIEWER role (idempotent check if run standalone)
    await login(page, ADMIN_EMAIL);
    await openNav(page, "权限审计");
    await page.getByRole("button", { name: "管理授权" }).click();
    const manage = page.getByRole("dialog", { name: "管理授权" });
    await manage.waitFor({ state: "visible", timeout: 10000 });
    await chooseDropdown(manage, "目标用户", "user@local.dev", "user@local.dev");
    const hasReviewer = await manage.getByText(/复核员/).count();
    if (!hasReviewer) {
      await manage.getByRole("button", { name: "新增授权" }).click();
      const grantDlg = page.getByRole("dialog", { name: "授予角色" });
      await grantDlg.waitFor({ state: "visible", timeout: 10000 });
      await chooseDropdown(grantDlg, "角色", "复核员");
      await chooseDropdown(grantDlg, "授权范围", "整个组织");
      await grantDlg.getByRole("button", { name: "确认授予" }).click();
      await grantDlg.waitFor({ state: "hidden", timeout: 10000 });
    } else {
      await manage.getByRole("button", { name: "关闭" }).click();
      await manage.waitFor({ state: "hidden", timeout: 10000 });
    }

    // 1. Admin creates a GOLDEN dataset and adds 3 redacted-copy samples
    await openNav(page, "评测数据集");
    await page.getByRole("heading", { name: "评测数据集" }).waitFor({
      state: "visible",
      timeout: 15000,
    });
    const newBtn = page.getByRole("button", { name: /新建黄金集|创建第一个黄金集/ }).first();
    await newBtn.click();
    const newDialog = page.getByRole("dialog", { name: "新建黄金集" });
    await newDialog.waitFor({ state: "visible", timeout: 10000 });
    await newDialog.getByLabel("黄金数据集名称").fill(datasetKey);
    await newDialog.getByRole("button", { name: "新建黄金集" }).click();
    await newDialog.waitFor({ state: "hidden", timeout: 10000 });
    await page.getByText(datasetKey).first().waitFor({ state: "visible", timeout: 10000 });

    async function addSample(sampleRef, copyFile, goldFile) {
      await page.getByRole("button", { name: "添加样本" }).click();
      const d = page.getByRole("dialog", { name: "添加样本" });
      await d.waitFor({ state: "visible", timeout: 10000 });
      await d.getByLabel("样本名称").fill(sampleRef);
      await d.getByRole("button", { name: "上传脱敏副本" }).click();
      const fileInputs = d.locator('input[type="file"]');
      await fileInputs.nth(0).setInputFiles(copyFile);
      await fileInputs.nth(1).setInputFiles(goldFile);
      await d.getByRole("button", { name: "加入留出集" }).click();
      await d.waitFor({ state: "hidden", timeout: 15000 });
    }

    await addSample(goodRef, cleanCopyPath, goodGoldPath);
    await addSample(badRef, noisyCopyPath, badGoldPath);
    await addSample(dropRef, noisyCopyPath, badGoldPath);

    // Opening freeze dialog must show pending-review warning and keep confirm-freeze button disabled
    await page.getByText("3 份样本").waitFor({ state: "visible", timeout: 10000 });
    await page.getByRole("button", { name: "冻结版本" }).click();
    const pendingFreezeDlg = page.getByRole("dialog", { name: "冻结" });
    await pendingFreezeDlg.waitFor({ state: "visible", timeout: 10000 });
    await pendingFreezeDlg.getByText(/待复核或已被驳回/).waitFor({ state: "visible", timeout: 10000 });
    assert.equal(
      await pendingFreezeDlg.getByRole("button", { name: /确认冻结/ }).isDisabled(),
      true,
    );
    await pendingFreezeDlg.getByRole("button", { name: "关闭" }).click();
    await pendingFreezeDlg.waitFor({ state: "hidden", timeout: 10000 });
    await obs.capture("01-dataset-three-pending-samples");
    await logout(page);

    // 2. Reviewer logs in -> rejects bad samples, approves good sample from pending queue
    await login(page, OPERATOR_EMAIL);
    await openNav(page, "副本复核");
    await page.getByRole("button", { name: "开始复核" }).click();
    const queue = page.getByRole("dialog", { name: "待复核副本" });
    await queue.waitFor({ state: "visible", timeout: 10000 });

    await queue.locator(".scroll button.line").filter({ hasText: badRef }).first().click();
    await queue.getByLabel("复核理由").fill("样本未彻底脱敏且噪声过大");
    await queue.getByRole("button", { name: "驳回" }).click();
    await queue.getByText("已驳回副本").waitFor({ state: "visible", timeout: 10000 });

    await queue.locator(".scroll button.line").filter({ hasText: dropRef }).first().click();
    await queue.getByLabel("复核理由").fill("无效重复坏样本移除处理");
    await queue.getByRole("button", { name: "驳回" }).click();
    await queue.getByText("已驳回副本").waitFor({ state: "visible", timeout: 10000 });

    await queue.locator(".scroll button.line").filter({ hasText: goodRef }).first().click();
    await queue.getByLabel("复核理由").fill("脱敏副本与标注一致，准予放行");
    await queue.getByRole("button", { name: "批准副本" }).click();
    await queue.getByText("已批准副本").waitFor({ state: "visible", timeout: 10000 });
    await obs.capture("02-reviewer-queue-processed");

    await queue.getByRole("button", { name: "关闭" }).click();
    await logout(page);

    // 3. Admin removes dropRef and replaces badRef in Datasets
    await login(page, ADMIN_EMAIL);
    await openNav(page, "评测数据集");
    // Ensure our dataset is selected
    const currentKeyVisible = await page.getByText(datasetKey).count();
    if (!currentKeyVisible) {
      await page.getByRole("button", { name: "切换数据集" }).click();
      const sw = page.getByRole("dialog", { name: "全部数据集" });
      await sw.getByRole("button", { name: new RegExp(datasetKey) }).click();
    }

    await page.getByRole("button", { name: "查看样本" }).click();
    const samplesDlg = page.getByRole("dialog", { name: "样本" });
    await samplesDlg.waitFor({ state: "visible", timeout: 10000 });
    await samplesDlg.getByText(/副本被驳回/).first().waitFor({ state: "visible", timeout: 10000 });
    await obs.capture("03-admin-sees-rejected-samples");

    // Remove dropRef
    const dropCard = samplesDlg.locator(".notice").filter({ hasText: dropRef }).first();
    await dropCard.getByRole("button", { name: "移除" }).click();
    await samplesDlg.getByRole("button", { name: "确认移除" }).click();
    await samplesDlg.waitFor({ state: "hidden", timeout: 15000 });
    await page.getByText("2 份样本").waitFor({ state: "visible", timeout: 10000 });

    // Replace badRef
    await page.getByRole("button", { name: "查看样本" }).click();
    const samplesDlg2 = page.getByRole("dialog", { name: "样本" });
    await samplesDlg2.waitFor({ state: "visible", timeout: 10000 });
    const badCard = samplesDlg2.locator(".notice").filter({ hasText: badRef }).first();
    await badCard.getByRole("button", { name: "替换样本" }).click();

    const replaceDlg = page.getByRole("dialog", { name: "替换样本" });
    await replaceDlg.waitFor({ state: "visible", timeout: 10000 });
    const repInputs = replaceDlg.locator('input[type="file"]');
    await repInputs.nth(0).setInputFiles(cleanCopyPath);
    await repInputs.nth(1).setInputFiles(goodGoldPath);
    await replaceDlg.getByRole("button", { name: "确认替换样本" }).click();
    await replaceDlg.waitFor({ state: "hidden", timeout: 15000 });

    // Freeze must remain blocked until replaced sample is re-approved
    await page.getByRole("button", { name: "查看样本" }).click();
    const samplesDlg3 = page.getByRole("dialog", { name: "样本" });
    await samplesDlg3.locator(".notice").filter({ hasText: badRef }).getByText("副本待复核").waitFor({
      state: "visible",
      timeout: 10000,
    });
    await samplesDlg3.getByRole("button", { name: "关闭" }).click();
    await samplesDlg3.waitFor({ state: "hidden", timeout: 10000 });
    await page.getByRole("button", { name: "冻结版本" }).click();
    const blockedFreezeDlg = page.getByRole("dialog", { name: "冻结" });
    await blockedFreezeDlg.waitFor({ state: "visible", timeout: 10000 });
    assert.equal(
      await blockedFreezeDlg.getByRole("button", { name: /确认冻结/ }).isDisabled(),
      true,
    );
    await blockedFreezeDlg.getByRole("button", { name: "关闭" }).click();
    await blockedFreezeDlg.waitFor({ state: "hidden", timeout: 10000 });
    await logout(page);

    // 4. Reviewer re-approves replaced sample
    await login(page, OPERATOR_EMAIL);
    await openNav(page, "副本复核");
    await page.getByRole("button", { name: "开始复核" }).click();
    const queue2 = page.getByRole("dialog", { name: "待复核副本" });
    await queue2.waitFor({ state: "visible", timeout: 10000 });
    await queue2.locator(".scroll button.line").filter({ hasText: badRef }).first().click();
    await queue2.getByLabel("复核理由").fill("替换后已清洁脱敏，复核放行");
    await queue2.getByRole("button", { name: "批准副本" }).click();
    await queue2.getByText("已批准副本").waitFor({ state: "visible", timeout: 10000 });
    await queue2
      .locator(".scroll button.line")
      .filter({ hasText: badRef })
      .waitFor({ state: "detached", timeout: 10000 });
    await obs.capture("04-reviewer-reapproved-queue-empty");
    await queue2.getByRole("button", { name: "关闭" }).click();
    await logout(page);

    // 5. Admin freezes the dataset cleanly
    await login(page, ADMIN_EMAIL);
    await openNav(page, "评测数据集");
    if (!(await page.getByText(datasetKey).count())) {
      await page.getByRole("button", { name: "切换数据集" }).click();
      await page.getByRole("dialog", { name: "全部数据集" }).getByRole("button", { name: new RegExp(datasetKey) }).click();
    }
    const freezeBtn = page.getByRole("button", { name: "冻结版本" });
    await freezeBtn.waitFor({ state: "visible", timeout: 10000 });
    assert.equal(await freezeBtn.isDisabled(), false, "冻结版本 should be enabled once all copies are approved");
    await freezeBtn.click();

    const freezeDlg = page.getByRole("dialog", { name: "冻结" });
    await freezeDlg.waitFor({ state: "visible", timeout: 10000 });
    await freezeDlg.getByRole("button", { name: /确认冻结 2 份样本/ }).click();
    await freezeDlg.waitFor({ state: "hidden", timeout: 15000 });

    await page.locator(".bundle").getByText("已冻结").waitFor({ state: "visible", timeout: 10000 });
    assert.equal(await page.getByRole("button", { name: "发起模型回归" }).isDisabled(), false);
    await obs.capture("05-dataset-frozen");

    obs.assertNoUnexpectedErrors();
    return { datasetKey, finalSamples: 2 };
  } finally {
    await obs.context.close();
  }
}
