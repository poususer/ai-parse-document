/**
 * Canonical TypeScript contracts for APD Frontend Design Lab & Production SPA.
 * Strictly aligned with backend `src/apd/contracts/` and `docs/design/4_API与通信契约设计.md` (65 routes).
 * Zero visual styles, zero UI components.
 */

// ---------------------------------------------------------------------------
// 1. Canonical Backend Enumerations
// ---------------------------------------------------------------------------

export type SensitivityLevel = "SENSITIVE" | "NON_SENSITIVE";

export type ParseRoute = "LOCAL" | "EXTERNAL";

export type DocumentCategory =
  | "IRS_CP575_EIN"
  | "ARTICLES_OF_ORG"
  | "SOS_FILING_APPROVAL"
  | "PERSONAL_ID_PASSPORT"
  | "ADDRESS_VERIFICATION"
  | "CLIENT_TEXT_NOTE_PII"
  | "CLIENT_TEXT_CONTACT"
  | "PERSONAL_ID_DL_BACK"
  | "VISUAL_EVIDENCE_STREETVIEW"
  | "VISUAL_EVIDENCE_SELFIE";

export type AuthorityLevel = 1 | 2 | 3 | 4;

export type RoleCode = "OPERATOR" | "REVIEWER" | "ADMIN";

export type BatchStatus = "OPEN" | "SEALED" | "EXPIRED";

export type DocumentUploadStatus = "UPLOADING" | "READY" | "REJECTED";

export type TaskKind =
  | "PARSE"
  | "TEMPLATE_IMPORT"
  | "FILL"
  | "PARSER_EVAL"
  | "LLM_EVAL";

export type TaskStatus =
  | "QUEUED"
  | "RUNNING"
  | "SUCCEEDED"
  | "PARTIAL_SUCCESS"
  | "FAILED"
  | "CANCELLED";

export type TaskStage =
  | "VALIDATE"
  | "PARSE"
  | "CLASSIFY"
  | "INSPECT"
  | "EXTRACT"
  | "FUSE"
  | "MAP"
  | "RENDER"
  | "VERIFY"
  | "STORE"
  | "SCORE"
  | "REPORT";

export type SseEventType =
  | "stage_changed"
  | "doc_parsed"
  | "field_extracted"
  | "pdf_ready"
  | "eval_progress"
  | "error";

export type ValueSourceTier =
  | "DOCUMENT_EXTRACTED"
  | "RULE_DERIVED"
  | "TEMPLATE_DEFAULT"
  | "ABSTAIN_NULL";

export type ConfirmationStatus =
  | "AUTO_CONFIRMED"
  | "HUMAN_CONFIRMED"
  | "LOW_CONFIDENCE"
  | "CONFLICT"
  | "MISSING";

export type AlertLevel = "GREEN" | "YELLOW" | "RED";

export type ConflictDecision = "MODEL" | "FALLBACK" | "HUMAN";

export type ResolutionMethod =
  | "PENDING"
  | "EXPLICIT"
  | "EIN"
  | "NAME_STATE"
  | "CREATED"
  | "REBIND"
  | "MERGE";

export type CompanyResolveAction = "REBIND" | "MERGE";

export type TemplateMode = "ACROFORM" | "COORDINATE_OVERLAY";

export type TemplateStatus = "DRAFT" | "PUBLISHED" | "RETIRED";

export type MappingStatus = "PROPOSED" | "APPROVED" | "UNMAPPED";

export type RenderStatus = "VERIFIED" | "BLANK" | "FAILED";

export type ModelPurpose = "CLASSIFY" | "EXTRACT" | "MAP" | "JUDGE";

export type CoverageStrategy =
  | "RULE_ONLY"
  | "RULE_AND_GOLDEN"
  | "FULL_THREE_LAYER";

export type EvalDatasetKind = "TEST" | "GOLDEN" | "SHADOW";

export type EvalDatasetStatus = "DRAFT" | "FROZEN";

export type EvalSplit = "TRAIN" | "CALIBRATION" | "HOLDOUT" | "LIVE";

