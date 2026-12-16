import assert from "node:assert/strict";
import {
  OPERATOR_EMAIL,
  chooseDropdown,
  createObservedPage,
  login,
  openNav,
} from "./helpers.mjs";

export async function runScenario2(browser, artifactsDir, contextData) {
  const obs = await createObservedPage(browser, artifactsDir, "s2-refresh-lookup");
  const { page } = obs;
  const { companyName, batchId, secondTaskId } = contextData;

  try {
    await login(page, OPERATOR_EMAIL);

    // 1. Find sealed batch from Intake batch list -> open -> F5 refresh -> still stays on same batch
    await openNav(page, "收件档案");
    await page.locator("header.top").getByRole("button", { name: "资料入库" }).click();
    await page.getByRole("button", { name: "待补传 / 已封存" }).click();
    await page.getByRole("button", { name: "已封存" }).click();

    const batchRow = page.locator(".batch-list button.line").filter({ hasText: companyName }).first();
    await batchRow.waitFor({ state: "visible", timeout: 15000 });
    await obs.capture("01-intake-sealed-list");
    await batchRow.click();

    await page.getByRole("heading", { name: "批次回执" }).waitFor({
      state: "visible",
      timeout: 15000,
    });
    const urlBeforeBatchReload = page.url();
    const loadedBatchId = new URL(urlBeforeBatchReload).searchParams.get("batch_id");
    assert.equal(loadedBatchId, batchId, "Opened batch_id should match Scenario 1 batch");

    await page.reload({ waitUntil: "networkidle" });
    await page.getByRole("heading", { name: "批次回执" }).waitFor({
      state: "visible",
      timeout: 15000,
    });
    assert.equal(
      new URL(page.url()).searchParams.get("batch_id"),
      batchId,
      "F5 reload on batch page must stay on the same batch_id",
    );
    await page.getByText(companyName).first().waitFor({ state: "visible", timeout: 10000 });
    await obs.capture("02-batch-after-f5");

    // 2. Lookup in Task Center via Filters -> navigate to Workbench -> F5 refresh -> stays on same task
    await openNav(page, "任务中心");
    await page.getByRole("heading", { name: "任务中心" }).waitFor({
      state: "visible",
      timeout: 15000,
    });
    await page.getByRole("button", { name: /筛选任务|修改筛选/ }).click();
    const filterDialog = page.getByRole("dialog", { name: "筛选任务" });
    await filterDialog.waitFor({ state: "visible", timeout: 10000 });
    await chooseDropdown(filterDialog, "业务类型", "智能填表");
    await chooseDropdown(filterDialog, "公司", companyName);
    await filterDialog.getByRole("button", { name: "应用筛选" }).click();
    await filterDialog.waitFor({ state: "hidden", timeout: 10000 });

    const endedTab = page.getByRole("button", { name: /已结束/ });
    await endedTab.click();
    await page.locator(".signal").getByText(companyName).waitFor({
      state: "visible",
      timeout: 15000,
    });
    await obs.capture("03-tasks-filtered");

    await page.getByRole("button", { name: "前往填表" }).click();
    await page.waitForURL(/\/workbench\?task_id=/, { timeout: 15000 });
    const openedTaskId = new URL(page.url()).searchParams.get("task_id");
    assert.ok(openedTaskId, "Expected task_id after jumping from Task Center");

    await page.getByRole("heading", { name: companyName }).waitFor({
      state: "visible",
      timeout: 15000,
    });
    await page.reload({ waitUntil: "networkidle" });
    await page.getByRole("heading", { name: companyName }).waitFor({
      state: "visible",
      timeout: 15000,
    });
    assert.equal(
      new URL(page.url()).searchParams.get("task_id"),
      openedTaskId,
      "F5 reload on Workbench must keep the exact task_id",
    );
    await page.getByRole("button", { name: /签发/ }).waitFor({
      state: "visible",
      timeout: 15000,
    });
    await obs.capture("04-workbench-after-f5");

    // Also verify secondTaskId is directly reachable and stays after F5 if different
    if (secondTaskId && openedTaskId !== secondTaskId) {
      await page.goto(`${new URL(page.url()).origin}/workbench?task_id=${secondTaskId}`, {
        waitUntil: "networkidle",
      });
      await page.reload({ waitUntil: "networkidle" });
      assert.equal(
        new URL(page.url()).searchParams.get("task_id"),
        secondTaskId,
        "F5 reload on explicit secondTaskId must stay on secondTaskId",
      );
    }

    obs.assertNoUnexpectedErrors();
    return { verifiedBatchId: batchId, verifiedTaskId: openedTaskId };
  } finally {
    await obs.context.close();
  }
}
