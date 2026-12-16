export interface User {
  user_id: string;
  roles: ("OPERATOR" | "REVIEWER" | "ADMIN")[];
  company_ids: string[];
  has_org_scope: boolean;
  batch_ids: string[];
  capabilities: {
    can_manage_roles: boolean; can_review_redacted_copy: boolean; can_manage_eval: boolean;
    can_fill: boolean; can_upload_batch: boolean; can_create_company: boolean;
    can_correct_profile: boolean; can_resolve_company: boolean;
  };
}

const messages: Record<string, string> = {
  AUTH_REQUIRED: "身份验证失败，请重新登录。",
  AUTH_FORBIDDEN: "当前身份没有此操作权限。",
  POLICY_EGRESS_DENIED: "资料未通过安全核验，请联系管理员核查。",
  REQ_VERSION_CONFLICT: "资料已被修改，请对照最新版本后再提交。",
  REQ_INVALID: "请检查必填项及内容格式。",
  REQ_IN_PROGRESS: "请求正在处理中，请稍后刷新。",
  TASK_STATE_CONFLICT: "当前状态不允许此操作，请刷新后核对。",
  RESOURCE_NOT_FOUND: "资料不存在或不在授权范围内。",
  TEMPLATE_MAPPING_INVALID: "映射、转换或默认条件不符合模板规则。",
  TEMPLATE_UNSUPPORTED: "仅支持可填写的表单模板。",
  FIELD_REQUIRED_MISSING: "必填项缺少依据，请补录或补传资料。",
  UPLOAD_EXPIRED: "批次已过期，请新建批次。",
  UPLOAD_INCOMPLETE: "文件分片不完整，请续传。",
  REQ_PRECONDITION: "请重新读取最新版本。",
  FIELD_EVIDENCE_INVALID: "原件证据与修正内容不符。",
  UPLOAD_FORMAT: "文件格式不受支持。",
  UPLOAD_LIMIT: "文件大小或数量超出上限。",
  UPLOAD_CHECKSUM: "文件校验失败，请重新选择文件。",
  EVAL_DATASET_INVALID: "数据集不满足评测条件，请检查样本与冻结状态。",
  PDF_VERIFY_FAILED: "成品校验未通过。",
  SYS_RATE_LIMITED: "请求过于频繁，请稍后重试。",
};
interface Issue { scope: string; ref_id?: string; field_path?: string; code: string }
const refs: Record<string, string> = {
  company_id: "公司", batch_id: "批次", template_id: "模板", expires_at: "到期时间", role: "角色",
  permissions: "附加权限", evidence: "原文依据", standard_path: "补录字段", application: "申请资料",
  sample_ref: "样本名称", gold: "真值标注", redacted_file: "脱敏副本", field_paths: "映射路径",
};
const scopes: Record<string, string> = {
  REQUEST: "提交内容", DOCUMENT: "原件", BATCH: "批次", FIELD: "表单项", PAGE: "原件页", SAMPLE: "样本", TASK: "任务",
};
const translations: [RegExp, string][] = [
  [/encrypted payload is invalid/i, "当前环境无法解密这份资料，请核对服务配置。"],
  [/corrected ein/i, "联邦税号须为九位数字。"],
  [/invalid country code/i, "请核对国家代码。"],
  [/invalid us state code/i, "请核对美国州代码。"],
  [/invalid zip code/i, "请核对邮政编码。"],
  [/invalid.*date/i, "请填写明确的年月日。"],
  [/invalid email/i, "请核对电子邮箱。"],
  [/invalid phone/i, "请核对联系电话。"],
  [/must be mapped before publish/i, "必填项尚未建立映射，请补齐后发布。"],
  [/already.*grant|active grant|already.*role/i, "该用户已有此范围的角色，请修改现有授权。"],
  [/expires_at/i, "请将到期时间设在未来。"],
  [/release was REJECTED/i, "请移除或替换被驳回的样本。"],
  [/redacted.*(review|release|approv)/i, "脱敏副本须通过独立复核。"],
  [/redacted_file|SENSITIVE.*redacted/i, "请单独上传已脱敏副本。"],
  [/gold/i, "请核对样本的真值标注、格式和来源。"],
  [/frozen dataset|only.*draft/i, "数据集已锁定，请选择草稿版本。"],
  [/snippet|evidence.*(page|found|match|document|artifact)/i, "请核对原件、页码及摘录，依据须来自当前档案。"],
  [/not eligible|not correctable|only exceptions/i, "当前字段已确认，请对照最新档案。"],
  [/standard_path/i, "请选择可补录的静态档案字段。"],
  [/source fill task/i, "请等待原填表任务完成后再重填。"],
  [/template.*publish/i, "请选用已发布的模板。"],
  [/part.*missing|incomplete/i, "请补齐缺失的文件分片。"],
  [/credential pattern/i, "提交内容含疑似凭据，请移除后重试。"],
];

