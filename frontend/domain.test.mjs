import test from "node:test";
import assert from "node:assert/strict";
import { auditTrack, canPromote, correctionEvidence, defaultItems, formatBusinessValue, geometry, latestSnapshot, progressUpdate, redAlerts, sources, taskPosition } from "./src/domain.ts";

test("PDF rectangles use a bottom-left origin and the server's raster DPI", () => {
  const page = { width: 1275, height: 1650 };
  const box = geometry({ rect: [36, 648, 576, 720] }, page, 150);
  assert.ok(Math.abs(box.xPct - 100/17) < 0.0001);
  assert.ok(Math.abs(box.yPct - 100/11) < 0.0001);
  assert.ok(Math.abs(box.hPct - 100/11) < 0.0001);
});

test("one source used for several address components has one trace, conflicting values stay separate", () => {
  const item = { doc_id: "doc", page: 2, element_id: "row", evidence_snippet: "city" };
  assert.equal(sources({ conflicts: [], evidence: [item, item] }).length, 1);
  const candidates = [{ ...item, normalized_value: "a" }, { ...item, normalized_value: "b" }];
  assert.deepEqual(sources({ conflicts: [{ candidates }] }), candidates);
});

test("only empty eligible fields and applied template defaults enter the default review", () => {
  const blank = { mapping: { default_rule: { enabled: true } }, output_value: null, evidence: [], conflicts: [] };
  const applied = { ...blank, output_value: "N", value_source_tier: "TEMPLATE_DEFAULT" };
  assert.deepEqual(defaultItems([blank, { ...blank, conflicts: [{}] }, { ...blank, evidence: [{}] },
    { ...blank, output_value: "Y" }, { ...blank, mapping: null }, applied]), [blank, applied]);
});

test("signing requires a separate check per red field, with a fallback for document alerts", () => {
  const report = { uncovered_documents: [], has_red_alerts: true };
  const fields = [{ alert_level: "RED", name: "甲" }, { alert_level: "YELLOW" }, { alert_level: "RED", name: "乙" }];
  assert.deepEqual(redAlerts({}, report, fields), ["甲 · 留空", "乙 · 留空"]);
  assert.equal(redAlerts({}, report, []).length, 1);
  assert.equal(redAlerts({}, { ...report, has_red_alerts: false }, []).length, 0);
});

test("business values localize boolean enums and preserve readable text", () => {
  for (const [input, expected] of [
    ["Y", "是"], ["y", "是"], ["Yes", "是"], ["yes", "是"], ["YES", "是"], ["true", "是"], ["True", "是"], [true, "是"],
    ["N", "否"], ["n", "否"], ["No", "否"], ["no", "否"], ["NO", "否"], ["false", "否"], ["False", "否"], [false, "否"],
  ]) {
    assert.equal(formatBusinessValue(input), expected);
  }
  assert.equal(formatBusinessValue(null), "留空");
  assert.equal(formatBusinessValue("   "), "留空");
  assert.equal(formatBusinessValue("", "暂无依据"), "暂无依据");
  assert.equal(formatBusinessValue("正常文本"), "正常文本");
});

test("business values hide raw JSON objects, arrays and UUID identifiers", () => {
  for (const input of ['{"flag":"Y"}', '{ "name": "张三" }', "[1,2,3]", '["Y","N"]', '[{"a":1}]', "{}", "[]"]) {
    assert.equal(formatBusinessValue(input), "结构化内容");
  }
  const uuid = "123e4567-e89b-12d3-a456-426614174000";
  assert.equal(formatBusinessValue(uuid), "（编号已隐藏）");
  assert.equal(formatBusinessValue(`凭证 ${uuid.toUpperCase()} 已归档`), "凭证 （编号已隐藏） 已归档");
});

