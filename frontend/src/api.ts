export interface User {
  user_id: string;
  roles: ("OPERATOR" | "REVIEWER" | "ADMIN")[];
  company_ids: string[];
}

const messages: Record<string, string> = {
  AUTH_REQUIRED: "身份验证失败，请重新登录。",
  AUTH_FORBIDDEN: "当前身份没有此操作权限。",
  REQ_VERSION_CONFLICT: "资料已被修改，请对照最新版本后再提交。",
  REQ_INVALID: "请检查必填项及内容格式。",
  REQ_IN_PROGRESS: "请求正在处理中，请稍后刷新。",
  TASK_STATE_CONFLICT: "当前状态不允许此操作，请刷新后核对。",
  RESOURCE_NOT_FOUND: "资料不存在或不在授权范围内。",
  TEMPLATE_MAPPING_INVALID: "映射、转换或默认条件不符合模板规则。",
  TEMPLATE_UNSUPPORTED: "仅支持可填写的表单模板。",
  FIELD_EVIDENCE_INVALID: "原件证据与修正内容不符。",
  UPLOAD_FORMAT: "文件格式不受支持。",
  UPLOAD_LIMIT: "文件大小或数量超出上限。",
  UPLOAD_CHECKSUM: "文件校验失败，请重新选择文件。",
  EVAL_DATASET_INVALID: "数据集不满足评测条件，请检查样本与冻结状态。",
  PDF_VERIFY_FAILED: "成品校验未通过。",
  SYS_RATE_LIMITED: "请求过于频繁，请稍后重试。",
};
export class ApiError extends Error {
  status: number;
  constructor(status: number, code: string) {
    super(messages[code] ?? "操作未完成，请核对资料与连接后重试。");
    this.status = status;
  }
}
export function errorText(error: unknown) {
  return error instanceof ApiError ? error.message : "无法完成请求，请检查连接后重试。";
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
  throw new ApiError(response.status, info?.code);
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
