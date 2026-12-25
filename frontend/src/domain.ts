export interface Task {
  task_id: string;
  status: string;
  completed_units: number;
  total_units: number;
  last_event_id: string;
  cancel_requested: boolean;
}
export type Application = Record<string, { value: unknown; evidence: Source[] }>;
export interface Fill extends Task {
  batch_id: string | null;
  application: Application;
  company_id: string | null;
  base_profile_version_id: string | null;
  template_id: string;
  as_of_date: string;
  defaults_applied: boolean;
  source_task_id: string | null;
  task_trust_score: number | null;
  has_red_alerts: boolean;
  pdf_available: boolean;
}
export interface Company {
  company_id: string;
  display_name: string;
  active_profile_version_id: string | null;
}
export interface Profile {
  profile_version_id: string;
  version_no: number;
  batch_id: string | null;
  as_of_date: string;
}
export interface Template {
  template_id: string;
  template_key: string;
  version_no: number;
  status: string;
  mode: string;
  page_count: number;
  field_count: number;
  revision: number;
  created_at: string;
}
export interface TemplateDetail extends Template {
  rule_version: string;
}
export interface Rule {
  enabled: boolean;
  rule_id: string;
  rule_version: string;
  conditions: Record<string, unknown>;
  value: string;
}
export interface Widget {
  page: number;
  rect: [number, number, number, number];
  rotation: number;
}
export interface Mapping extends Widget {
  template_field_id: string;
  field_id: string;
  tu: string | null;
  widgets: Widget[];
  required: boolean;
  mapping_status: string;
  field_paths: string[];
  transform_id: string | null;
  parameters: Record<string, unknown>;
  constraints: { max_length?: number; allowed_values?: string[] };
  default_rule: Rule | null;
}
export interface Source {
  doc_id: string;
  page: number;
  evidence_snippet: string;
  normalized_value?: string | null;
  authority_level?: number;
  artifact_id?: string;
  element_id?: string;
  bbox?: number[];
}
export interface Conflict {
  field_path: string;
  selected_value: string | null;
  candidates: Source[];
}
export interface Field {
  field_id: string;
  template_field_id: string;
  value_source_tier: string;
  output_value: string | null;
  render_status: string;
  confidence_score: number | null;
  alert_level: string;
  reason: string | null;
  evidence: Source[];
  conflicts: Conflict[];
  inputs: { field_path: string; profile_field_id: string | null }[];
}
export interface Report {
  items: Field[];
  checks?: { scope: string; ref_id: string; check_name: string; reason: string | null; passed: boolean }[];
  conflicts: Conflict[];
  has_red_alerts: boolean;
  summary: { verified_count: number; blank_count: number; failed_count: number };
  missing_required: string[];
  uncovered_documents: unknown[];
}
export interface Sheet { page: number; width: number; height: number }
export interface Preview { pages: Sheet[]; default_dpi: number; preview_supported?: boolean }
export interface Located extends Field {
  name: string;
  mapping?: Mapping;
  page: number;
  pct_rect?: { xPct: number; yPct: number; wPct: number; hPct: number };
}

export const pendingTask = (status: string) => status === "QUEUED" || status === "RUNNING";
export const hasResult = (status: string) => status === "SUCCEEDED" || status === "PARTIAL_SUCCESS";

