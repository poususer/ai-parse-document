import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {
  OPERATOR_EMAIL,
  chooseDropdown,
  createObservedPage,
  ensureTemplatePublished,
  BASE_URL,
  DEFAULT_PASSWORD,
  openNav,
  resolveSamplePaths,
} from "./helpers.mjs";

async function loginFromAutofill(obs) {
  const { page } = obs;
  await page.goto(BASE_URL + "/", { waitUntil: "networkidle" });
  const submit = page.getByRole("button", { name: "登录" });
  await submit.click();
  await page.getByText("请输入账号", { exact: true }).waitFor();
  assert.equal(await page.getByLabel("账号").evaluate(input => input === document.activeElement), true);
  await page.reload({ waitUntil: "networkidle" });
  await page.getByLabel("密码").waitFor();
  // Reproduce a password manager that sets both DOM values without input/change events.
  await page.locator("form").evaluate((form, credentials) => {
    form.querySelector('[autocomplete="username"]').value = credentials.email;
    form.querySelector('[autocomplete="current-password"]').value = credentials.password;
  }, { email: OPERATOR_EMAIL, password: DEFAULT_PASSWORD });
  assert.equal(await submit.isEnabled(), true);
  assert.equal(await submit.evaluate(button => getComputedStyle(button).opacity), "1");
  await page.screenshot({ path: path.join(obs.scenarioDir, "00-autofill-ready.png") });
  await submit.click();
  await page.getByRole("navigation", { name: "功能导航" }).waitFor({ timeout: 20000 });
}

async function checkReviewQueue(obs) {
  const { page } = obs;
  const reading = page.getByRole("region", { name: "字段复核" });
  const filters = reading.getByRole("group", { name: "筛选字段" });
  const selected = filters.getByRole("button", { pressed: true });
  assert.match(await selected.innerText(), /需核对/);
  const total = Number((await filters.getByRole("button", { name: /全部字段/ }).innerText()).match(/\d+/)[0]);
  const count = Number((await selected.innerText()).match(/\d+/)[0]);
  assert.equal(total, 166);
  assert.equal(count, 7, "Six red alerts and one different spelling, excluding optional blanks");

  await filters.getByRole("button", { name: /资料不同/ }).click();
  const company = reading.getByText("完整法律公司名称", { exact: true });
  await company.waitFor();
  assert.doesNotMatch(await reading.innerText(), /异文|级依据/);
  const expectedTitle = process.env.APD_SAMPLE_COMPANY_TITLE || "Pacific Crest Outdoor Gear LLC";
  const expectedUpper = process.env.APD_SAMPLE_COMPANY_UPPER || "PACIFIC CREST OUTDOOR GEAR LLC";
  assert.equal(await reading.getByText(expectedTitle, { exact: true }).count(), 1);
  assert.equal(await reading.getByText(expectedUpper, { exact: true }).count(), 1);
  await page.locator(".desk .paper img").first().waitFor();
  await reading.getByText("不同之处在于大小写，请对照原件核实。").waitFor();
  await obs.capture("02a-review-differences");
  await reading.getByRole("button", { name: /EIN · 第 1 页/ }).click();
  const source = page.getByRole("dialog", { name: "原件溯源" });
  await source.getByText("EIN · 第 1 页", { exact: true }).waitFor();
  await source.locator(".paper img").waitFor();
  await obs.capture("02b-original-source");
  await source.getByRole("button", { name: "关闭" }).click();
  await source.waitFor({ state: "hidden" });
  assert.match(await selected.innerText(), /资料不同/);
  await page.getByRole("button", { name: /^质检报告/ }).click();
  const report = page.getByRole("dialog", { name: "成品质检报告" });
  await report.getByText(/资料差异 · 1 组/).waitFor();
  assert.doesNotMatch(await report.innerText(), /异文/);
  await report.getByRole("button", { name: "关闭" }).click();
  await report.waitFor({ state: "hidden" });

  await reading.getByRole("button", { name: "找字段" }).click();
  const catalog = page.getByRole("dialog", { name: /复核清单/ });
  await catalog.getByRole("button", { name: /^红色预警/ }).click();
  const rows = catalog.locator(".scroll button.line");
  const size = await rows.count();
  assert.equal(size, 6);
  const names = await rows.locator("div").evaluateAll(items => items.map(item => item.firstChild.textContent));
  await rows.first().click();
  await catalog.waitFor({ state: "hidden" });
  const position = reading.locator(".stepper span");
  const previous = reading.getByTitle("上一项");
  const following = reading.getByTitle("下一项");
  async function assertItem(i) {
    assert.match(await selected.innerText(), /红色预警/);
    assert.equal(await reading.locator(".tag.bad").innerText(), "红色预警");
    assert.deepEqual((await position.innerText()).match(/\d+/g).map(Number), [i + 1, size]);
    assert.equal(await reading.locator(".subtitle strong").innerText(), names[i]);
  }
  await assertItem(0);
  assert.ok(await previous.isDisabled());
  await following.click();
  await assertItem(1);
  await reading.locator(".decision").getByRole("button", { name: "下一项" }).click();
  await assertItem(2);
  await previous.click();
  await assertItem(1);
  await page.keyboard.press("ArrowRight");
  await assertItem(2);
  await page.keyboard.press("ArrowLeft");
  await assertItem(1);
  await obs.capture("02c-within-queue");
  await reading.getByRole("button", { name: "找字段" }).click();
  await rows.last().click();
  await catalog.waitFor({ state: "hidden" });
  await assertItem(size - 1);
  assert.ok(await following.isDisabled());
  await reading.getByRole("button", { name: "返回需核对" }).click();
  assert.match(await selected.innerText(), /需核对/);
}