export type ParserEvalMode = "BENCHMARK" | "SHADOW";

export type LlmEvalMode = "REGRESSION" | "ONLINE";

export type GateMode = "REPORT_ONLY" | "ENFORCE";

export type GateStatus =
  | "PENDING"
  | "PASS"
  | "FAIL"
  | "INSUFFICIENT"
  | "NOT_APPLICABLE";

export type CutoverAction = "PROMOTE" | "ROLLBACK";

export type RollbackTrigger = "DRIFT" | "GATE_FAIL" | "MANUAL_ADMIN";

export type ErrorScope =
  | "REQUEST"
  | "BATCH"
  | "DOCUMENT"
  | "PAGE"
  | "FIELD"
  | "TASK"
  | "SAMPLE"
  | "PROVIDER";

export type ErrorCode =
  | "REQ_INVALID"
  | "UPLOAD_LIMIT"
  | "UPLOAD_FORMAT"
  | "UPLOAD_CHECKSUM"
  | "UPLOAD_INCOMPLETE"
  | "UPLOAD_EXPIRED"
  | "REQ_IN_PROGRESS"
  | "REQ_IDEMPOTENCY_CONFLICT"
  | "TASK_STATE_CONFLICT"
  | "REQ_PRECONDITION"
  | "REQ_VERSION_CONFLICT"
  | "AUTH_REQUIRED"
  | "AUTH_FORBIDDEN"
  | "POLICY_SENSITIVE_EXTERNAL_PARSE"
  | "POLICY_EGRESS_DENIED"
  | "RESOURCE_NOT_FOUND"
  | "PARSE_INVALID_IR"
  | "PARSE_PAGE_FAILED"
  | "FIELD_REQUIRED_MISSING"
  | "FIELD_EVIDENCE_INVALID"
  | "TEMPLATE_UNSUPPORTED"
  | "TEMPLATE_MAPPING_INVALID"
  | "PDF_VERIFY_FAILED"
  | "EVAL_DATASET_INVALID"
  | "EVAL_BUDGET_EXCEEDED"
  | "MODEL_SCHEMA_INVALID"
  | "EVENT_CURSOR_EXPIRED"
  | "SYS_RATE_LIMITED"
  | "SYS_OVERLOADED"
  | "UPSTREAM_RATE_LIMITED"
  | "UPSTREAM_TIMEOUT"
  | "UPSTREAM_CIRCUIT_OPEN"
  | "UPSTREAM_INVALID_RESPONSE"
  | "SYS_UNAVAILABLE"
  | "SYS_INTERNAL";

// ---------------------------------------------------------------------------
// 2. Standard HTTP Envelope & Error Contracts
// ---------------------------------------------------------------------------

export interface ErrorItem {
  scope: ErrorScope;
  ref_id: string;
  code: ErrorCode;
  retryable: boolean;
  page?: number | null;
  field_path?: string | null;
  retry_after_seconds?: number | null;
}

export interface PaginationMeta {
  next_cursor: string | null;
  has_more: boolean;
  limit: number;
}

export interface ApiEnvelope<T> {
  request_id: string;
  code: string;
  message: string;
  data: T | null;
  errors: ErrorItem[];
  meta: Partial<PaginationMeta> & Record<string, unknown>;
}

export interface PaginatedItems<T> {
  items: T[];
}

export interface CurrentUserInfo {
  user_id: string;
  subject: string;
  roles: RoleCode[];
  company_ids: string[];
  permissions: string[];
  authenticated: boolean;
}

// ---------------------------------------------------------------------------
// 3. Evidence, Provenance & Conflicts
// ---------------------------------------------------------------------------

export interface EvidenceRef {
  artifact_id: string | null;
  doc_id: string;
  page: number;
  element_id: string | null;
  evidence_snippet: string | null;
  bbox: [number, number, number, number] | null;
  match_method?: "EXACT" | "NORMALIZED" | "FUZZY" | "BBOX" | null;
}

export interface ProvenanceInput {
  position: number;
  profile_field_id: string | null;
  field_path: string;
}

