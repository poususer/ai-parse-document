import test from "node:test";
import assert from "node:assert/strict";
import { ApiError, errorText } from "./src/api.ts";
import { indexReviewChecks, isBlank, reviewQueues, reviewSources, reviewWarning } from "./src/domain.ts";
import { actionName, allowed, reasonLabel } from "./src/audit.ts";
import { applicationChanges, applicationPaths, buildDocumentLabels, centerBboxScroll, clampTraceAnchor, clampZoomScale, correctionTarget, grantPayload, invalidSelection, matchDocuments,
  objectQuery, previewDpi, profileEvidence, sampleNeedsReview, selectedItem, taskDestination, zoomScaleForPreset } from "./src/domain.ts";
import { auditTrack, canPromote, correctionEvidence, defaultItems, formatBusinessValue, geometry, latestSnapshot, progressUpdate, redAlerts, sources, taskPosition } from "./src/domain.ts";

test("review counts fields once across overlapping issues and omits normal optional blanks", () => {
  const filled = { field_id: "ok", output_value: "N", page: 1, conflicts: [], render_status: "VERIFIED", alert_level: "GREEN" };
  const blank = { ...filled, field_id: "optional", output_value: null, render_status: "BLANK",
    alert_level: "YELLOW", value_source_tier: "ABSTAIN_NULL", reason: "NO_SOURCE_VALUE" };
  const red = { ...blank, field_id: "red", alert_level: "RED", mapping: { required: true } };
  const required = { ...blank, field_id: "missing", template_field_id: "required" };
  const difference = { ...filled, field_id: "diff", conflicts: [{}, {}], alert_level: "YELLOW" };
  const failed = { ...filled, field_id: "failed", render_status: "FAILED" };
  const applied = { ...filled, field_id: "default", value_source_tier: "TEMPLATE_DEFAULT", alert_level: "YELLOW" };
  const check = { ...filled, field_id: "check", reason: "BELOW_CONFIRMATION_THRESHOLD" };
  const fields = [blank, filled, required, difference, failed, red, applied, check];
  const queues = reviewQueues(fields, ["red", "required"]);
  assert.deepEqual(queues.需核对, [red, failed, required, difference, applied, check]);
  assert.deepEqual(queues.红色预警, [red]);
  assert.deepEqual(queues.必填缺失, [required, red]);
  assert.deepEqual(queues.资料不同, [difference]);
  assert.deepEqual(queues.核对默认值, [applied]);
  assert.deepEqual(queues.其他提醒, [check]);
  assert.deepEqual(queues.已填, [filled, difference, applied, check]);
  assert.deepEqual(queues.留空, [blank, required, red]);
  assert.deepEqual(queues.全部字段, fields);
  assert.deepEqual(reviewQueues([blank, filled], []).需核对, []);
  assert.equal(isBlank({ output_value: "  " }), true);
  for (const output_value of ["0", 0, false, "否"]) assert.equal(isBlank({ output_value }), false);
});

test("guidance is based only on the current field's failed quality checks", () => {
  const field = { field_id: "name", template_field_id: "template" };
  const check = { ref_id: "name", scope: "FIELD", passed: false, check_name: "historical_date" };
  const checks = [{ ...check, ref_id: "other" }, { ...check, scope: "DOCUMENT" }, { ...check, passed: true }];
  assert.equal(reviewWarning(field, { checks }), "");
  assert.match(reviewWarning(field, { checks: [...checks, check] }), /日期/);
  assert.match(reviewWarning(field, { checks: [{ ...check, ref_id: "template", check_name: "ein_format" }] }), /号码/);
});

test("each review category follows the page and field coordinates without changing the report", () => {
  const field = { conflicts: [], alert_level: "RED", page: 1 };
  const right = { ...field, pct_rect: { yPct: 12, xPct: 55 } };
  const left = { ...field, pct_rect: { yPct: 12, xPct: 5 } };
  const last = { ...field, page: 2 };
  const fields = [last, right, left];
  assert.deepEqual(reviewQueues(fields, []).红色预警, [left, right, last]);
  assert.deepEqual(fields, [last, right, left]);
});