function sourcePriority(source: Source): [number, number, number, number, number, string] {
  const raw = (source.evidence_snippet ?? "").trim();
  const isEmpty = raw ? 0 : 1;
  const hasNoiseSep = /[|\n]/.test(raw) ? 1 : 0;
  const kvMatch = raw.match(/^\s*([A-Za-z0-9\u4e00-\u9fff /.#&()'-]{2,60}?)\s*[:：]\s*(.+?)\s*$/);
  const hasKvLabel = kvMatch ? 0 : 1;
  const digitPrefixLabel = kvMatch && /^\d+\s+/.test(kvMatch[1]!.trim()) ? 1 : 0;
  return [isEmpty, hasNoiseSep, hasKvLabel, digitPrefixLabel, raw.length, raw];
}
function isBetterSource(candidate: Source, current: Source) {
  const a = sourcePriority(candidate);
  const b = sourcePriority(current);
  for (let i = 0; i < a.length; i++) {
    if (a[i]! < b[i]!) return true;
    if (a[i]! > b[i]!) return false;
  }
  return false;
}
export function sources(field: Pick<Field, "conflicts" | "evidence">) {
  const candidates = field.conflicts.flatMap(group => group.candidates);
  const hasConflict = candidates.length > 0;
  const records = hasConflict ? candidates : field.evidence;
  const deduped: Source[] = [];
  const indexByKey = new Map<string, number>();
  for (const source of records) {
    const elem = source.element_id ?? "";
    const norm = hasConflict ? (source.normalized_value ?? "") : "";
    const key = elem
      ? `${source.doc_id}\0${source.page}\0${elem}\0${norm}`
      : `${source.doc_id}\0${source.page}\0\0${source.evidence_snippet ?? ""}\0${norm}`;
    const existingIdx = indexByKey.get(key);
    if (existingIdx === undefined) {
      indexByKey.set(key, deduped.length);
      deduped.push(source);
    } else if (isBetterSource(source, deduped[existingIdx]!)) {
      deduped[existingIdx] = source;
    }
  }
  return deduped;
}
export function profileEvidence(field: Pick<Field, "conflicts" | "evidence">) {
  const hasDisplay = (source: Source) => Boolean(source.evidence_snippet || source.bbox);
  return sources({
    conflicts: field.conflicts.map(group => ({
      ...group,
      candidates: group.candidates.filter(hasDisplay),
    })),
    evidence: field.evidence.filter(hasDisplay),
  });
}

export function indexReviewChecks(report: Report) {
  const checks = report.checks ?? [];
  const firstFailure = new Map<string, number>();
  checks.forEach((check, i) => {
    if (check.scope === "FIELD" && !check.passed && !firstFailure.has(check.ref_id)) {
      firstFailure.set(check.ref_id, i);
    }
  });
  return { checks, firstFailure };
}

export function reviewWarning(field: Field, report: Report | ReturnType<typeof indexReviewChecks>) {
  const { checks, firstFailure } = "firstFailure" in report ? report : indexReviewChecks(report);
  // Both IDs are valid. Preserve the first matching check in report order.
  const failure = checks[Math.min(firstFailure.get(field.field_id) ?? Infinity,
    firstFailure.get(field.template_field_id) ?? Infinity)];
  if (!failure) return "";
  switch (failure.check_name) {
    case "historical_date": return "日期未通过检查，请核对格式和日期是否晚于填表日。";
    case "document_expiry": return failure.reason === "DOCUMENT_EXPIRED" ?
      "填表时证件已过期，请补充有效证件。" : "请核对证件有效期的日期格式。";
    case "evidence_grounding": return "原件依据未通过检查，请核对对应页或补传资料。";
    case "confidence_threshold": return "这项内容需要人工核实，请对照原件检查。";
    case "email_format": return "邮箱格式有误，请核对地址。";
    case "zip_format": return "邮编格式有误，请核对邮编。";
    case "ein_format": case "cbp_number_format": case "ssn_format":
    case "mrz_check_digit": case "aba_routing_check_digit": case "luhn_check_digit":
      return "号码未通过校验，请对照原件逐位核对。";
    default: return "";
  }
}

export function isBlank(field: Field) {
  return field.render_status === "BLANK" || field.output_value == null || !String(field.output_value).trim();
}

export function reviewQueues(fields: Located[], missingRequired: string[]) {
  const missingIds = new Set(missingRequired);
  const all = [...fields].sort((a, b) => a.page - b.page ||
    (a.pct_rect?.yPct ?? 100) - (b.pct_rect?.yPct ?? 100) ||
    (a.pct_rect?.xPct ?? 100) - (b.pct_rect?.xPct ?? 100));
  const red = all.filter(f => f.alert_level === "RED");
  const failed = all.filter(f => f.render_status === "FAILED");
  const missing = all.filter(f => missingIds.has(f.field_id) || missingIds.has(f.template_field_id) ||
    (f.mapping?.required && isBlank(f)));
  const differences = all.filter(f => f.conflicts.length > 0);
  const defaults = all.filter(f => f.value_source_tier === "TEMPLATE_DEFAULT");
  // Overlapping filters are intentional. A field appears only once in the default queue.
  const attention = new Set([...red, ...failed, ...missing, ...differences, ...defaults]);
  // Empty optional fields also carry a yellow alert when no source value exists.
  const other = all.filter(f => !attention.has(f) &&
    ((f.alert_level === "YELLOW" && !isBlank(f)) || f.reason === "BELOW_CONFIRMATION_THRESHOLD"));
  return {
    "需核对": [...attention, ...other],
    "红色预警": red,
    "必填缺失": missing,
    "资料不同": differences,
    "写入失败": failed,
    "核对默认值": defaults,
    "其他提醒": other,
    "全部字段": all,
    "已填": all.filter(f => f.render_status === "VERIFIED" && !isBlank(f)),
    "留空": all.filter(isBlank),
  };
}

export type ReviewQueues = ReturnType<typeof reviewQueues>;
export type ReviewFilter = keyof ReviewQueues;

export function reviewSources(field: Field) {
  const direct = field.conflicts.length <= 1 && field.inputs.length <= 1 &&
    field.value_source_tier === "DOCUMENT_EXTRACTED" && field.render_status === "VERIFIED";
  const current = direct ? field.output_value : null;
  // Separate inputs of composite fields before comparing candidates or deduplicating evidence.
  const inputs = field.conflicts.some(group => group.candidates.length)
    ? field.conflicts.map(group => ({ path: group.field_path, records: sources({ conflicts: [group], evidence: [] }) }))
    : [{ path: "", records: sources(field) }];
  const groups = inputs.flatMap(({ path, records }) => {
    const byValue = new Map<string, Source[]>();
    for (const source of records) {
      const value = source.normalized_value ?? "";
      const matches = byValue.get(value) ?? [];
      matches.push(source);
      byValue.set(value, matches);
    }
    return [...byValue].map(([value, items]) => ({ path, value, items, matches: value === current }));
  });
  groups.sort((a, b) => Number(b.matches) - Number(a.matches));
  const caseOnly = !!current && groups.length > 1 && groups[0]!.matches &&
    groups.every(({ value }) => value.toLowerCase() === current.toLowerCase() && formatBusinessValue(value) === value);
  return { caseOnly, groups, records: groups.flatMap(group => group.items) };
}

export function geometry(widget: Widget, sheet: Sheet, dpi: number) {
  const [left, bottom, right, top] = widget.rect;
  const x = dpi / 72 / sheet.width * 100;
  const y = dpi / 72 / sheet.height * 100;
  return { xPct: left*x, yPct: 100 - top*y, wPct: (right-left)*x, hPct: (top-bottom)*y };
}

export function defaultItems(fields: Located[]) {
  return fields.filter(field => field.mapping?.default_rule?.enabled &&
    (field.value_source_tier === "TEMPLATE_DEFAULT" ||
      (field.output_value == null && !field.conflicts.length && !field.evidence.length)));
}
function safeDisplayText(value: string) {
  const trimmed = value.trim();
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (parsed !== null && typeof parsed === "object") return "结构化内容";
    } catch {
      if (/^\s*(?:\{\s*"|\[\s*[{"\d])/.test(trimmed)) return "结构化内容";
    }
  }
  return value.replace(/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/gi, "（编号已隐藏）");
}
export function formatBusinessValue(value: unknown, fallback = "留空") {
  if (value == null) return fallback;
  if (typeof value === "boolean") return value ? "是" : "否";
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : fallback;
  if (typeof value !== "string") return "结构化内容";
  const trimmed = value.trim();
  if (!trimmed) return fallback;
  if (/^(?:y|yes|true)$/i.test(trimmed)) return "是";
  if (/^(?:n|no|false)$/i.test(trimmed)) return "否";
  return safeDisplayText(value) || fallback;
}
export function redAlerts(task: Fill, report: Report, fields: Located[]) {
  const alerts = fields.filter(f => f.alert_level === "RED").map(f => f.name + " · " + formatBusinessValue(f.output_value));
  if (task.has_red_alerts || report.has_red_alerts) {
    if (!alerts.length || report.uncovered_documents.length) alerts.push("整份成品与未覆盖资料风险");
  }
  return alerts;
}

export interface Version {
  purpose: string;
  version_id: string;
  parser_version: string;
  prompt_version: string;
  model_name: string;
  model_revision: string;
  rule_version: string;
  sensitivity_scope: string;
  rollbackable: boolean;
}
export interface Verdict {
  run_id: string;
  gate_mode: string;
  gate_status: string;
  can_cutover: boolean;
  hard_failure_reasons: string[];
  threshold_failure_reasons: string[];
  insufficient_reasons: string[];
}
export interface GateReport {
  task_id: string; mode: string; status: string; gate_status: string; gate_mode: string;
  gate_verdict?: Verdict | null;
}
export function canPromote(report: GateReport | undefined, itemStatus?: string) {
  const verdict = report?.gate_verdict;
  return !!report && report.mode === "REGRESSION" && report.status === "SUCCEEDED" &&
    report.gate_mode === "ENFORCE" && report.gate_status === "PASS" && itemStatus === "PASS" &&
    verdict?.run_id === report.task_id && verdict.gate_mode === "ENFORCE" &&
    verdict.gate_status === "PASS" && verdict.can_cutover &&
    !verdict.hard_failure_reasons.length && !verdict.threshold_failure_reasons.length && !verdict.insufficient_reasons.length;
}

export const tracks = {
  PARSE: ["VALIDATE", "PARSE", "CLASSIFY", "STORE"],
  TEMPLATE_IMPORT: ["VALIDATE", "INSPECT", "MAP", "STORE"],
  FILL: ["VALIDATE", "EXTRACT", "FUSE", "MAP", "RENDER", "VERIFY", "STORE"],
  PARSER_EVAL: ["VALIDATE", "PARSE", "EXTRACT", "RENDER", "SCORE", "REPORT"],
  LLM_EVAL: ["VALIDATE", "EXTRACT", "MAP", "SCORE", "REPORT"],
};
export interface Snapshot extends Task {
  company_id?: string | null;
  batch_id?: string | null;
  template_id?: string | null;
  resource_id?: string | null;
  created_at: string;
  kind: keyof typeof tracks;
  stage: string;
  revision: number;
}

export function taskPosition(task: Snapshot) {
  const stages = tracks[task.kind];
  const index = Math.max(0, stages.indexOf(task.stage));
  const finished = hasResult(task.status);
  return { stages, index, position: finished ? 1 : index / (stages.length - 1) };
}

// A snapshot may have been requested before a stage event or cancellation arrived.
export function latestSnapshot(previous: Snapshot, next: Snapshot) {
  if (previous.revision > next.revision || (!pendingTask(previous.status) && pendingTask(next.status))) return previous;
  return previous.cancel_requested && pendingTask(next.status) ? { ...next, cancel_requested: true } : next;
}

// The server puts the event type in the SSE header, outside the JSON payload.
export function progressUpdate(frame: string, task: Snapshot): Snapshot | undefined {
  if (!/^event: *(stage_changed|eval_progress)$/m.test(frame)) return;
  const data = frame.match(/^data: *(.*)$/m)?.[1];
  if (!data) return;
  const update = JSON.parse(data);
  if (update.task_id !== task.task_id) return;
  return latestSnapshot(task, { ...task, ...update });
}

export function correctionEvidence({ doc_id, page, element_id, artifact_id, evidence_snippet, bbox }: Source) {
  return { doc_id, page, element_id, artifact_id, evidence_snippet, bbox };
}

export function auditTrack(action: string) {
  if (action === "PREVIEW_PAGE_VIEW") return "预览";
  if (action === "DOWNLOAD_ISSUED") return "签发";
  if (action === "PDF_DOWNLOAD_EXPORT") return "下载";
  return "其他";
}

export function selectedItem<T>(items: T[], id: string, key: (item: T) => string) {
  return id ? items.find(item => key(item) === id) : items[0];
}

export function objectQuery(values: Record<string, string | undefined>) {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(values)) {
    if (value) params.set(name, value);
  }
  return params.toString();
}

