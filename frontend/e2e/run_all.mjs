import fs from "node:fs";
import path from "node:path";
import { BASE_URL, defaultArtifactsDir, launchBrowser } from "./helpers.mjs";
import { runScenario1 } from "./s1_operator_loop.mjs";
import { runScenario2 } from "./s2_refresh_lookup.mjs";
import { runScenario3 } from "./s3_admin_rbac.mjs";
import { runScenario4 } from "./s4_reviewer_queue.mjs";

const args = process.argv.slice(2);
const onlyArg = args.find((a) => a.startsWith("--only="));
const only = onlyArg ? new Set(onlyArg.slice("--only=".length).split(",")) : null;
const artifactsArg = args.find((a) => a.startsWith("--artifacts="));
const artifactsDir = artifactsArg ? artifactsArg.slice("--artifacts=".length) : defaultArtifactsDir();

fs.mkdirSync(artifactsDir, { recursive: true });

async function main() {
  const health = await fetch(BASE_URL + "/healthz");
  if (!health.ok) {
    throw new Error(`Backend not healthy at ${BASE_URL}/healthz: HTTP ${health.status}`);
  }
  const browser = await launchBrowser();
  const report = { baseUrl: BASE_URL, artifactsDir, results: {} };

  try {
    let s1Data = null;
    if (!only || only.has("s1") || only.has("s2") || only.has("s3")) {
      s1Data = await runScenario1(browser, artifactsDir);
      report.results.s1 = { status: "passed", ...s1Data };
      console.log("[PASS] Scenario 1: Operator closed loop", s1Data);
    }

    if (!only || only.has("s2")) {
      const s2Data = await runScenario2(browser, artifactsDir, s1Data);
      report.results.s2 = { status: "passed", ...s2Data };
      console.log("[PASS] Scenario 2: Refresh & lookup", s2Data);
    }

    if (!only || only.has("s3")) {
      const s3Data = await runScenario3(browser, artifactsDir, s1Data);
      report.results.s3 = { status: "passed", ...s3Data };
      console.log("[PASS] Scenario 3: Admin RBAC & scope isolation", s3Data);
    }

    if (!only || only.has("s4")) {
      const s4Data = await runScenario4(browser, artifactsDir);
      report.results.s4 = { status: "passed", ...s4Data };
      console.log("[PASS] Scenario 4: Reviewer queue & freeze", s4Data);
    }

    const summaryPath = path.join(artifactsDir, "summary.json");
    fs.writeFileSync(summaryPath, JSON.stringify(report, null, 2), "utf8");
    console.log("E2E SUMMARY:", summaryPath);
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error("E2E FAILED:", err);
  process.exit(1);
});