export interface ConflictCandidate {
  candidate_id?: string | null;
  normalized_value: string | null;
  raw_value?: string | null;
  authority_level: AuthorityLevel | null;
  doc_id: string;
  doc_label?: string;
  page: number;
  element_id?: string | null;
  evidence_snippet: string | null;
}

export interface ConflictRecord {
  field_path: string;
  decision: ConflictDecision;
  reason: string;
  selected_value: string | null;
  candidates: ConflictCandidate[];
}

export interface QualityCheckItem {
  check_name: string;
  scope: ErrorScope;
  ref_id: string;
  field_path: string | null;
  alert_level: AlertLevel;
  passed: boolean;
  code: ErrorCode | null;
  reason: string | null;
}

export interface CompanyResolution {
  method: ResolutionMethod;
  alert_level: AlertLevel | null;
}

// ---------------------------------------------------------------------------
// 4. View 1: Smart Fill Workbench (智能填表工作台)
// ---------------------------------------------------------------------------

export interface FieldPercentRect {
  xPct: number;
  yPct: number;
  wPct: number;
  hPct: number;
}

export interface PdfPageAsset {
  page: number;
  imageUrl: string;
  widthPx: number;
  heightPx: number;
  dpi: number;
}

export interface SourceDocumentSummary {
  doc_id: string;
  filename: string;
  media_type: string;
  category: DocumentCategory;
  authority_level: AuthorityLevel | null;
  parse_route: ParseRoute;
  parser_version: string;
  page_count: number;
  failed_pages: number[];
  upload_status: DocumentUploadStatus;
  sensitivity_level: SensitivityLevel;
  skipped_ocr?: boolean;
  sanitization_events?: string[];
}

export interface CompanySummary {
  company_id: string;
  display_name: string;
  ein: string;
  registration_state: string;
  active_profile_version_id: string;
}

export interface BatchSummary {
  batch_id: string;
  company_id: string | null;
  binding_revision: number;
  resolution: CompanyResolution;
  sensitivity_level: SensitivityLevel;
  status: BatchStatus;
  created_at: string;
  documents: SourceDocumentSummary[];
}

export interface CompanyProfileSnapshot {
  company_id: string;
  profile_version_id: string;
  version_no: number;
  parent_id: string | null;
  batch_id: string | null;
  schema_version: string;
  rule_version: string;
  as_of_date: string;
  sensitivity_level: SensitivityLevel;
  revision: number;
  etag: string;
}

export interface RenderCheckSummary {
  page_count: number;
  verified_count: number;
  blank_count: number;
  failed_count: number;
  checks: Record<string, unknown>[];
}

export interface FillTaskSummary {
  task_id: string;
  status: TaskStatus;
  stage: TaskStage;
  company_id: string | null;
  resolution: CompanyResolution;
  template_id: string;
  template_key: string;
  template_version_no: number;
  base_profile_version_id: string | null;
  as_of_date: string;
  source_task_id: string | null;
  defaults_applied: boolean;
  task_trust_score: number | null;
  has_red_alerts: boolean;
  render_check: RenderCheckSummary | null;
  pdf_available: boolean;
  errors: ErrorItem[];
}

export interface RedAlertSignoff {
  required: boolean;
  status: "PENDING" | "SIGNED_OFF";
  signed_by: string | null;
  signed_at: string | null;
  note: string | null;
}

export interface WorkbenchFieldItem {
  template_field_id: string;
  field_id: string;
  group_key: string;
  tu: string;
  field_path: string;
  profile_field_id: string | null;
  page: number;
  pdf_rect: [number, number, number, number];
  pct_rect: FieldPercentRect;
  output_value: string | null;
  value_source_tier: ValueSourceTier;
  confidence_score: number;
  alert_level: AlertLevel;
  confirmation_status: ConfirmationStatus | null;
  render_status: RenderStatus;
  required: boolean;
  reason: string | null;
  pending_action: string | null;
  inputs: ProvenanceInput[];
  evidence: EvidenceRef[];
  conflicts: ConflictRecord[];
  is_default_applicable: boolean;
  default_candidate_value: string | null;
  default_rule_id: string | null;
  red_alert_signoff: RedAlertSignoff | null;
  /** Raw backend JSON payload stored solely for collapsible debug drawer. */
  raw_debug_json: Record<string, unknown>;
}