test("red alerts format field values before presenting signing confirmations", () => {
  const report = { uncovered_documents: [], has_red_alerts: false };
  const fields = [
    { alert_level: "RED", name: "声明一", output_value: "Y" },
    { alert_level: "RED", name: "声明二", output_value: "N" },
    { alert_level: "RED", name: "声明三", output_value: "Yes" },
    { alert_level: "RED", name: "声明四", output_value: "No" },
    { alert_level: "RED", name: "明细", output_value: '{"amount":100}' },
    { alert_level: "RED", name: "编号", output_value: "123e4567-e89b-12d3-a456-426614174000" },
    { alert_level: "YELLOW", name: "忽略", output_value: "Y" },
  ];
  assert.deepEqual(redAlerts({}, report, fields), [
    "声明一 · 是", "声明二 · 否", "声明三 · 是", "声明四 · 否",
    "明细 · 结构化内容", "编号 · （编号已隐藏）",
  ]);
});

test("promotion binds an enforceable passing verdict to the same successful offline run", () => {
  const verdict = { run_id: "r", gate_mode: "ENFORCE", gate_status: "PASS", can_cutover: true,
    hard_failure_reasons: [], threshold_failure_reasons: [], insufficient_reasons: [] };
  const report = { task_id: "r", mode: "REGRESSION", status: "SUCCEEDED", gate_mode: "ENFORCE",
    gate_status: "PASS", gate_verdict: verdict };
  assert.equal(canPromote(report, "PASS"), true);
  for (const patch of [{ mode: "ONLINE" }, { status: "PARTIAL_SUCCESS" }, { gate_mode: "REPORT_ONLY" },
    { gate_verdict: null }, { task_id: "different" }, { gate_status: "INSUFFICIENT" },
    { gate_verdict: { ...verdict, can_cutover: false } }, { gate_verdict: { ...verdict, hard_failure_reasons: ["blocked"] } }]) {
    assert.equal(canPromote({ ...report, ...patch }, "PASS"), false);
  }
  assert.equal(canPromote(report, "FAIL"), false);
});

test("the fill rail distinguishes failure during rendering from completed work", () => {
  const task = { kind: "FILL", stage: "RENDER", status: "FAILED" };
  assert.equal(taskPosition(task).position, 4/6);
  assert.equal(taskPosition({ ...task, status: "PARTIAL_SUCCESS" }).position, 1);
  assert.deepEqual(taskPosition({ kind: "LLM_EVAL", stage: "MAP", status: "RUNNING" }).stages,
    ["VALIDATE", "EXTRACT", "MAP", "SCORE", "REPORT"]);
});

test("polls and SSE cannot undo a cancellation or move back to an earlier revision", () => {
  const active = { revision: 3, status: "RUNNING", cancel_requested: true };
  assert.equal(latestSnapshot(active, { revision: 2, status: "RUNNING" }), active);
  assert.equal(latestSnapshot(active, { revision: 4, status: "RUNNING" }).cancel_requested, true);
  const end = { revision: 5, status: "CANCELLED" };
  assert.equal(latestSnapshot(active, end), end);
  assert.equal(latestSnapshot(end, active), end);
});

test("only verifiable evidence references enter the correction request", () => {
  const ref = { doc_id: "doc", artifact_id: "version", page: 2, element_id: "line",
    evidence_snippet: "Name", bbox: [0,0,.8,.9] };
  assert.deepEqual(correctionEvidence({ ...ref, normalized_value: "Name", authority_level: 2 }), ref);
});

test("preview, ticket issuance and actual export are distinct audit events", () => {
  assert.deepEqual(["PREVIEW_PAGE_VIEW", "DOWNLOAD_ISSUED", "PDF_DOWNLOAD_EXPORT", "AUTH_LOGIN"].map(auditTrack),
    ["预览", "签发", "下载", "其他"]);
});

test("server-sent stage and evaluation progress use separate event headers", () => {
  const task = { task_id: "a", status: "RUNNING", stage: "MAP", revision: 4, completed_units: 0 };
  const stage = progressUpdate('id: 9\nevent: stage_changed\ndata: {"task_id":"a","stage":"SCORE","revision":5}', task);
  assert.equal(stage.stage, "SCORE");
  const next = progressUpdate('event: eval_progress\ndata: {"task_id":"a","revision":6,"completed_units":4}', stage);
  assert.equal(next.completed_units, 4);
  assert.equal(next.stage, "SCORE");
  assert.equal(progressUpdate(": heartbeat", next), undefined);
  assert.equal(progressUpdate('event: stage_changed\ndata: {"task_id":"b","revision":7}', next), undefined);
});