export async function runScenario1(browser, artifactsDir) {
  const { templatePdf, einPdf, articlesPdf, noticePdf } = resolveSamplePaths();
  const obs = await createObservedPage(browser, artifactsDir, "s1-operator-loop");
  const { page } = obs;
  const suffix = Date.now().toString().slice(-6);
  const companyName = `Pacific Crest ${suffix} LLC`;

  try {
    await ensureTemplatePublished(page, templatePdf);
    await loginFromAutofill(obs);

    // 1. Create company and upload 3 sample PDFs -> seal batch -> parse
    await openNav(page, "收件档案");
    await page.getByRole("button", { name: "新建公司" }).click();
    const companyDialog = page.getByRole("dialog", { name: "新建公司" });
    await companyDialog.waitFor({ state: "visible", timeout: 10000 });
    await companyDialog.getByLabel("公司名称").fill(companyName);
    await companyDialog.getByLabel("业务编号").fill(`PC-${suffix}`);
    await companyDialog.getByRole("button", { name: "创建公司" }).click();
    await companyDialog.waitFor({ state: "hidden", timeout: 10000 });

    await page.locator("header.top").getByRole("button", { name: "资料入库" }).click();
    await chooseDropdown(page.locator("section.stage"), "资料归属", companyName);
    await chooseDropdown(page.locator("section.stage"), "资料密级", "敏感");
    await page.locator('input[type="file"]').setInputFiles([einPdf, articlesPdf, noticePdf]);
    await page.getByRole("button", { name: "封包并在本地解析" }).click();

    await page.getByRole("heading", { name: "批次回执" }).waitFor({
      state: "visible",
      timeout: 30000,
    });
    const batchUrl = page.url();
    const batchId = new URL(batchUrl).searchParams.get("batch_id");
    assert.ok(batchId, `Expected batch_id in URL after sealing: ${batchUrl}`);

    const startFillBtn = page.getByRole("button", { name: "按此批次填表" });
    await startFillBtn.waitFor({ state: "visible", timeout: 60000 });
    await page.waitForFunction(
      () => {
        const btn = Array.from(document.querySelectorAll("button")).find((el) =>
          el.textContent?.includes("按此批次填表"),
        );
        return Boolean(btn && !btn.disabled);
      },
      undefined,
      { timeout: 90000 },
    );
    await obs.capture("01-batch-parsed");

    // 2. Trigger fill task from sealed batch (with application.* fields)
    await startFillBtn.click();
    const appDialog = page.getByRole("dialog", { name: "本次申请资料" });
    await appDialog.waitFor({ state: "visible", timeout: 10000 });
    await appDialog.getByLabel("申请服务类型").fill("New");
    await appDialog.getByLabel("申请保额").fill("50000");
    await appDialog.getByLabel("期望生效日期").fill("2026-10-01");
    await appDialog.getByRole("button", { name: "确认发起填表" }).click();
    await appDialog.waitFor({ state: "hidden", timeout: 15000 });

    await page.waitForURL(/\/workbench\?task_id=/, { timeout: 20000 });
    const firstTaskId = new URL(page.url()).searchParams.get("task_id");
    assert.ok(firstTaskId, "Expected initial task_id in workbench URL");

    await page.getByRole("button", { name: /签发/ }).waitFor({
      state: "visible",
      timeout: 90000,
    });
    await obs.capture("02-workbench-initial-fill");

    await checkReviewQueue(obs);

    // 3a. In-place correction on an existing exception field (without switching account)
    // Open catalog, try 资料不同 first, then scan 红色预警 / 全部字段 for an existing correctable profile field
    let correctedInPlace = false;
    for (const tabName of ["资料不同", "红色预警", "全部字段"]) {
      if (correctedInPlace) break;
      await page.locator("button.catalog").click();
      const cat = page.getByRole("dialog", { name: /复核清单/ });
      await cat.waitFor({ state: "visible", timeout: 10000 });
      await cat.getByRole("button", { name: new RegExp("^" + tabName + "\\s*\\d+$") }).click();
      const items = cat.locator(".scroll button.line");
      const count = await items.count();
      if (count === 0) {
        await cat.getByRole("button", { name: "关闭" }).click();
        await cat.waitFor({ state: "hidden", timeout: 10000 });
        continue;
      }
      const limit = tabName === "全部字段" ? Math.min(count, 25) : Math.min(count, 10);
      for (let i = 0; i < limit; i++) {
        await items.nth(i).click();
        await cat.waitFor({ state: "hidden", timeout: 10000 });
        const actionBtn = page.locator(".decision button").filter({ hasText: /修改档案|补录档案/ }).first();
        if (await actionBtn.isVisible()) {
          await actionBtn.click();
          const corrDialog = page.getByRole("dialog");
          await corrDialog.waitFor({ state: "visible", timeout: 10000 });
          await corrDialog
            .getByText(/正在调阅/)
            .waitFor({ state: "detached", timeout: 10000 })
            .catch(() => {});
          const editInput = corrDialog.getByLabel("修正为");
          if (await editInput.count()) {
            const adoptBtn = corrDialog.getByRole("button", { name: "用这个值" });
            if (await adoptBtn.count()) {
              await adoptBtn.first().click();
            } else {
              await editInput.fill(process.env.APD_SAMPLE_COMPANY_UPPER || "PACIFIC CREST OUTDOOR GEAR LLC");
            }
            await corrDialog.getByLabel("处理理由").fill("核对原件确认该异常字段取值");
            await corrDialog.getByRole("button", { name: "保存为新版档案" }).click();
            await corrDialog.getByText(/已保存为第 \d+ 版档案/).waitFor({
              state: "visible",
              timeout: 15000,
            });
            await corrDialog.getByRole("button", { name: "完成" }).click();
            await corrDialog.waitFor({ state: "hidden", timeout: 10000 });
            correctedInPlace = true;
            break;
          }
          await corrDialog.getByRole("button", { name: "关闭" }).click();
          await corrDialog.waitFor({ state: "hidden", timeout: 10000 });
        }
        if (i + 1 < limit) {
          await page.locator("button.catalog").click();
          await cat.waitFor({ state: "visible", timeout: 10000 });
          await cat.getByRole("button", { name: new RegExp("^" + tabName + "\\s*\\d+$") }).click();
        }
      }
    }
    assert.equal(correctedInPlace, true, "Expected at least one in-place correction before supplementation");

    // 3b. Supplement at least 1 missing field in-place on Workbench -> one-click refill!
    await page.locator("button.catalog").click();
    const catMissing = page.getByRole("dialog", { name: /复核清单/ });
    await catMissing.waitFor({ state: "visible", timeout: 10000 });
    await catMissing.getByRole("button", { name: /^全部字段/ }).click();
    await catMissing.getByLabel("查找表单项").fill("授权签字人");
    const signerItem = catMissing.locator(".scroll button.line").first();
    if ((await signerItem.count()) > 0) {
      await signerItem.click();
    } else {
      await catMissing.getByLabel("查找表单项").fill("");
      await catMissing.getByRole("button", { name: /^留空/ }).click();
      await catMissing.locator(".scroll button.line").first().click();
    }
    await catMissing.waitFor({ state: "hidden", timeout: 10000 });

    const suppBtn = page.locator(".decision button").filter({ hasText: /修改档案|补录档案/ }).first();
    await suppBtn.waitFor({ state: "visible", timeout: 10000 });
    await suppBtn.click();

    const suppDialog = page.getByRole("dialog");
    await suppDialog.waitFor({ state: "visible", timeout: 10000 });
    const targetLabel = await suppDialog.locator(".choice").filter({ hasText: "纠错或补录项" }).textContent();
    const isSigner = Boolean(targetLabel && targetLabel.includes("授权签字人"));
    await chooseDropdown(suppDialog, "原件", isSigner ? "EIN" : "公司章程");
    await suppDialog.getByLabel("证据页码").fill("1");
    const signerSnippet = process.env.APD_SAMPLE_SIGNER || "Marcus Hayes";
    const signerAlt = process.env.APD_SAMPLE_SIGNER_ALT || "MARCUS HAYES";
    await suppDialog.getByLabel("原文摘录").fill(isSigner ? signerSnippet : signerAlt);
    const valInput = (await suppDialog.getByLabel("补录值").count())
      ? suppDialog.getByLabel("补录值")
      : suppDialog.getByLabel("修正为");
    await valInput.fill(isSigner ? signerSnippet : signerAlt);
    await suppDialog.getByLabel("处理理由").fill("从IRS EIN通知书补录授权签字人信息");
    await obs.capture("03-workbench-supplement-form");

    await suppDialog.getByRole("button", { name: "保存为新版档案" }).click();
    const refillBtn = suppDialog.getByRole("button", { name: "用新版档案重填" });
    await refillBtn.waitFor({ state: "visible", timeout: 15000 });
    await obs.capture("04-profile-saved-ready-refill");

    // 4. One-click refill generates new fill task
    await refillBtn.click();
    await page.waitForFunction(
      (prevId) => {
        const currentId = new URLSearchParams(location.search).get("task_id");
        return Boolean(currentId && currentId !== prevId);
      },
      firstTaskId,
      { timeout: 20000 },
    );
    const secondTaskId = new URL(page.url()).searchParams.get("task_id");
    assert.ok(secondTaskId && secondTaskId !== firstTaskId, "Refill must generate a new task_id");

    await page.getByRole("button", { name: /签发/ }).waitFor({
      state: "visible",
      timeout: 90000,
    });
    await obs.capture("05-workbench-refilled-task");

    // 5. Confirm all red alerts and sign/export PDF
    await page.getByRole("button", { name: /签发/ }).click();
    const signDialog = page.getByRole("dialog", { name: "签发成品" });
    await signDialog.waitFor({ state: "visible", timeout: 10000 });
    await signDialog.getByRole("switch", { name: "已核对公司与模板版本" }).click();

    const alertChecks = signDialog.locator(".alert-check button.line");
    const alertCount = await alertChecks.count();
    for (let i = 0; i < alertCount; i++) {
      await alertChecks.nth(i).click();
    }
    await obs.capture("06-sign-dialog-confirmed");

    const [download] = await Promise.all([
      page.waitForEvent("download", { timeout: 20000 }),
      signDialog.getByRole("button", { name: "签发并下载" }).click(),
    ]);
    const savedPath = path.join(obs.downloadsDir, download.suggestedFilename());
    await download.saveAs(savedPath);
    const pdfHead = fs.readFileSync(savedPath).subarray(0, 5).toString("ascii");
    assert.equal(pdfHead, "%PDF-", `Downloaded file is not a PDF: ${savedPath}`);
    assert.ok(fs.statSync(savedPath).size > 1000, "Downloaded PDF is unexpectedly small");

    await signDialog.getByText("文件校验通过，已开始下载。").waitFor({
      state: "visible",
      timeout: 10000,
    });
    await obs.capture("07-sign-download-complete");
    obs.assertNoUnexpectedErrors();

    return {
      companyName,
      batchId,
      firstTaskId,
      secondTaskId,
      correctedInPlace,
      alertCount,
      downloadedPdf: savedPath,
    };
  } finally {
    await obs.close();
  }
}