function localizedMessage(code: string, message: string) {
  if (/[\u4e00-\u9fff]/.test(message) && !/[{}[\]\n]|Bearer |[a-f0-9]{8}-[a-f0-9]{4}-/i.test(message)) {
    return message.replace(/\b[A-Z][A-Z_]{2,}\b|\b[a-z]+[._][\w.]+/g, word => refs[word] ?? "相关内容").slice(0, 240);
  }
  return translations.find(([pattern]) => pattern.test(message))?.[1] ?? messages[code] ?? "请求失败，请核对所选资料及当前权限。";
}

export class ApiError extends Error {
  status: number;
  issues: Issue[];
  backendMessage: string;
  constructor(status: number, code: string, message = "", issues: Issue[] = []) {
    super(localizedMessage(code, message));
    this.status = status;
    this.backendMessage = message;
    this.issues = issues;
  }
}
export function errorText(error: unknown, names: Record<string, string> = {}) {
  if (!(error instanceof ApiError)) return "无法完成请求，请检查连接后重试。";
  const details = error.issues.map(issue => {
    const ref = issue.ref_id ?? "";
    const label = names[ref] ?? names[issue.field_path ?? ""] ?? refs[ref] ?? scopes[issue.scope] ?? "相关资料";
    const reason = messages[issue.code];
    if (issue.scope === "REQUEST" && label === scopes.REQUEST && !reason) return "";
    return reason && reason !== error.message ? label + " · " + reason : label;
  });
  return [error.message, ...new Set(details.filter(Boolean))].join("　");
}

const prefix = "/api/v1";
let access = "";
let expires = 0;
let session = new AbortController();
let refreshing: Promise<void> | undefined;
let csrf = "";

function clear() {
  session.abort();
  session = new AbortController();
  refreshing = undefined;
  access = csrf = "";
  expires = 0;
  window.dispatchEvent(new Event("signed-out"));
}

function readCsrf() {
  return document.cookie.split("; ").find(c => c.startsWith("apd_csrf_token="))?.slice("apd_csrf_token=".length) ?? "";
}
async function failure(response: Response) {
  const info = await response.json().catch(() => null);
  throw new ApiError(response.status, info?.code, typeof info?.message === "string" ? info.message : "", Array.isArray(info?.errors) ? info.errors : []);
}
export function checkIdentity() {
  if (access && csrf !== readCsrf()) clear();
}

async function authenticate(action: "login" | "refresh" | "logout", body = {}) {
  const { signal } = session;
  const headers = new Headers({ "Content-Type": "application/json" });
  if (action !== "login") {
    const current = readCsrf();
    if (!current || (csrf && csrf !== current)) throw new ApiError(401, "AUTH_REQUIRED");
    headers.set("X-CSRF-Token", current);
  }
  const result = await fetch(prefix + "/auth/" + action, {
    method: "POST", headers, signal, credentials: "same-origin", body: JSON.stringify(body),
  });
  if (!result.ok) return failure(result);
  if (action === "logout") return;
  const { data } = await result.json();
  signal.throwIfAborted();
  csrf = readCsrf();
  access = data.access_token;
  expires = Date.now() + (data.expires_in - 30) * 1000;
}