export interface Conflict412Simulation {
  active: boolean;
  endpoint: string;
  expected_etag: string;
  current_server_etag: string;
  http_status: 412;
  error_code: "REQ_VERSION_CONFLICT";
  message: string;
  conflicting_field_path: string;
  server_version_no: number;
  server_updated_by: string;
  server_updated_at: string;
  server_new_value: string;
  local_unsaved_value: string;
}

export interface FillReportSummaryStats {
  total_fields: number;
  filled_count: number;
  abstained_count: number;
  green_count: number;
  yellow_count: number;
  red_count: number;
  default_applicable_count: number;
  defaults_applied_count: number;
  needs_review_count: number;
}

export interface WorkbenchState {
  company: CompanySummary;
  batch: BatchSummary;
  profile: CompanyProfileSnapshot;
  task: FillTaskSummary;
  pages: PdfPageAsset[];
  fields: WorkbenchFieldItem[];
  conflicts: ConflictRecord[];
  checks: QualityCheckItem[];
  missing_required: string[];
  uncovered_documents: string[];
  summary: FillReportSummaryStats;
  conflict412: Conflict412Simulation;
  /** Raw task & report JSON stored solely for collapsible debug drawer. */
  raw_debug_json: Record<string, unknown>;
}

// ---------------------------------------------------------------------------
// 5. View 2: Template Management (模板管理)
// ---------------------------------------------------------------------------

export interface DefaultRuleSpec {
  enabled: boolean;
  rule_id: string;
  rule_version: string;
  conditions: Record<string, unknown>;
  value: string;
}

export interface AdHocFieldSpec {
  field_path: string;
  value_type: string;
  description: string;
}

export interface TemplateVersionSummary {
  template_id: string;
  template_key: string;
  display_name: string;
  version_no: number;
  parent_id: string | null;
  mode: TemplateMode;
  status: TemplateStatus;
  page_count: number;
  field_count: number;
  revision: number;
  etag: string;
  rule_version: string | null;
  mapping_hash: string | null;
  created_at: string;
}

export interface TemplateMappingField {
  template_field_id: string;
  field_id: string;
  group_key: string;
  ft: string | null;
  tu: string | null;
  page: number;
  rect: [number, number, number, number];
  pct_rect: FieldPercentRect;
  required: boolean;
  max_length: number | null;
  mapping_status: MappingStatus;
  field_paths: string[];
  transform_id: string;
  parameters: Record<string, unknown>;
  ad_hoc: AdHocFieldSpec | null;
  default_rule: DefaultRuleSpec | null;
  confidence: number | null;
}

export interface TemplateMappingGroup {
  group_key: string;
  title: string;
  field_count: number;
  approved_count: number;
  proposed_count: number;
  unmapped_count: number;
  default_enabled_count: number;
}

export interface TemplateManagementState {
  templates: TemplateVersionSummary[];
  selected_template: TemplateVersionSummary;
  groups: TemplateMappingGroup[];
  fields: TemplateMappingField[];
  /** Raw template inspection JSON stored solely for collapsible debug drawer. */
  raw_debug_json: Record<string, unknown>;
}

// ---------------------------------------------------------------------------
// 6. View 3: Evaluation & Quality Gate Console (评测与门禁判读台)
// ---------------------------------------------------------------------------

export interface EvalDatasetSummary {
  dataset_id: string;
  dataset_key: string;
  version_no: number;
  kind: EvalDatasetKind;
  status: EvalDatasetStatus;
  sample_count: number;
  sensitivity_level: SensitivityLevel;
  manifest_hash: string;
  created_at: string;
}