export interface BatchDocument {
  doc_id: string; client_ref: string; filename: string; size_bytes: number;
  part_count: number; upload_status: string; received_parts: number[];
}
export interface Batch {
  batch_id: string; company_id?: string; binding_revision: number; part_size_bytes: number;
  status: string; sensitivity_level: string; created_at: string; expires_at: string;
  resolution: { method: string; alert_level?: string };
  documents: BatchDocument[];
}

export interface DocumentLabel {
  label: string;
  fullName: string;
}
export function buildDocumentLabels(documents: Pick<BatchDocument, "doc_id" | "filename">[]) {
  const parsed: { doc_id: string; fullName: string; stem: string; short: string }[] = [];
  const shortCounts = new Map<string, number>();
  for (const doc of documents) {
    if (!doc.doc_id || !doc.filename) continue;
    const fullName = safeDisplayText(doc.filename).trim();
    if (!fullName) continue;
    const stem = fullName.replace(/\.[a-z0-9]{1,8}$/i, "").trim() || fullName;
    const splitMatch = stem.match(/^.+?(?:——|--)\s*(.+)$/);
    const tail = splitMatch?.[1]?.trim() ?? "";
    const short = tail.length >= 2 ? tail : stem;
    parsed.push({ doc_id: doc.doc_id, fullName, stem, short });
    shortCounts.set(short, (shortCounts.get(short) ?? 0) + 1);
  }
  const labels: Record<string, DocumentLabel> = {};
  for (const item of parsed) {
    const useShort = (shortCounts.get(item.short) ?? 0) === 1;
    labels[item.doc_id] = { label: useShort ? item.short : item.stem, fullName: item.fullName };
  }
  return labels;
}

