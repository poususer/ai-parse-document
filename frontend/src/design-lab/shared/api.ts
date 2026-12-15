import { getMockLabSnapshot, type DesignLabSnapshot } from "./mockData";
import type {
  ApiEnvelope,
  CompanyProfileSnapshot,
  CurrentUserInfo,
  CutoverStateData,
  DataSourceMode,
  DeploymentVersionRef,
  ErrorCode,
  EvalDatasetSummary,
  FillTaskSummary,
  LlmDashboardGroupSummary,
  LlmDashboardPoint,
  LlmEvalRunSummary,
  ModelPurpose,
  PaginatedItems,
  ParserEvalRunSummary,
  ScenarioPreset,
  TemplateManagementState,
  TemplateMappingField,
  TemplateVersionSummary,
} from "./types";

export const API_V1_BASE = "/api/v1";
export const API_V1_ROUTE_COUNT = 65;

export class ApdApiError extends Error {
  readonly status: number;
  readonly code: ErrorCode | string;
  readonly requestId: string | null;

  constructor(
    message: string,
    status: number,
    code: ErrorCode | string,
    requestId: string | null = null,
  ) {
    super(message);
    this.name = "ApdApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}

export interface LiveLoadResult {
  snapshot: DesignLabSnapshot;
  usedFallback: boolean;
  notice: string | null;
}

function makeIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `idem-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

export class ApdApiClient {
  private accessToken: string | null = null;
  private mode: DataSourceMode;

  constructor(mode: DataSourceMode = "mock", accessToken: string | null = null) {
    this.mode = mode;
    this.accessToken = accessToken;
  }

  setMode(mode: DataSourceMode): void {
    this.mode = mode;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  setAccessToken(token: string | null): void {
    this.accessToken = token;
  }

  private async requestJson<T>(
    method: "GET" | "POST" | "PATCH" | "PUT",
    path: string,
    options?: {
      body?: unknown;
      ifMatch?: string | null;
      idempotencyKey?: string | null;
      requireIdempotency?: boolean;
    },
  ): Promise<{ data: T; etag: string | null; envelope: ApiEnvelope<T> }> {
    const headers: Record<string, string> = {
      Accept: "application/json",
    };
    if (this.accessToken) {
      headers["Authorization"] = `Bearer ${this.accessToken}`;
    }
    if (options?.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (options?.ifMatch) {
      headers["If-Match"] = options.ifMatch;
    }
    if (options?.requireIdempotency || options?.idempotencyKey) {
      headers["Idempotency-Key"] = options?.idempotencyKey ?? makeIdempotencyKey();
    }

    const res = await fetch(`${API_V1_BASE}${path}`, {
      method,
      headers,
      credentials: "include",
      body: options?.body !== undefined ? JSON.stringify(options.body) : undefined,
    });

    const etag = res.headers.get("ETag");
    const requestId = res.headers.get("X-Request-ID");
    const json = (await res.json().catch(() => null)) as ApiEnvelope<T> | null;

    if (!res.ok || !json || json.data === null) {
      const code = json?.code ?? (res.status === 401 ? "AUTH_REQUIRED" : "SYS_INTERNAL");
      const msg = json?.message ?? `HTTP ${res.status} (${path})`;
      throw new ApdApiError(msg, res.status, code, json?.request_id ?? requestId);
    }

    return { data: json.data, etag, envelope: json };
  }

  // -------------------------------------------------------------------------
  // Auth & Session (§2.1)
  // -------------------------------------------------------------------------

  async login(subject: string, password: string): Promise<CurrentUserInfo> {
    const { data } = await this.requestJson<{
      access_token: string;
      expires_in: number;
      token_type: string;
    }>("POST", "/auth/login", {
      body: { subject, password },
    });
    this.accessToken = data.access_token;
    return this.getMe();
  }

  async refreshSession(csrfToken: string): Promise<void> {
    const res = await fetch(`${API_V1_BASE}/auth/refresh`, {
      method: "POST",
      credentials: "include",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
      },
      body: JSON.stringify({}),
    });
    if (!res.ok) {
      throw new ApdApiError("Failed to refresh token", res.status, "AUTH_REQUIRED");
    }
    const json = (await res.json()) as ApiEnvelope<{ access_token: string }>;
    if (json.data?.access_token) {
      this.accessToken = json.data.access_token;
    }
  }

  async getMe(): Promise<CurrentUserInfo> {
    const { data } = await this.requestJson<{
      user_id: string;
      roles: CurrentUserInfo["roles"];
      company_ids: string[];
    }>("GET", "/me");
    return {
      user_id: data.user_id,
      subject: data.user_id,
      roles: data.roles,
      company_ids: data.company_ids,
      permissions: [],
      authenticated: true,
    };
  }

  // -------------------------------------------------------------------------
  // Core Read Endpoints (§3, §4, §5)
  // -------------------------------------------------------------------------

  async listTemplates(): Promise<TemplateVersionSummary[]> {
    const { data } = await this.requestJson<PaginatedItems<TemplateVersionSummary>>(
      "GET",
      "/templates?limit=20",
    );
    return data.items;
  }

  async getTemplateDetail(
    templateId: string,
  ): Promise<{ detail: TemplateVersionSummary; etag: string | null }> {
    const { data, etag } = await this.requestJson<TemplateVersionSummary>(
      "GET",
      `/templates/${encodeURIComponent(templateId)}`,
    );
    return { detail: data, etag };
  }

  async listTemplateFields(templateId: string): Promise<TemplateMappingField[]> {
    const { data } = await this.requestJson<PaginatedItems<TemplateMappingField>>(
      "GET",
      `/templates/${encodeURIComponent(templateId)}/fields?limit=100`,
    );
    return data.items;
  }

  async getFillTask(taskId: string): Promise<FillTaskSummary> {
    const { data } = await this.requestJson<FillTaskSummary>(
      "GET",
      `/fill-tasks/${encodeURIComponent(taskId)}`,
    );
    return data;
  }

  async getCompanyProfile(companyId: string): Promise<CompanyProfileSnapshot> {
    const { data, etag } = await this.requestJson<CompanyProfileSnapshot>(
      "GET",
      `/companies/${encodeURIComponent(companyId)}/profile`,
    );
    return { ...data, etag: etag ?? data.etag };
  }

  async listEvalDatasets(): Promise<EvalDatasetSummary[]> {
    const { data } = await this.requestJson<PaginatedItems<EvalDatasetSummary>>(
      "GET",
      "/eval/datasets?limit=20",
    );
    return data.items;
  }

  async listParserRuns(): Promise<ParserEvalRunSummary[]> {
    const { data } = await this.requestJson<PaginatedItems<ParserEvalRunSummary>>(
      "GET",
      "/eval/parser-runs?limit=20",
    );
    return data.items;
  }

  async listLlmRuns(): Promise<LlmEvalRunSummary[]> {
    const { data } = await this.requestJson<PaginatedItems<LlmEvalRunSummary>>(
      "GET",
      "/eval/llm-runs?limit=20",
    );
    return data.items;
  }

  async getLlmDashboard(): Promise<{
    items: LlmDashboardPoint[];
    groups: LlmDashboardGroupSummary[];
  }> {
    const { data } = await this.requestJson<{
      items: LlmDashboardPoint[];
      groups: LlmDashboardGroupSummary[];
    }>("GET", "/eval/llm-dashboard?limit=20");
    return data;
  }

  async getCutovers(): Promise<CutoverStateData> {
    const { data } = await this.requestJson<CutoverStateData>(
      "GET",
      "/eval/cutovers",
    );
    return data;
  }

  // -------------------------------------------------------------------------
  // Write Endpoints with Idempotency-Key & If-Match (§4 & §5)
  // -------------------------------------------------------------------------

  async applyDefaults(taskId: string): Promise<{ task_id: string; status: string }> {
    const { data } = await this.requestJson<{ task_id: string; status: string }>(
      "POST",
      `/fill-tasks/${encodeURIComponent(taskId)}/apply-defaults`,
      {
        body: { confirmed: true },
        requireIdempotency: true,
      },
    );
    return data;
  }

  async submitCorrection(params: {
    companyId: string;
    baseProfileVersionId: string;
    fieldPath: string;
    profileFieldId: string | null;
    newValue: string;
    reason: string;
    ifMatch: string;
    evidence: Array<{
      artifact_id: string | null;
      doc_id: string;
      page: number;
      element_id: string | null;
      evidence_snippet: string | null;
      bbox: [number, number, number, number] | null;
    }>;
  }): Promise<{ correction_id: string; profile_version_id: string; etag: string | null }> {
    const { data, etag } = await this.requestJson<{
      correction_id: string;
      profile_version_id: string;
    }>("POST", `/companies/${encodeURIComponent(params.companyId)}/corrections`, {
      ifMatch: params.ifMatch,
      requireIdempotency: true,
      body: {
        base_profile_version_id: params.baseProfileVersionId,
        profile_field_id: params.profileFieldId,
        field_path: params.fieldPath,
        new_value: params.newValue,
        reason: params.reason,
        evidence: params.evidence,
      },
    });
    return { ...data, etag };
  }

  async patchTemplateFieldDefault(params: {
    templateId: string;
    templateFieldId: string;
    ifMatch: string;
    payload: Record<string, unknown>;
  }): Promise<{ etag: string | null }> {
    const { etag } = await this.requestJson<Record<string, unknown>>(
      "PATCH",
      `/templates/${encodeURIComponent(params.templateId)}/fields/${encodeURIComponent(params.templateFieldId)}`,
      {
        ifMatch: params.ifMatch,
        requireIdempotency: true,
        body: params.payload,
      },
    );
    return { etag };
  }

  async publishTemplate(
    templateId: string,
    ifMatch: string,
    ruleVersion = "rules@1.1",
  ): Promise<{ template_id: string; status: string }> {
    const { data } = await this.requestJson<{ template_id: string; status: string }>(
      "POST",
      `/templates/${encodeURIComponent(templateId)}/publish`,
      {
        ifMatch,
        requireIdempotency: true,
        body: { rule_version: ruleVersion },
      },
    );
    return data;
  }

  async requestDownloadTicket(
    taskId: string,
    purpose: string,
  ): Promise<{
    url: string;
    expires_at: string;
    sha256: string;
    has_red_alerts: boolean;
  }> {
    const { data } = await this.requestJson<{
      url: string;
      expires_at: string;
      sha256: string;
      has_red_alerts: boolean;
    }>("POST", `/fill-tasks/${encodeURIComponent(taskId)}/download`, {
      requireIdempotency: true,
      body: { purpose },
    });
    return data;
  }

  async approveCutover(params: {
    offlineReportTaskId: string;
    candidateVersion: DeploymentVersionRef;
    reason: string;
  }): Promise<Record<string, unknown>> {
    const { data } = await this.requestJson<Record<string, unknown>>(
      "POST",
      "/eval/cutovers/approve",
      {
        requireIdempotency: true,
        body: {
          offline_report_task_id: params.offlineReportTaskId,
          candidate_version: params.candidateVersion,
          reason: params.reason,
        },
      },
    );
    return data;
  }

  async rollbackCutover(params: {
    purpose: ModelPurpose;
    targetVersionId: string;
    reason: string;
  }): Promise<Record<string, unknown>> {
    const { data } = await this.requestJson<Record<string, unknown>>(
      "POST",
      "/eval/cutovers/rollback",
      {
        requireIdempotency: true,
        body: {
          purpose: params.purpose,
          target_version_id: params.targetVersionId,
          reason: params.reason,
          trigger_source: "MANUAL_ADMIN",
        },
      },
    );
    return data;
  }

  getFillTaskPreviewPageUrl(taskId: string, page: number, dpi = 150): string {
    return `${API_V1_BASE}/fill-tasks/${encodeURIComponent(taskId)}/preview/pages/${page}?dpi=${dpi}&format=png`;
  }

  // -------------------------------------------------------------------------
  // Unified Design Lab Loader (Mock / Live with Unauthenticated Fallback)
  // -------------------------------------------------------------------------

  async loadDesignLabSnapshot(preset: ScenarioPreset): Promise<LiveLoadResult> {
    const fallback = getMockLabSnapshot(preset);

    if (this.mode === "mock") {
      return {
        snapshot: fallback,
        usedFallback: false,
        notice: null,
      };
    }

    try {
      const me = await this.getMe();
      const [templates, datasets, parserRuns, llmRuns] = await Promise.all([
        this.listTemplates().catch(() => null),
        this.listEvalDatasets().catch(() => null),
        this.listParserRuns().catch(() => null),
        this.listLlmRuns().catch(() => null),
      ]);

      let cutovers = fallback.qualityState.cutover_state;
      if (me.roles.includes("ADMIN")) {
        cutovers = await this.getCutovers().catch(() => cutovers);
      }

      const templatesState: TemplateManagementState = templates?.length
        ? {
            ...fallback.templatesState,
            templates,
            selected_template: templates[0] ?? fallback.templatesState.selected_template,
          }
        : fallback.templatesState;

      return {
        snapshot: {
          currentUser: me,
          workbench: fallback.workbench,
          templatesState,
          qualityState: {
            ...fallback.qualityState,
            datasets: datasets?.length ? datasets : fallback.qualityState.datasets,
            parser_runs: parserRuns?.length
              ? parserRuns
              : fallback.qualityState.parser_runs,
            llm_runs: llmRuns?.length ? llmRuns : fallback.qualityState.llm_runs,
            cutover_state: cutovers,
          },
        },
        usedFallback: false,
        notice: null,
      };
    } catch (err) {
      const reason =
        err instanceof ApdApiError
          ? `${err.code} (${err.status})`
          : "后端服务不可达";
      return {
        snapshot: fallback,
        usedFallback: true,
        notice: `Live 模式未建立登录态或后端离线（${reason}），已优雅回退至冻结 BrightCrate Global LLC 样例数据`,
      };
    }
  }
}
