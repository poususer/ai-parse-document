import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(__dirname, "..", "..");

export const BASE_URL = process.env.APD_VERIFY_URL || "http://127.0.0.1:18080";
export const ADMIN_EMAIL = process.env.APD_DEV_ADMIN_EMAIL || "admin@local.dev";
export const OPERATOR_EMAIL = process.env.APD_DEV_OPERATOR_EMAIL || "user@local.dev";
export const DEFAULT_PASSWORD = process.env.APD_DEV_DEFAULT_PASSWORD || "Dev123456!";

export function resolveSamplePaths() {
  const templatePdf =
    process.env.APD_TEMPLATE_PDF ||
    path.join(
      REPO_ROOT,
      "docs",
      "Customs_Bond_Client_Application_Fillable空白表格.pdf",
    );
  assert.ok(fs.existsSync(templatePdf), `Missing template PDF: ${templatePdf}`);

  const candidateDirs = [
    process.env.APD_SAMPLE_DIR,
    path.join(REPO_ROOT, "docs", "manual-test-pack", "02_company_docs"),
  ].filter(Boolean);

  const sampleDir = candidateDirs.find((dir) => fs.existsSync(dir));
  assert.ok(
    sampleDir,
    `Missing sample directory in: ${candidateDirs.join(", ")}`,
  );

  const einPdf = path.join(
    sampleDir,
    process.env.APD_SAMPLE_EIN_PDF || "01_IRS_CP575A_EIN_Confirmation.pdf",
  );
  const articlesPdf = path.join(
    sampleDir,
    process.env.APD_SAMPLE_ARTICLES_PDF || "02_Oregon_Articles_of_Organization.pdf",
  );
  const noticePdf = path.join(
    sampleDir,
    process.env.APD_SAMPLE_NOTICE_PDF || "03_Oregon_Certificate_of_Good_Standing.pdf",
  );
  for (const file of [einPdf, articlesPdf, noticePdf]) {
    assert.ok(fs.existsSync(file), `Missing sample PDF: ${file}`);
  }
  return { templatePdf, sampleDir, einPdf, articlesPdf, noticePdf };
}

export async function launchBrowser() {
  const headless = process.env.APD_E2E_HEADLESS !== "0";
  const edgePath = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
  if (fs.existsSync(edgePath)) {
    return chromium.launch({
      headless,
      executablePath: edgePath,
    });
  }
  return chromium.launch({ headless, channel: "msedge" });
}

export async function createObservedPage(browser, artifactsDir, scenarioName) {
  const scenarioDir = path.join(artifactsDir, scenarioName);
  fs.mkdirSync(scenarioDir, { recursive: true });
  const downloadsDir = path.join(scenarioDir, "downloads");
  fs.mkdirSync(downloadsDir, { recursive: true });

  const context = await browser.newContext({
    acceptDownloads: true,
    viewport: { width: 1440, height: 960 },
  });
  const traceFlag = process.argv.indexOf("--trace");
  const trace = traceFlag !== -1 && process.argv[traceFlag + 1] === "on";
  if (trace) await context.tracing.start({ screenshots: true, snapshots: true });
  const page = await context.newPage();

  const errors = [];
  let allowExpected4xxCount = 0;
  page.on("pageerror", (err) => {
    errors.push(`pageerror: ${err.message}`);
  });
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      const text = msg.text();
      if (
        allowExpected4xxCount > 0 &&
        /Failed to load resource: the server responded with a status of 4\d\d/.test(text)
      ) {
        allowExpected4xxCount -= 1;
        return;
      }
      errors.push(`console.error: ${text}`);
    }
  });
  page.on("response", (res) => {
    if (res.status() >= 500) {
      errors.push(`HTTP ${res.status()} on ${res.request().method()} ${res.url()}`);
    }
  });

  async function capture(name) {
    const pngPath = path.join(scenarioDir, `${name}.png`);
    const ariaPath = path.join(scenarioDir, `${name}.aria.txt`);
    await page.screenshot({ path: pngPath, fullPage: false });
    const main = page.locator("main");
    if (await main.count()) {
      const snap = await main.ariaSnapshot();
      fs.writeFileSync(ariaPath, snap, "utf8");
    }
    return { pngPath, ariaPath };
  }

  return {
    context,
    async close() {
      try {
        if (trace) await context.tracing.stop({ path: path.join(scenarioDir, "trace.zip") });
      } finally {
        await context.close();
      }
    },
    page,
    scenarioDir,
    downloadsDir,
    errors,
    capture,
    async expectingHttp4xx(fn) {
      allowExpected4xxCount += 1;
      try {
        return await fn();
      } finally {
        allowExpected4xxCount = 0;
      }
    },
    assertNoUnexpectedErrors() {
      assert.deepEqual(
        errors,
        [],
        `Unexpected runtime errors in ${scenarioName}:\n${errors.join("\n")}`,
      );
    },
  };
}