function refresh() {
  if (!refreshing) {
    const current = session;
    refreshing = authenticate("refresh").catch(error => {
      if (current === session && error instanceof ApiError && [401,403].includes(error.status)) clear();
      throw error;
    }).finally(() => { if (current === session) refreshing = undefined; });
  }
  return refreshing;
}
export async function restore() {
  if (!readCsrf()) return null;
  await refresh();
  return get<User>("/me");
}
export async function login(subject: string, password: string) {
  await authenticate("login", { subject, password });
  return get<User>("/me");
}
export async function logout() {
  try {
    await authenticate("logout");
  } catch (error) {
    if (!(error instanceof ApiError && error.status === 401)) throw error;
  }
  clear();
}

export async function request(path: string, options: RequestInit = {}) {
  checkIdentity();
  const signal = options.signal ? AbortSignal.any([session.signal, options.signal]) : session.signal;
  if (!access) throw new ApiError(401, "AUTH_REQUIRED");
  if (Date.now() >= expires) await refresh();
  const headers = new Headers(options.headers);
  const send = () => {
    headers.set("Authorization", "Bearer " + access);
    return fetch(prefix + path, { ...options, signal, headers, cache: "no-store", redirect: "error" });
  };
  const before = access;
  let response = await send();
  if (response.status === 401 && !signal.aborted) {
    if (access === before) await refresh();
    response = await send();
    if (response.status === 401 && !signal.aborted) clear();
  }
  if (!response.ok) await failure(response);
  return response;
}
export async function read<T>(path: string, options?: RequestInit) {
  const response = await request(path, options);
  const { data, meta } = await response.json();
  return { data: data as T, etag: response.headers.get("ETag") ?? "", next: meta?.next_cursor as string | null };
}
export async function get<T>(path: string) {
  return (await read<T>(path)).data;
}
export async function pages<T, R extends { items: T[] } = { items: T[] }>(path: string) {
  const base = path + (path.includes("?") ? "&" : "?") + "limit=100";
  const first = await read<R>(base);
  let cursor = first.next;
  while (cursor) {
    const page = await read<R>(base + "&cursor=" + encodeURIComponent(cursor));
    first.data.items.push(...page.data.items);
    cursor = page.next;
  }
  return first.data;
}
export async function list<T>(path: string) {
  return (await pages<T>(path)).items;
}

export async function write<T = void>(path: string, payload: object, etag?: string, method = "POST", key = crypto.randomUUID()) {
  const headers = new Headers({ "Idempotency-Key": key });
  if (etag !== undefined) {
    if (!etag) throw new ApiError(412, "REQ_VERSION_CONFLICT");
    headers.set("If-Match", etag);
  }
  const multipart = payload instanceof FormData;
  if (!multipart) headers.set("Content-Type", "application/json");
  const body = multipart ? payload : JSON.stringify(payload);
  const options = { method, headers, body, signal: session.signal };
  try {
    return (await read<T>(path, options)).data;
  } catch (error) {
    // A lost response may follow a successful write. Replay once under
    // the original subject and idempotency key, including the same ETag.
    if (!(error instanceof TypeError) || options.signal.aborted) throw error;
    return (await read<T>(path, options)).data;
  }
}
export async function digest(file: Blob) {
  const hash = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, "0")).join("");
}
export async function download(id: string, reviewed: boolean) {
  const ticket = await write<{url: string; has_red_alerts: boolean; sha256: string}>(
    `/fill-tasks/${id}/download`, { purpose: "PDF_DOWNLOAD_EXPORT" });
  const link = new URL(ticket.url, location.origin);
  if (link.origin !== location.origin || !link.pathname.startsWith(prefix + "/downloads/") ||
    (ticket.has_red_alerts && !reviewed)) throw new ApiError(409, "TASK_STATE_CONFLICT");
  const response = await request(link.pathname.slice(prefix.length) + link.search);
  const pdf = await response.blob();
  if ((response.headers.get("X-Has-Red-Alerts") === "true" && !reviewed) ||
    pdf.type !== "application/pdf" || await digest(pdf) !== ticket.sha256) throw new ApiError(422, "PDF_VERIFY_FAILED");
  const anchor = document.createElement("a");
  anchor.href = URL.createObjectURL(pdf);
  anchor.download = "填表成品.pdf";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(anchor.href), 30000);
}