test("grouping preserves exact spelling, the source index and every page beyond the first three", () => {
  const current = { doc_id: "A", page: 1, normalized_value: "PacificCrest", evidence_snippet: "PacificCrest" };
  const other = { ...current, doc_id: "EIN", normalized_value: "PACIFICCREST" };
  const matches = [1, 2, 3, 4].map(page => ({ ...current, page }));
  const field = { conflicts: [{ candidates: [other, ...matches] }], output_value: "PacificCrest",
    inputs: [{}], render_status: "VERIFIED", value_source_tier: "DOCUMENT_EXTRACTED" };
  const result = reviewSources(field);
  assert.equal(result.caseOnly, true);
  assert.deepEqual(result.groups.map(group => [group.matches, group.items.length]), [[true, 4], [false, 1]]);
  assert.deepEqual(result.records, [...matches, other]);
  assert.equal(reviewSources({ ...field, inputs: [{}, {}] }).caseOnly, false);
  assert.equal(reviewSources({ ...field, render_status: "FAILED" }).groups.some(group => group.matches), false);
  const composite = reviewSources({ ...field, conflicts: ["first", "second"].map(field_path => ({
    field_path, candidates: [{ ...current }],
  })) });
  assert.deepEqual(composite.groups.map(group => group.path), ["first", "second"]);
  assert.equal(composite.records.length, 2);
});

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

test("sources deduplicates same block with different snippets, collapses composite blocks, and keeps distinct conflict values", () => {
  const noisy = { doc_id: "d1", page: 1, element_id: "p1-e7", evidence_snippet: "1500 11th Street Date Filed: 9/9/2026" };
  const clean = { doc_id: "d1", page: 1, element_id: "p1-e7", evidence_snippet: "Date Filed: 9/9/2026" };
  const bare = { doc_id: "d1", page: 1, element_id: "p1-e7", evidence_snippet: "9/9/2026" };
  const deduped = sources({ conflicts: [], evidence: [noisy, bare, clean] });
  assert.equal(deduped.length, 1);
  assert.equal(deduped[0].evidence_snippet, "Date Filed: 9/9/2026");

  // Composite field (e.g. b019) repeating 2 blocks x 4 paths = 8 items collapses to 2 blocks
  const blockA = { doc_id: "d1", page: 1, element_id: "p1-e4", evidence_snippet: "SACRAMENTO, CA 95814" };
  const blockB1 = { doc_id: "d2", page: 1, element_id: "p1-e8", evidence_snippet: "1500 11th St Sacramento, CA 95814" };
  const blockB2 = { doc_id: "d2", page: 1, element_id: "p1-e8", evidence_snippet: "Principal Address: Sacramento, CA 95814" };
  const composite = sources({
    conflicts: [],
    evidence: [blockA, blockB1, blockA, blockB2, blockA, blockB1, blockA, blockB2],
  });
  assert.equal(composite.length, 2);
  assert.equal(composite[1].evidence_snippet, "Principal Address: Sacramento, CA 95814");

  // Conflicts: same block + same normalized_value collapses to cleanest snippet, different normalized_value stays separate
  const conflictDeduped = sources({
    conflicts: [{
      candidates: [
        { ...noisy, normalized_value: "2026-09-09" },
        { ...clean, normalized_value: "2026-09-09" },
        { ...bare, normalized_value: "2026-09-10" },
      ],
    }],
    evidence: [],
  });
  assert.equal(conflictDeduped.length, 2);
  assert.equal(conflictDeduped[0].evidence_snippet, "Date Filed: 9/9/2026");
  assert.equal(conflictDeduped[1].normalized_value, "2026-09-10");
});