export async function login(page, email, password = DEFAULT_PASSWORD) {
  await page.goto(BASE_URL + "/", { waitUntil: "networkidle" });
  const accountInput = page.getByLabel("账号");
  await accountInput.waitFor({ state: "visible", timeout: 15000 });
  await accountInput.fill(email);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "登录" }).click();
  await page.getByRole("navigation", { name: "功能导航" }).waitFor({
    state: "visible",
    timeout: 20000,
  });
}

export async function logout(page) {
  await page.getByRole("button", { name: "切换身份" }).click().catch(async () => {
    await page.locator("button.access").click();
  });
  const dialog = page.getByRole("dialog", { name: "当前身份" });
  await dialog.waitFor({ state: "visible", timeout: 10000 });
  await dialog.getByRole("button", { name: "退出并切换身份" }).click();
  await page.getByLabel("账号").waitFor({ state: "visible", timeout: 15000 });
}

export async function openNav(page, label) {
  const nav = page.getByRole("navigation", { name: "功能导航" });
  await nav.getByRole("button", { name: label }).click();
}

export async function chooseDropdown(container, label, optionText, searchText) {
  const choice = container
    .locator(".choice")
    .filter({ has: container.page().locator("small", { hasText: label }) })
    .first();
  await choice.locator("button").first().click();
  const optionsPanel = choice.locator(".options");
  await optionsPanel.waitFor({ state: "visible", timeout: 10000 });
  if (searchText !== undefined) {
    const searchInput = optionsPanel.getByLabel("搜索");
    await searchInput.waitFor({ state: "visible", timeout: 5000 });
    await searchInput.fill(searchText);
  }
  await optionsPanel.getByRole("button", { name: optionText }).first().click();
}

export async function ensureTemplatePublished(page, templatePdfPath, templateKey = "Customs-Bond-Client-App") {
  await login(page, ADMIN_EMAIL);
  await openNav(page, "模板管理");
  await page.getByRole("heading", { level: 1 }).waitFor({ state: "visible", timeout: 15000 });

  const existingPublished = await page
    .locator("header.top small")
    .textContent()
    .then((txt) => Boolean(txt && txt.includes("已发布")))
    .catch(() => false);

  if (!existingPublished) {
    await page.getByRole("button", { name: "导入模板" }).click();
    const dialog = page.getByRole("dialog", { name: "导入空白表单" });
    await dialog.waitFor({ state: "visible", timeout: 10000 });
    await dialog.getByLabel("模板名称").fill(templateKey);
    await dialog.locator('input[type="file"]').setInputFiles(templatePdfPath);
    await dialog.getByRole("button", { name: "导入并解析" }).click();
    await page.getByRole("button", { name: "发布草稿" }).waitFor({
      state: "visible",
      timeout: 60000,
    });
    await page.getByRole("button", { name: "发布草稿" }).click();
    const pubDialog = page.getByRole("dialog", { name: "发布模板草稿" });
    await pubDialog.waitFor({ state: "visible", timeout: 10000 });
    await pubDialog.getByRole("button", { name: "确认发布" }).click();
    await page.waitForFunction(
      () => document.querySelector("header.top small")?.textContent?.includes("已发布"),
      undefined,
      { timeout: 20000 },
    );
  }
  await logout(page);
}

export function createTempGoldAndPdfFiles(dir) {
  const goodGoldPath = path.join(dir, "good_gold.json");
  const badGoldPath = path.join(dir, "bad_gold.json");
  const cleanCopyPath = path.join(dir, "clean_redacted_sample.txt");
  const noisyCopyPath = path.join(dir, "noisy_redacted_sample.txt");

  fs.writeFileSync(
    goodGoldPath,
    JSON.stringify(
      {
        fields: {
          "company.legal_name": "PACIFIC CREST OUTDOOR GEAR LLC",
          "company.ein": "85-4193620",
          "company.registration_state": "OR",
        },
        expected_nulls: [],
        allowed_evidence: {},
      },
      null,
      2,
    ),
    "utf8",
  );
  fs.writeFileSync(
    badGoldPath,
    JSON.stringify(
      {
        fields: {
          "company.legal_name": "UNREDACTED SAMPLE LLC",
          "company.ein": "12-3456789",
        },
        expected_nulls: [],
        allowed_evidence: {},
      },
      null,
      2,
    ),
    "utf8",
  );
  fs.writeFileSync(
    cleanCopyPath,
    "Legal Name: PACIFIC CREST OUTDOOR GEAR LLC\nEIN: [REDACTED_EIN]\nState: OR\nCity: PORTLAND\n",
    "utf8",
  );
  fs.writeFileSync(
    noisyCopyPath,
    "Legal Name: UNREDACTED SAMPLE LLC\nNotice: contains noisy unmasked draft text\n",
    "utf8",
  );

  return { goodGoldPath, badGoldPath, cleanCopyPath, noisyCopyPath };
}

export function defaultArtifactsDir() {
  return process.env.APD_E2E_ARTIFACTS || path.join(os.tmpdir(), "apd-e2e-proof");
}