export interface ParserEvalItem {
  parser_version: string;
  cer: number | null;
  wer: number | null;
  numeric_exact: number | null;
  teds: number | null;
  cell_accuracy: number | null;
  layout_f1: number | null;
  reading_order: number | null;
  header_footer_f1: number | null;
  continuation_f1: number | null;
  field_f1: number | null;
  fill_accuracy: number | null;
  page_p50_ms: number | null;
  page_p95_ms: number | null;
  peak_rss_bytes: number | null;
  cost_per_page: string | null;
  total_cost: string;
  currency: string;
}

export interface PairedConfidenceInterval {
  metric_name: string;
  baseline_parser_version: string;
  candidate_parser_version: string;
  delta_estimate: number | null;
  ci_lower: number | null;
  ci_upper: number | null;
  confidence_level: number;
  company_cluster_count: number;
  applicable: boolean;
  reason: string | null;
}

export interface ParserEvalRunSummary {
  task_id: string;
  mode: ParserEvalMode;
  dataset_id: string;
  status: TaskStatus;
  parser_versions: string[];
  completed_units: number;
  total_units: number;
  created_at: string;
  items: ParserEvalItem[];
  paired_delta: Record<string, number | null>;
  paired_ci: PairedConfidenceInterval[];
}

export interface LlmEvalItem {
  combination_key: string;
  parser_version: string;
  prompt_version: string;
  model_name: string;
  purpose: ModelPurpose;
  rule_score: number | null;
  golden_score: number | null;
  judge_score: number | null;
  total_score: number | null;
  exact_match: number | null;
  normalized_match: number | null;
  abstention_precision: number | null;
  hallucination_rate: number | null;
  grounding_accuracy: number | null;
  input_tokens: number;
  output_tokens: number;
  p95_ms: number | null;
  cost: string;
  currency: string;
  gate_status: GateStatus;
  coverage_strategy: CoverageStrategy | null;
  reasons: string[];
}

export interface QualityGateVerdict {
  run_id: string;
  policy_version: string;
  gate_mode: GateMode;
  gate_status: GateStatus;
  coverage_strategy: CoverageStrategy;
  hard_failure_reasons: string[];
  insufficient_reasons: string[];
  threshold_failure_reasons: string[];
  can_cutover: boolean;
  evaluated_at: string;
}

export interface LlmEvalRunSummary {
  task_id: string;
  mode: LlmEvalMode;
  dataset_id: string;
  baseline_run_id: string | null;
  status: TaskStatus;
  gate_mode: GateMode;
  gate_status: GateStatus;
  total_score: number | null;
  coverage: {
    attempted: number;
    paired: number;
    failed: number;
  };
  items: LlmEvalItem[];
  gate_verdict: QualityGateVerdict;
  created_at: string;
}

export interface LlmDashboardPoint {
  task_id: string;
  combination_key: string;
  created_at: string;
  dataset_id: string | null;
  eval_mode: LlmEvalMode;
  purpose: ModelPurpose;
  parser_version: string;
  prompt_version: string;
  model_name: string;
  model_revision: string | null;
  coverage_strategy: CoverageStrategy;
  gate_mode: GateMode;
  gate_status: GateStatus;
  rule_score: number | null;
  golden_score: number | null;
  judge_score: number | null;
  total_score: number | null;
  input_tokens: number;
  output_tokens: number;
  p95_ms: number | null;
  cost: string;
  currency: string;
}

export interface LlmDashboardGroupSummary {
  group_key: string;
  purpose: ModelPurpose;
  eval_mode: LlmEvalMode;
  coverage_strategy: CoverageStrategy;
  parser_version: string | null;
  prompt_version: string | null;
  model_name: string | null;
  run_count: number;
  latest_total_score: number | null;
  min_total_score: number | null;
  avg_total_score: number | null;
}

export interface DeploymentVersionRef {
  version_id: string;
  parser_version: string;
  prompt_version: string;
  model_name: string;
  model_revision: string;
  rule_version: string;
  purpose: ModelPurpose;
  sensitivity_scope: SensitivityLevel;
  rollbackable: boolean;
}