test("buildDocumentLabels derives concise labels with full filenames and handles collisions safely", () => {
  const labels = buildDocumentLabels([
    { doc_id: "d1", filename: "Pacific Crest Outdoor Gear LLC——EIN.pdf" },
    { doc_id: "d2", filename: "Pacific Crest Outdoor Gear LLC——公司章程.pdf" },
    { doc_id: "d3", filename: "Pacific Crest Outdoor Gear LLC——申请通知书.pdf" },
  ]);
  assert.deepEqual(labels.d1, { label: "EIN", fullName: "Pacific Crest Outdoor Gear LLC——EIN.pdf" });
  assert.deepEqual(labels.d2, { label: "公司章程", fullName: "Pacific Crest Outdoor Gear LLC——公司章程.pdf" });
  assert.deepEqual(labels.d3, { label: "申请通知书", fullName: "Pacific Crest Outdoor Gear LLC——申请通知书.pdf" });

  // Collision falls back to full stem without extension
  const collided = buildDocumentLabels([
    { doc_id: "a", filename: "甲方——EIN.pdf" },
    { doc_id: "b", filename: "乙方——EIN.pdf" },
  ]);
  assert.equal(collided.a.label, "甲方——EIN");
  assert.equal(collided.b.label, "乙方——EIN");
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

test("explicit URL objects never fall back to a different record after refresh", () => {
  const items = [{ id: "a" }, { id: "b" }];
  assert.equal(selectedItem(items, "", x => x.id), items[0]);
  assert.equal(selectedItem(items, "b", x => x.id), items[1]);
  assert.equal(selectedItem(items, "expired", x => x.id), undefined);
  const id = "123e4567-e89b-12d3-a456-426614174000";
  for (const name of ["task_id","batch_id","company_id","dataset_id","template_id","run_id"]) {
    const params = new URLSearchParams(objectQuery({ [name]: id, unused: "" }));
    assert.equal(params.get(name), id);
    assert.equal(params.has("unused"), false);
    assert.equal(invalidSelection(params), false);
    params.append(name, id);
    assert.equal(invalidSelection(params), true);
    params.set(name, "../tasks");
    assert.equal(invalidSelection(params), true);
    params.set(name, "");
    assert.equal(invalidSelection(params), true);
  }
});

test("task routing separates the document from its batch and the dataset from its run", () => {
  const snapshot = { task_id: "job", batch_id: "packet", template_id: "form", resource_id: "document" };
  assert.equal(taskDestination({ ...snapshot, kind: "PARSE" }), "packet");
  assert.equal(taskDestination({ ...snapshot, kind: "PARSE", batch_id: null }), undefined);
  assert.equal(taskDestination({ ...snapshot, kind: "TEMPLATE_IMPORT" }), "form");
  for (const kind of ["FILL","PARSER_EVAL","LLM_EVAL"]) {
    assert.equal(taskDestination({ ...snapshot, kind, resource_id: "dataset" }), "job");
  }
});

test("resume matches unfinished originals by filename and size, independent of picker order", () => {
  const a = { filename: "甲.pdf", size_bytes: 28, upload_status: "UPLOADING", received_parts: [2] };
  const b = { filename: "乙.pdf", size_bytes: 32, upload_status: "UPLOADING", received_parts: [] };
  const done = { ...a, upload_status: "READY" };
  const files = [{ name: "乙.pdf", size: 32 }, { name: "甲.pdf", size: 28 }];
  assert.deepEqual(matchDocuments([a,b,done], files), [b,a]);
  assert.deepEqual(matchDocuments([done], []), []);
  assert.equal(matchDocuments([a,b], files.slice(0,1)), undefined);
  assert.equal(matchDocuments([a,b], [files[0],files[0]]), undefined);
  assert.equal(matchDocuments([a,a], [files[1],files[1]]), undefined);
  assert.equal(matchDocuments([b], [{ name: "乙.pdf", size: 31 }]), undefined);
});

test("missing static inputs are supplemented by path while application edits stay in the task", () => {
  assert.deepEqual(correctionTarget("company.ein", "field"), { profile_field_id: "field" });
  assert.deepEqual(correctionTarget("address.registered.agent"), { standard_path: "address.registered.agent" });
  for (const path of ["", "application.requested_service", "ad_hoc.number"]) assert.equal(correctionTarget(path), undefined);
  const app = "application.requested_service";
  const paths = applicationPaths([{ field_paths: ["company.ein", app] }, { field_paths: [app] }]);
  assert.deepEqual(paths, [app]);
  assert.deepEqual(applicationChanges({ [app]: " 项目 ", "company.ein": "invalid", "application.reason": " " }),
    { [app]: { value: "项目", evidence: [] } });
});

test("grant payloads restrict administrator and batch scopes and support clearing expiry", () => {
  const expiry = "2030-01-01T00:00:00Z";
  const admin = grantPayload("ADMIN","company","c",["b"],true,expiry,false);
  assert.equal(admin.company_id, null);
  assert.equal(admin.expires_at, "2030-01-01T00:00:00.000Z");
  assert.deepEqual(admin.permissions, ["eval.trace.read"]);
  const operator = grantPayload("OPERATOR","company","c",["b"],true,"",false);
  assert.equal(operator.company_id, "c");
  assert.deepEqual(operator.permissions, ["sensitive.download"]);
  assert.deepEqual(grantPayload("REVIEWER","batch","c",["a","b"],true,"",true),
    { permissions: ["sensitive.download","batch:a","batch:b"], expires_at: null, clear_expires_at: true });
  assert.throws(() => grantPayload("REVIEWER","batch","",[],false,"",false));
});

test("rejected and replacement copies block freezing until independent approval", () => {
  for (const release_decision of ["REJECT", null]) {
    assert.ok(sampleNeedsReview({ redacted_copy: true, release_decision }));
  }
  assert.equal(sampleNeedsReview({ redacted_copy: true, release_decision: "APPROVE" }), false);
  assert.equal(sampleNeedsReview({ redacted_copy: false }), false);
  assert.equal(actionName({ action: "EVAL_SAMPLE_RELEASE_REVIEW" }), "脱敏副本复核");
  assert.equal(actionName({ action: "FEEDBACK_REVIEWED", resource_type: "EVAL_SAMPLE" }), "脱敏副本复核决定");
  assert.equal(reasonLabel("PII_RESIDUE_FOUND"), "残留个人信息");
  assert.equal(allowed("ALLOWED"), true);
  assert.equal(allowed("DENY"), false);
});

test("API issues retain backend detail and localize field references without leaking identifiers", () => {
  const id = "123e4567-e89b-12d3-a456-426614174000";
  const detail = "Required template field 'field_1' must be mapped before publish";
  const error = new ApiError(422, "TEMPLATE_MAPPING_INVALID", detail, [
    { scope: "FIELD", ref_id: id, code: "TEMPLATE_MAPPING_INVALID" },
  ]);
  assert.equal(error.backendMessage, detail);
  assert.equal(error.issues[0].ref_id, id);
  assert.match(errorText(error, { [id]: "注册代理" }), /必填项.*注册代理/);
  assert.doesNotMatch(errorText(error), /123e4567|field_1/);
  assert.match(errorText(new ApiError(400,"REQ_INVALID","封包尚未完成")), /封包尚未完成/);
  assert.doesNotMatch(errorText(new ApiError(400,"REQ_INVALID",'{"message":"原始报文"}')), /原始报文/);
});

test("preview DPI upgrades to 300 at >=150% zoom, expanded split, or fullscreen modal", () => {
  assert.equal(previewDpi({ scale: 0.78 }), 240);
  assert.equal(previewDpi({ scale: 1 }), 240);
  assert.equal(previewDpi({ scale: 1.25 }), 240);
  assert.equal(previewDpi({ scale: 1.49 }), 240);
  assert.equal(previewDpi({ scale: 1.496 }), 300);
  assert.equal(previewDpi({ scale: 1.5 }), 300);
  assert.equal(previewDpi({ scale: 2 }), 300);
  assert.equal(previewDpi({ scale: 1, expanded: true }), 300);
  assert.equal(previewDpi({ scale: 0.78, fullscreen: true }), 300);
});

test("zoom presets compute fit-page, fit-width and bounded wheel zoom scales", () => {
  const sheet = { width: 1275, height: 1650 };
  const vp = { width: 700, height: 740 };
  const fitPage = zoomScaleForPreset("fit-page", vp, sheet);
  assert.ok(Math.abs(vp.width * fitPage * (sheet.height / sheet.width) - vp.height) < 0.5);
  assert.equal(zoomScaleForPreset("fit-width", vp, sheet), 1);
  assert.equal(zoomScaleForPreset("125", vp, sheet), 1.25);
  assert.equal(zoomScaleForPreset("150", vp, sheet), 1.5);
  assert.equal(zoomScaleForPreset("200", vp, sheet), 2);
  assert.equal(zoomScaleForPreset("fit-page", { width: 700, height: 1100 }, sheet), 1);
  assert.equal(clampZoomScale(0.1), 0.5);
  assert.equal(clampZoomScale(4.2), 2.5);
  assert.equal(clampZoomScale(1.376), 1.38);
  assert.equal(clampZoomScale(Number.NaN), 1);
});

test("trace anchors stay exact inside viewport and clamp gracefully to viewport edges when scrolled or zoomed", () => {
  const vp = { left: 100, right: 800, top: 80, bottom: 780 };
  const pct = { yPct: 50, hPct: 10 }; // center at 55%

  const inside = clampTraceAnchor({ left: 140, right: 760, top: 100, height: 800 }, vp, pct);
  assert.deepEqual(inside, { x: 760, y: 540, clippedTop: false, clippedBottom: false, clippedRight: false });

  const scrolledAbove = clampTraceAnchor({ left: 140, right: 760, top: -500, height: 800 }, vp, pct);
  assert.equal(scrolledAbove.y, 90);
  assert.equal(scrolledAbove.clippedTop, true);
  assert.equal(scrolledAbove.clippedBottom, false);

  const scrolledBelow = clampTraceAnchor({ left: 140, right: 760, top: 600, height: 800 }, vp, pct);
  assert.equal(scrolledBelow.y, 770);
  assert.equal(scrolledBelow.clippedTop, false);
  assert.equal(scrolledBelow.clippedBottom, true);

  const zoomedWide = clampTraceAnchor({ left: 40, right: 1200, top: 100, height: 1000 }, vp, pct);
  assert.equal(zoomedWide.x, 800);
  assert.equal(zoomedWide.clippedRight, true);
});

test("profileEvidence deduplicates same document block to cleanest snippet and preserves distinct conflict values", () => {
  const noisy = { doc_id: "d1", page: 1, element_id: "p1-e2", evidence_snippet: "Header | Company: Pacific Crest LLC" };
  const clean = { doc_id: "d1", page: 1, element_id: "p1-e2", evidence_snippet: "Company: Pacific Crest LLC" };
  const empty = { doc_id: "d1", page: 1, element_id: "p1-e9", evidence_snippet: "" };
  const deduped = profileEvidence({ conflicts: [], evidence: [empty, noisy, clean] });
  assert.equal(deduped.length, 1);
  assert.equal(deduped[0].evidence_snippet, "Company: Pacific Crest LLC");

  const conflicted = profileEvidence({
    conflicts: [{
      candidates: [
        { ...noisy, normalized_value: "Pacific Crest LLC" },
        { ...clean, normalized_value: "Pacific Crest LLC" },
        { doc_id: "d2", page: 2, element_id: "p2-e1", evidence_snippet: "Name: Pacific Crest Outdoor Gear LLC", normalized_value: "Pacific Crest Outdoor Gear LLC" },
      ],
    }],
    evidence: [clean],
  });
  assert.equal(conflicted.length, 2);
  assert.equal(conflicted[0].evidence_snippet, "Company: Pacific Crest LLC");
  assert.equal(conflicted[1].normalized_value, "Pacific Crest Outdoor Gear LLC");

  // Falls back to evidence if conflict candidates lack both snippet and bbox
  const fallback = profileEvidence({
    conflicts: [{ candidates: [empty] }],
    evidence: [{ doc_id: "d3", page: 1, element_id: "p1-e1", evidence_snippet: "", bbox: [0.1, 0.2, 0.3, 0.4] }],
  });
  assert.equal(fallback.length, 1);
  assert.deepEqual(fallback[0].bbox, [0.1, 0.2, 0.3, 0.4]);
});

test("centerBboxScroll centers bbox across zoom scales and clamps negative scroll targets", () => {
  const vpRect = { left: 100, top: 80 };
  const scroll = { clientWidth: 1000, clientHeight: 600, scrollLeft: 0, scrollTop: 0 };
  // Paper 1200x1600, bbox center at (0.5, 0.75) -> paper local (600, 1200), client (700, 1280)
  const centered = centerBboxScroll({ left: 100, top: 80, width: 1200, height: 1600 }, vpRect, scroll, [0.4, 0.7, 0.6, 0.8]);
  assert.deepEqual(centered, { left: 100, top: 900 });

  // At 200% zoom (paper 2400x3200), bbox center scales proportionally
  const zoomed = centerBboxScroll({ left: 100, top: 80, width: 2400, height: 3200 }, vpRect, scroll, [0.4, 0.7, 0.6, 0.8]);
  assert.deepEqual(zoomed, { left: 700, top: 2100 });

  // Top-left bbox clamps to 0
  const clamped = centerBboxScroll({ left: 100, top: 80, width: 1200, height: 1600 }, vpRect, scroll, [0.02, 0.02, 0.1, 0.08]);
  assert.deepEqual(clamped, { left: 0, top: 0 });
});

test("indexed warnings preserve first failure across both IDs and repeated checks", () => {
  const fields = Array.from({ length: 166 }, (_, i) => ({ field_id: "f" + i, template_field_id: "t" + i }));
  const checks = fields.flatMap((f, i) => [
    { ref_id: f.field_id, scope: "DOCUMENT", passed: false, check_name: "historical_date" },
    { ref_id: f.field_id, scope: "FIELD", passed: true, check_name: "historical_date" },
    { ref_id: i % 2 ? f.field_id : f.template_field_id, scope: "FIELD", passed: false, check_name: "zip_format" },
    { ref_id: f.field_id, scope: "FIELD", passed: false, check_name: "email_format" },
    { ref_id: f.template_field_id, scope: "FIELD", passed: false, check_name: "email_format" },
  ]);
  const index = indexReviewChecks({ checks });
  for (const f of fields) assert.equal(reviewWarning(f, index), "邮编格式有误，请核对邮编。");
  assert.equal(reviewWarning(fields[0], indexReviewChecks({})), "");
  assert.equal(reviewWarning(fields[0], indexReviewChecks({ checks: checks.toReversed() })), "邮箱格式有误，请核对地址。");
});