export function matchDocuments(documents: BatchDocument[], files: Pick<File, "name" | "size">[]) {
  const missing = documents.filter(d => d.upload_status !== "READY");
  if (missing.length !== files.length) return;
  const matches: BatchDocument[] = [];
  for (const file of files) {
    const candidates = missing.filter(doc => doc.filename === file.name && doc.size_bytes === file.size);
    if (candidates.length !== 1 || matches.includes(candidates[0]!)) return;
    matches.push(candidates[0]!);
  }
  return matches;
}

export function correctionTarget(path: string, id?: string) {
  if (!path || /^(application|ad_hoc)\./.test(path)) return;
  return id ? { profile_field_id: id } : { standard_path: path };
}

export function applicationChanges(edits: Record<string, string>) {
  const result: Application = {};
  for (const [path, input] of Object.entries(edits)) {
    if (path.startsWith("application.") && input.trim()) result[path] = { value: input.trim(), evidence: [] };
  }
  return result;
}

export function applicationPaths(fields: Mapping[]) {
  return [...new Set(fields.flatMap(f => f.field_paths).filter(path => path.startsWith("application.")))];
}

export function grantPayload(role: string, scope: string, company: string, ids: string[], extra: boolean, until: string, edit: boolean) {
  const permissions = extra ? [role === "ADMIN" ? "eval.trace.read" : "sensitive.download"] : [];
  if (role === "REVIEWER" && scope === "batch") {
    if (!ids.length) throw new Error("请选择复核批次");
    permissions.push(...ids.map(id => "batch:" + id));
  }
  const expires_at = until ? new Date(until).toISOString() : null;
  if (edit) return { permissions, expires_at, clear_expires_at: !until };
  return { code: role, company_id: role !== "ADMIN" && scope === "company" ? company : null, permissions, expires_at };
}

