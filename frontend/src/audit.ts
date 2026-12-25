import { list, type User } from "./api.ts";
import { formatBusinessValue, type Batch, type Company } from "./domain.ts";

export interface Audit {
  audit_id: string; seq: number; action: string; decision: string; created_at: string;
  actor_id: string | null; resource_id: string | null; company_id: string | null;
  resource_type: string; reason_code: string | null; sensitivity_level?: string;
  context?: { task_count?: number; document_count?: number };
}
export interface Grant {
  grant_id: string; user_id: string; role: string; company_id: string | null; company_display_name: string | null;
  extra_permissions: string[]; batch_ids: string[]; expires_at: string | null; is_active: boolean;
}
export interface Person {
  user_id: string; subject: string; display_name: string; status: string; is_service_account: boolean;
}
export const actions: Record<string,string> = {
  ROLE_GRANTED: "授予角色", ROLE_REVOKED: "撤销角色", PREVIEW_PAGE_VIEW: "查看水印页", PDF_DOWNLOAD_EXPORT: "成品导出",
  CUTOVER_APPROVED: "批准切流", VERSION_ROLLED_BACK: "回滚版本", TEMPLATE_PUBLISHED: "发布模板",
  AUTH_LOGIN: "账号登录", AUTH_REFRESH: "会话续期", AUTH_LOGOUT: "账号退出", COMPANY_DATA_READ: "调阅档案",
  PROFILE_READ: "调阅档案", PROFILE_FIELDS_READ: "核对档案", PROFILE_CORRECTED: "档案纠错",
  COMPANY_RESOLVED: "确认公司归属", BATCH_CREATED: "新建批次", BATCH_SEALED: "封存批次",
  EVAL_FROZEN: "冻结数据集", EVAL_EXECUTED: "执行评测", GATE_EVALUATED: "门禁判定",
  TASK_CANCELLED: "取消任务", DOWNLOAD_ISSUED: "签发下载凭证", DOWNLOAD_ACCESSED: "访问下载",
  FEEDBACK_REVIEWED: "复核反馈", FEEDBACK_EXPORTED: "导出反馈", SHADOW_SAMPLED: "抽取影子样本",
  JUDGE_EVALUATED: "模型裁判", ROUTE_DENIED: "解析路由受限", POLICY_EGRESS_DENIED: "外发受限",
  CREDENTIAL_REDACTED: "凭据脱敏", COMPANY_CREATED: "创建公司", DOWNLOAD_REVOKED: "撤销下载",
  EVAL_DATASET_CREATED: "新建数据集", EVAL_SAMPLE_ADDED: "录入样本", EVAL_SAMPLE_REMOVED: "移除样本",
  EVAL_SAMPLE_REPLACED: "替换样本", EVAL_SAMPLE_UPDATED: "修改样本", EXTERNAL_PARSE_EXECUTED: "外部解析",
  FILL_APPLICATION_UPDATED: "修改申请并重填", FILL_DEFAULTS_APPLIED: "套用默认值", ORPHAN_CLEANUP: "清理失联文件",
  TEMPLATE_CORRECTION: "修订模板", TEMPLATE_FIELD_PATCH: "修改映射", TEMPLATE_IMPORT_REQUEST: "导入模板",
  TEMPLATE_PUBLISH: "申请发布模板", DEPLOYMENT_VERSION_SEEDED: "初始化生效版本", GATE_POLICY_REGISTERED: "登记门禁策略",
  AUDIT_QUERY: "查询审计", CUTOVER_STATE_READ: "查看切流状态", DOCUMENT_PAGE_READ: "查看原件页",
  DOWNLOAD_ACCESS: "核验下载权限", DOWNLOAD_ISSUE: "申请签发", EVAL_DATASET_CREATE: "申请建集",
  EVAL_DATASET_FREEZE: "申请冻结", EVAL_DATASET_LIST: "查看数据集", EVAL_RELEASE_QUEUE_LIST: "查看待复核副本",
  EVAL_SAMPLE_ADD: "申请添加样本", EVAL_SAMPLE_DELETE: "申请移除样本", EVAL_SAMPLE_LIST: "调阅样本",
  EVAL_SAMPLE_RELEASE_REVIEW: "脱敏副本复核", EVAL_SAMPLE_REPLACE: "申请替换样本", EVAL_SAMPLE_SOURCE_READ: "核对样本来源",
  EVAL_SAMPLE_UPDATE: "申请修改样本", EVAL_TRACE_ACCESS: "查看评测原始记录", FILL_APPLY_DEFAULTS: "申请套用默认",
  FILL_TRIGGER: "发起填表", LLM_EVAL_CREATE: "发起模型回归", LLM_EVAL_DASHBOARD: "查看评测看板",
  LLM_EVAL_LIST: "查看模型评测记录", LLM_EVAL_READ: "调阅模型评测", LLM_EVAL_REPORT: "查看回归报告",
  LLM_EVAL_SCORES: "查看模型得分", PARSER_EVAL_CREATE: "发起解析评测", PARSER_EVAL_LIST: "查看解析评测记录",
  PARSER_EVAL_METRICS: "查看解析指标", PARSER_EVAL_READ: "调阅解析评测", PARSER_EVAL_REPORT: "查看解析报告",
  PROFILE_VERSIONS_LIST: "查看档案版本", ROLE_GRANT_LIST: "查询授权", USER_LIST: "查询用户", ROLE_UPDATED: "修改授权",
};