export interface CutoverApprovalRecord {
  approval_id: string;
  action: "PROMOTE";
  offline_report_task_id: string;
  source_eval_mode: "REGRESSION";
  gate_mode: "ENFORCE";
  gate_status: "PASS";
  approval_audit_id: string;
  approved_by: string;
  approved_at: string;
  candidate_version: DeploymentVersionRef;
  rollback_target: DeploymentVersionRef;
  reason: string | null;
}

export interface RollbackHistoryItem {
  rollback_id: string;
  action: "ROLLBACK";
  purpose: ModelPurpose;
  restored_version: DeploymentVersionRef;
  previous_version: DeploymentVersionRef;
  trigger_source: RollbackTrigger;
  approved_by: string;
  approval_audit_id: string;
  executed_at: string;
  reason_code: string;
}

export interface CutoverStateData {
  active_versions: Partial<Record<ModelPurpose, DeploymentVersionRef | null>>;
  approved_versions: Partial<Record<ModelPurpose, DeploymentVersionRef[]>>;
  cutovers: CutoverApprovalRecord[];
  rollbacks: RollbackHistoryItem[];
}

export interface GateGuardrailStatus {
  is_admin: boolean;
  is_enforce_mode: boolean;
  is_gate_pass: boolean;
  can_approve_cutover: boolean;
  can_rollback: boolean;
  blocking_reasons: string[];
}

export interface QualityConsoleState {
  datasets: EvalDatasetSummary[];
  parser_runs: ParserEvalRunSummary[];
  llm_runs: LlmEvalRunSummary[];
  dashboard_points: LlmDashboardPoint[];
  dashboard_groups: LlmDashboardGroupSummary[];
  cutover_state: CutoverStateData;
  guardrail: GateGuardrailStatus;
  /** Raw evaluation & gate JSON stored solely for collapsible debug drawer. */
  raw_debug_json: Record<string, unknown>;
}

// ---------------------------------------------------------------------------
// 7. Design Lab Orchestration & Unified VariantProps
// ---------------------------------------------------------------------------

export type DesignVariantId = "variant-a" | "variant-b" | "variant-c";

export type ScenarioPreset = "normal" | "red-alert" | "conflict-412";

export type DataSourceMode = "mock" | "live";

export type WorkbenchViewId = "workbench" | "templates" | "quality";

export interface VariantActionHandlers {
  onApplyDefaults: (taskId: string) => Promise<void>;
  onSignOffRedAlert: (fieldId: string, note: string) => Promise<void>;
  onSubmitCorrection: (params: {
    fieldPath: string;
    profileFieldId: string | null;
    newValue: string;
    reason: string;
    ifMatch: string;
  }) => Promise<{ ok: boolean; errorCode?: ErrorCode; message?: string }>;
  onToggleTemplateDefaultRule: (
    templateFieldId: string,
    enabled: boolean,
  ) => Promise<void>;
  onPublishTemplate: (templateId: string, ifMatch: string) => Promise<void>;
  onApproveCutover: (params: {
    offlineReportTaskId: string;
    candidateVersion: DeploymentVersionRef;
    reason: string;
  }) => Promise<{ ok: boolean; errorCode?: ErrorCode; message?: string }>;
  onRollbackVersion: (params: {
    purpose: ModelPurpose;
    targetVersionId: string;
    reason: string;
  }) => Promise<{ ok: boolean; errorCode?: ErrorCode; message?: string }>;
  onRequestDownload: (
    taskId: string,
    purpose: string,
  ) => Promise<{
    url: string;
    expires_at: string;
    sha256: string;
    has_red_alerts: boolean;
  } | null>;
}

export interface VariantProps {
  variantId: DesignVariantId;
  preset: ScenarioPreset;
  dataSource: DataSourceMode;
  activeView: WorkbenchViewId;
  onViewChange: (view: WorkbenchViewId) => void;
  currentUser: CurrentUserInfo;
  workbench: WorkbenchState;
  templatesState: TemplateManagementState;
  qualityState: QualityConsoleState;
  actions: VariantActionHandlers;
  isLoading: boolean;
  liveFallbackNotice: string | null;
  onRefreshData: () => Promise<void>;
}