export function invalidSelection(params: URLSearchParams) {
  return [...params].some(([key, value]) => key.endsWith("_id") &&
    (!/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(value) || params.getAll(key).length !== 1));
}

export function sampleNeedsReview(sample: { redacted_copy: boolean; release_decision?: string }) {
  return sample.release_decision === "REJECT" || (sample.redacted_copy && sample.release_decision !== "APPROVE");
}

export function taskDestination(task: Snapshot) {
  switch (task.kind) {
    case "PARSE": return task.batch_id ?? undefined;
    case "TEMPLATE_IMPORT": return task.template_id || task.resource_id;
    case "FILL":
    case "PARSER_EVAL":
    case "LLM_EVAL": return task.task_id;
  }
}

export type ZoomPreset = "fit-page" | "fit-width" | "125" | "150" | "200";
export type ZoomMode = ZoomPreset | "custom";
export const ZOOM_MIN_SCALE = 0.5;
export const ZOOM_MAX_SCALE = 2.5;

export function clampZoomScale(scale: number, minScale = ZOOM_MIN_SCALE, maxScale = ZOOM_MAX_SCALE) {
  if (!Number.isFinite(scale)) return 1;
  return Math.round(Math.min(maxScale, Math.max(minScale, scale)) * 100) / 100;
}