export const decisions: Record<string,string> = {
  ALLOW: "允许", ALLOWED: "已放行", DENY: "拒绝", DENIED: "已阻止", REVOKED: "撤销", SUCCESS: "成功", FAILED: "失败",
};
export function allowed(decision: string) {
  return ["ALLOW", "ALLOWED", "SUCCESS"].includes(decision);
}
const resources: Record<string,string> = {
  SESSION: "会话", USER: "用户", USER_ROLE: "用户授权", AUDIT_LOG: "审计记录", COMPANY: "公司",
  COMPANY_PROFILE_VERSION: "档案版本", UPLOAD_BATCH: "收件批次", DOCUMENT: "原件", FILL_TASK: "填表任务",
  TEMPLATE: "模板", EVAL_DATASET: "评测集", EVAL_SAMPLE: "评测样本", TASK: "异步任务",
  PARSER_EVAL_RUN: "解析评测", LLM_EVAL_RUN: "模型评测", CUTOVER: "切流记录",
};
export function resourceName(entry: Audit) {
  return resources[entry.resource_type?.toUpperCase()] ?? "关联对象";
}
export function actionName(entry: Audit) {
  if (entry.reason_code === "GRANT_UPDATED") return "修改授权";
  if (entry.action === "FEEDBACK_REVIEWED" && entry.resource_type === "EVAL_SAMPLE") return "脱敏副本复核决定";
  return actions[entry.action] ?? resourceName(entry) + "操作";
}
const reasons: Record<string,string> = {
  SERVICE_ACCOUNT_INTERACTIVE_FORBIDDEN: "服务账号限制登录", NO_ACTIVE_ROLE_GRANTS: "授权已过期",
  PERMISSION_DENIED: "缺少权限", ORG_OPERATOR_REQUIRED: "需要组织业务权限", EVAL_TRACE_PERMISSION_REQUIRED: "缺少原始记录权限",
  SOURCE_COMPANY_ACCESS_DENIED: "来源公司未授权", COMPANY_SCOPE_REQUIRED: "缺少公司范围",
  TARGET_OR_SOURCE_COMPANY_DENIED: "来源或目标公司未授权", ALLOWED_UNBOUND_UPLOADER: "上传人可调阅",
  ALLOWED_UNBOUND_REVIEWER: "已授权复核", UNBOUND_BATCH_ACCESS_DENIED: "未获批次授权", RESOURCE_SCOPE_REQUIRED: "缺少资源范围",
  OK: "核验通过", ALLOWED: "授权通过", AUTHORIZED: "授权通过", GRANT_UPDATED: "授权信息已更新",
  ENQUEUED: "已进入队列", USER_REQUEST: "用户主动取消", INVALID_CREDENTIALS: "登录资料无效",
  SESSION_REVOKED: "会话已撤销", USER_DISABLED: "账号已停用", ROLE_PERMISSION_REQUIRED: "缺少角色权限",
  PII_RESIDUE_FOUND: "残留个人信息", DROP_NOISY_SAMPLE: "样本含过多干扰", CLEAN_AFTER_REPLACE: "替换后已通过",
  SENSITIVE_DOWNLOAD_FORBIDDEN: "缺少敏感下载权限", POLICY_SENSITIVE_EXTERNAL_PARSE: "敏感资料限制外部解析",
  SELF_REVIEW_FORBIDDEN: "须由他人独立复核", COMPANY_ACCESS_DENIED: "超出公司授权范围",
};
export function reasonLabel(code: string | null) {
  if (!code) return "未附理由";
  return reasons[code] ?? formatBusinessValue(code.replaceAll("_", " "));
}
export function timestamp(entry: { created_at: string }) {
  return new Date(entry.created_at).toLocaleString("zh-CN", { hour12: false });
}

export async function directory() {
  const [people, grants, visible, created] = await Promise.all([
    list<Person>("/users"), list<Grant>("/role-grants?include_expired=true"),
    list<Company>("/companies"), list<Audit>("/audit-logs?action=COMPANY_CREATED"),
  ]);
  const companies: Record<string,string> = {};
  for (const event of created) {
    if (event.company_id) companies[event.company_id] = "公司 · " + timestamp(event) + " 登记 · 流水 " + event.seq;
  }
  for (const g of grants) {
    if (g.company_id && g.company_display_name) companies[g.company_id] = formatBusinessValue(g.company_display_name);
  }
  for (const c of visible) companies[c.company_id] = formatBusinessValue(c.display_name);
  const users = Object.fromEntries(people.map(p => [p.user_id,
    formatBusinessValue(p.display_name || p.subject) + (p.display_name && p.display_name !== p.subject ? " · " + formatBusinessValue(p.subject) : "")]));
  return { people, users, grants, companies };
}

// Pure administrators can see desensitized batch events, but cannot read customer manifests.
export async function batchOptions(user: User, sealed: boolean) {
  const [events, batches] = await Promise.all([
    list<Audit>("/audit-logs?action=" + (sealed ? "BATCH_SEALED" : "BATCH_CREATED")),
    user.roles.some(r => r !== "ADMIN") ? list<Batch>("/batches" + (sealed ? "?status=SEALED" : "")) : [],
  ]);
  const options: Record<string,string> = {};
  const sensitive = new Set<string>();
  for (const event of events) {
    const id = event.resource_id;
    if (!id || !allowed(event.decision) || (sealed && event.context?.task_count && event.context.task_count > 1)) continue;
    if (event.sensitivity_level === "SENSITIVE") {
      sensitive.add(id);
      if (sealed) continue;
    }
    options[id] = timestamp(event) + " · " + (event.company_id ? "已归属" : "待归属") + " · 流水 " + event.seq;
  }
  for (const batch of batches) {
    if (sealed && batch.documents.length !== 1) continue;
    options[batch.batch_id] = formatBusinessValue(batch.documents[0]?.filename, "资料") + " · " + timestamp(batch);
    if (batch.sensitivity_level === "SENSITIVE") sensitive.add(batch.batch_id);
  }
  return { options, sensitive };
}