export function zoomScaleForPreset(
  preset: ZoomPreset,
  viewport: { width: number; height: number },
  sheet: { width: number; height: number },
) {
  switch (preset) {
    case "125": return 1.25;
    case "150": return 1.5;
    case "200": return 2;
    case "fit-width": return 1;
    case "fit-page": {
      if (viewport.width <= 0 || viewport.height <= 0 || sheet.width <= 0 || sheet.height <= 0) return 0.78;
      const ratio = (viewport.height * sheet.width) / (viewport.width * sheet.height);
      return Math.max(0.35, Math.min(1, ratio));
    }
  }
}

export function previewDpi(options: { scale: number; expanded?: boolean; fullscreen?: boolean }): 240 | 300 {
  if (options.fullscreen || options.expanded || Math.round(options.scale * 100) >= 150) return 300;
  return 240;
}

export interface TraceAnchor {
  x: number;
  y: number;
  clippedTop: boolean;
  clippedBottom: boolean;
  clippedRight: boolean;
}

export function clampTraceAnchor(
  paperRect: { left: number; right: number; top: number; height: number },
  viewportRect: { left: number; right: number; top: number; bottom: number },
  pctRect: { yPct: number; hPct: number },
  padding = 10,
): TraceAnchor {
  const rawY = paperRect.top + paperRect.height * (pctRect.yPct + pctRect.hPct / 2) / 100;
  const minY = viewportRect.top + padding;
  const maxY = Math.max(minY, viewportRect.bottom - padding);
  const y = Math.min(maxY, Math.max(minY, rawY));
  const minX = viewportRect.left;
  const maxX = Math.max(minX, viewportRect.right);
  const x = Math.min(maxX, Math.max(minX, paperRect.right));
  return {
    x,
    y,
    clippedTop: rawY < minY - 0.5,
    clippedBottom: rawY > maxY + 0.5,
    clippedRight: paperRect.right > maxX + 1,
  };
}

export function centerBboxScroll(
  paperRect: { left: number; top: number; width: number; height: number },
  viewportRect: { left: number; top: number },
  viewportScroll: { clientWidth: number; clientHeight: number; scrollLeft: number; scrollTop: number },
  bbox: readonly number[],
) {
  if (bbox.length !== 4 || paperRect.width <= 0 || paperRect.height <= 0 ||
    viewportScroll.clientWidth <= 0 || viewportScroll.clientHeight <= 0) return;
  const cx = paperRect.left + paperRect.width * ((bbox[0]! + bbox[2]!) / 2);
  const cy = paperRect.top + paperRect.height * ((bbox[1]! + bbox[3]!) / 2);
  return {
    left: Math.max(0, viewportScroll.scrollLeft + (cx - viewportRect.left) - viewportScroll.clientWidth / 2),
    top: Math.max(0, viewportScroll.scrollTop + (cy - viewportRect.top) - viewportScroll.clientHeight / 2),
  };
}
