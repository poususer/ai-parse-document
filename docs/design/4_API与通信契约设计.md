# 4 API 与通信契约设计

**实施定稿 v1.2（含 Stage 1 闭环增补）**。依据 `../../requirement.md`、[增量单](../../requirement_delta_v1_1.md)、[信任边界](1_系统与技术架构设计.md)、[算法](2_AI能力与编排设计.md)和[数据字典](3_数据模型与存储设计.md)。路径相对内网同源 `/api/v1`。`<…>` 均为合成占位符。共 75 条方法与路径组合（Wave 2 核心 57 条，Wave 3 扩展看板、ENFORCE 切流审批/回滚、免下载逐页光栅预览及 Stage 1 业务闭环接口，共 22 张排序白名单）。

## 1. 通用约定

- HTTPS、UTF-8 JSON、`snake_case`、UUID、RFC 3339 UTC 时间、`YYYY-MM-DD` 业务日。号码用字符串，金额带定点和币种。枚举区分大小写，缺省区别于 `null`。未知输入、重复键或无效组合返回 `REQ_INVALID`。破坏性变更升级路径版本。
- 读取 200，创建 201，异步受理 202 带 `Location`，退出 204。响应带 `X-Request-ID`，敏感结果 `Cache-Control: no-store`。文件流和 SSE 不套 JSON。
- 信封 `code` 为 `OK/ACCEPTED/PARTIAL_SUCCESS` 或错误码。失败任务查询仍为 200，检查 `data.status/error_code/errors`。请求失败 `data=null`，错误不回显原文。紧凑示例仅列 `data`。

```json
{"request_id":"<request_id>","code":"OK","message":"成功","data":{"company_id":"<company_id>"},"errors":[],"meta":{}}
```

```json
{"request_id":"<request_id>","code":"POLICY_SENSITIVE_EXTERNAL_PARSE","message":"该资料不可使用外部解析","data":null,
 "errors":[{"scope":"BATCH","ref_id":"<batch_id>","code":"POLICY_SENSITIVE_EXTERNAL_PARSE","retryable":false}],"meta":{}}
```

**列表**。返回 `data.items`、`meta={next_cursor,has_more,limit}`。`limit` 默认 20，上限 100。签名 `cursor` 绑定主体、权限、过滤、排序和上行排序元组，权限变化后失效。仅接受一个 `sort` 键，可加 `-` 降序。服务端映射为固定列，未知键或表达式均 `REQ_INVALID`。默认 `-created_at`，同向追加主键（任务子表为 `task_id`），空值排末。下表覆盖全部分页 GET，过滤仅限对应接口所列参数和有时间列时的 `created_from,created_to`，区间左闭右开。详情中的固定数组按源顺序返回，不接受 `sort`。

| GET 列表路径 | 排序白名单 | 特殊默认或稳定键 |
|---|---|---|
| `/audit-logs` | `created_at,seq` | `-seq` |
| `/companies` | `created_at,display_name` | 通用 |
| `/templates` | `created_at,template_key,version_no` | 通用 |
| `/templates/{template_id}/fields` | `created_at,page,field_id` | `page` |
| `/fill-tasks/{task_id}/fields` | `created_at,field_id,render_status` | `field_id` |
| `/fill-tasks/{task_id}/report` | `created_at,field_id,render_status` | `field_id`，仅对逐域项分页 |
| `/companies/{company_id}/profile-versions` | `created_at,version_no` | `-version_no` |
| `/companies/{company_id}/profile-versions/{profile_version_id}/fields` | `created_at,field_path,confirmation_status` | `field_path` |
| `/eval/datasets` | `created_at,dataset_key,version_no` | 通用 |
| `/eval/datasets/{dataset_id}/samples` | `created_at,sample_ref,split` | 通用 |
| `/eval/parser-runs` | `created_at,mode,status` | 通用 |
| `/eval/parser-runs/{task_id}/metrics` | `created_at,parser_version,duration_ms` | 通用 |
| `/eval/parser-runs/{task_id}/report` | `parser_version,field_f1,fill_accuracy` | `parser_version`，同分按版本 |
| `/eval/llm-runs` | `created_at,gate_status,total_score` | 通用 |
| `/eval/llm-runs/{task_id}/scores` | `created_at,combination_key,total_score` | 通用 |
| `/eval/llm-runs/{task_id}/report` | `combination_key,total_score` | `combination_key`，同分按组合 |
| `/eval/llm-dashboard` | `created_at,combination_key,total_score` | 每运行每组合一项，追加 `task_id,combination_key` |
| `/tasks` | `created_at,kind,status` | 通用 |
| `/users` | `created_at,subject,display_name` | 通用（Wave 3） |
| `/role-grants` | `created_at,expires_at` | 通用（Wave 3） |
| `/batches` | `created_at,status` | 通用（Wave 3） |
| `/eval/release-queue` | `created_at,sample_ref` | 通用（Wave 3） |

**幂等与并发**。除认证外的 POST、PATCH 带高熵 `Idempotency-Key`，按主体、方法、实际路径和键摘要隔离。请求摘要含规范化载荷、附件摘要和适用的 `If-Match`。重放先验权，再返回原资源现状，禁止重复派单或计费。在途返回 `REQ_IN_PROGRESS` 和 `Retry-After`，异体同键返回 `REQ_IDEMPOTENCY_CONFLICT`。至少保留 24 小时，在途不失效。分片 PUT 按文件、片号和摘要天然幂等。签名 URL 不缓存，重复签发不延长原窗口。

仅档案纠错、模板域编辑、模板纠错和模板发布四个已有资源写入口使用 `ETag/If-Match`。读取当前公司档案或模板详情取强标签，重放判定后比较版本，缺失 428，冲突 412。新增资源、任务和数据集等写入按唯一约束、冻结状态或条件更新保护。

`template_field_id` 是域记录 UUID，`field_id` 是 PDF 域名，`field_path` 是业务路径。异步资源使用 `task_id`，即评测的 `run_id`。

## 2. 认证、安全与审计

### 2.1 会话

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `POST /auth/login` | `{"subject":"<subject>","password":"<credential>"}`，内网身份校验 | `{"access_token":"<jwt>","expires_in":900,"token_type":"Bearer"}`，另设刷新 Cookie |
| `POST /auth/refresh` | HttpOnly 刷新 Cookie、CSRF 头与 `{}` | 仅签发新的 Access JWT，不延长刷新有效期 |
| `POST /auth/logout` | 刷新凭证及 CSRF 头 | 204，递增 `auth_version`，清除 Cookie，所有设备退出 |
| `GET /me` / `GET /auth/me` | Bearer | 返回 `user_id,subject,display_name,roles,company_ids,permissions,extra_permissions,batch_ids,has_org_scope,grants,capabilities` |

内网身份适配器验密。Access JWT 15 分钟，Refresh JWT 固定 7 天，分离用途和受众。校验算法白名单、签名、签发方、受众、类型、过期、`sub`、登录标识 `sid`、数据库里的启用状态与 `auth_version`。刷新保持 `sid`，Cookie 设 `Secure/HttpOnly/SameSite=Strict` 且限认证路径，校验来源与 CSRF。停用、撤权或退出使旧凭证全部失效，长连接每次推送及心跳前复核。JWT 禁入查询串、日志及 SSE URL。

### 2.2 RBAC

| 能力 | `OPERATOR` | `REVIEWER` | `ADMIN` |
|---|---|---|---|
| 建公司、上传、定级、触发解析、填表、套用默认与重填 | 是 | —（注：纠错后重填与套用默认可用） | — |
| 授权/组织公司的档案、证据、成品与报告（含逐页光栅预览） | 是 | 是 | — |
| 归属改绑/合并、原地纠错/补录 | 是 | 是 | — |
| 独立复核脱敏副本、队列审核与离线回流 | — | 是 | — |
| 已发布模板清单 | 是 | 是 | 是 |
| 模板导入、映射、修订、发布 | — | — | 是 |
| 数据集、样本增删改、双评测、分数、去值报告、ENFORCE 切流与回滚 | — | — | 是 |
| 去值审计查询、用户/授权列表、授予/更新/撤销权限 | — | — | 是 |

角色可叠加，逐项校验公司、用途、密级。禁止创建公司级 `ADMIN`（`company_id` 非空返回 400 `REQ_INVALID`），`ADMIN` 仅允许 `ORG` 级且无客户原件/业务页图读取权。`ORG` 级 `OPERATOR`/`REVIEWER`（`company_id=None` 且无 `batch:<id>` 范围限制）可访问全组织公司列表、批次列表及全部组织业务任务；`OPERATOR` 对所负责或组织级公司直接拥有上传、封包、归属处理、填表、原地纠错/缺失补录及重填全闭环权限；`REVIEWER` 作为可选复核与样本放行角色。`sensitive.download` 须显式授予（含本地开发种子 `user@local.dev` 的 `OPERATOR` 组织授权），评测原始 I/O 需 `eval.trace.read` 和全部来源公司授权。复核者不能审批自己的材料或纠错，回流审核走离线命令。任务、订阅、下载继承资源权限，取消限仍有执行权的发起人。无权探测 ID 返回 404，已知动作缺权限 403。服务主体不可交互登录。

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `GET /audit-logs` | `?resource_id=<id>&created_from=<time>` | `items` 含 `request_id,actor_id,action,decision,reason_code,created_at`，无正文 |
| `GET /users` | `?subject=<q>&search=<q>&status=ACTIVE&sort=created_at&limit=20` | 仅 `ADMIN`，分页返回 `user_id,subject,display_name,status,is_service_account,created_at,active_grants` |
| `GET /role-grants` | `?user_id=<id>&role=REVIEWER&company_id=<id>&active_only=true` | 仅 `ADMIN`，分页返回授权含 `grant_id,user_id,role,company_id,permissions,extra_permissions,batch_ids,expires_at,is_active` |
| `POST /users/{user_id}/roles` | `{"code":"REVIEWER","company_id":"<company_id>","permissions":["sensitive.download","batch:<id>"],"expires_at":"<time>"}` | 201，`{"grant_id":"<grant_id>"}`，附加权限仅限角色许可（`ADMIN` 仅允许 `company_id=null`） |
| `PATCH /users/{user_id}/roles/{grant_id}` | `{"permissions":[...],"expires_at":"<time>","clear_expires_at":false}` | 200，更新附加权限/`batch:<id>`/过期时间并递增 `auth_version` |
| `POST /users/{user_id}/roles/{grant_id}/revoke` | `{"reason":"<reason_code>"}` | `{"revoked":true}`，使授权到期并提升 `auth_version` |

登录、刷新、退出、授权变更、定级与封包、路由拒绝、外联与脱敏、档案读取和纠错、离线审核回流、模板发布、评测冻结和执行、门禁与 ENFORCE 切流/回滚、取消、逐页预览（轻量 `PREVIEW_PAGE_VIEW`）、下载签发与高风险正式下载（`PDF_DOWNLOAD_EXPORT`）均写 `audit_logs`。写入同事务记录，受控读取、切流/回滚和出站先持久化审计再变更状态，审计不可用时拒绝高风险操作。仅记 ID、用途、决策、版本和计量，禁止记录凭据、查询串、明文值和模型正文。

## 3. 资料上传与解析

| 方法与路径 | 请求 | 响应与约束 |
|---|---|---|
| `POST /companies` | `{"external_ref":"<opaque_ref>","display_name":"<company>"}` | 201，`{"company_id":"<company_id>","revision":1}` |
| `GET /companies` | `?limit=20` | `items` 含 `company_id,display_name,active_profile_version_id` |
| `POST /batches` | 见下例，`company_id` 可省略，必传 `sensitivity_level` 和文件清单 | 201，`OPEN`，未绑定返回 `company_id=null`，密级无默认值 |
| `POST /companies/{company_id}/batches` | 保留已选公司入口，正文不重复传公司 | 201，与指定公司创建批次相同 |
| `GET /batches` | `?company_id=<id>&status=OPEN&sensitivity_level=<lvl>&limit=20` | 分页返回授权批次含 `batch_id,company_id,uploaded_by,part_size_bytes,status,document_count,ready_document_count,uploaded_parts_count,total_parts_count,documents`（含 `filename,received_parts` 断点续传）；`ADMIN` 403 |
| `GET /batches/{batch_id}` | 无请求体 | `batch_id,company_id,uploaded_by,part_size_bytes,binding_revision,resolution,sensitivity_level,status,created_at,sealed_at,expires_at,documents`，逐件含 `doc_id,filename,upload_status,received_parts,task_id` |
| `POST /batches/{batch_id}/resolve-company` | `{"action":"REBIND","target_company_id":"<target_id>","binding_revision":1,"reason":"<reason_code>"}` | 200，`batch_id,company_id,binding_revision,resolution`，`action` 仅 `REBIND/MERGE` |
| `PUT /batches/{batch_id}/documents/{doc_id}/parts/{part_no}` | 二进制分片、`Content-Range`、`X-Part-SHA256` | `{"part_no":1,"received":true}`，同号同摘要可重传 |
| `POST /batches/{batch_id}/documents/{doc_id}/complete` | `{"part_count":1,"sha256":"<digest>"}` | `{"doc_id":"<doc_id>","upload_status":"READY"}` |
| `POST /batches/{batch_id}/seal` | `{"route":"LOCAL"}`，缺省 `LOCAL`，`EXTERNAL` 只允许非敏感 | 202，`{"batch_id":"<batch_id>","status":"SEALED","tasks":[{"doc_id":"<doc_id>","task_id":"<task_id>","status":"QUEUED"}]}` |
| `GET /documents/{doc_id}/parse` | 可选 `?task_id=<task_id>`，默认最近一次 | 返回 `task_id,status,route,parser_version,page_count,failed_pages,classifications`，有产物时返回实际路线 |
| `POST /documents/{doc_id}/parse-jobs` | `{"route":"LOCAL","supersedes_task_id":"<task_id>"}` | 202，新 `task_id,status`，仅终态后可重跑，保留旧 IR |

```json
{"sensitivity_level":"SENSITIVE","documents":[
  {"client_ref":"d1","filename":"<file>.pdf","media_type":"application/pdf","size_bytes":4096,"part_count":1,"sha256":"<digest_1>"},
  {"client_ref":"d2","filename":"<file>.png","media_type":"image/png","size_bytes":2048,"part_count":1,"sha256":"<digest_2>"}
]}
```

```json
{"batch_id":"<batch_id>","company_id":null,"binding_revision":0,"resolution":{"method":"PENDING","alert_level":null},
 "status":"OPEN","sensitivity_level":"SENSITIVE","part_size_bytes":8388608,"expires_at":"<time>",
 "documents":[{"client_ref":"d1","doc_id":"<doc_id_1>"},{"client_ref":"d2","doc_id":"<doc_id_2>"}]}
```

**自动归属**。未指定公司时限有建公司权的组织操作员，绑定前仅上传人和获授权的处理身份可访问。首次 `FILL` 抽取后按 EIN 精确优先、归一化法定名称与注册州次之匹配。唯一命中验权后归属并生成新基版，未命中且身份充分自动新建。仅名称与州命中（无 EIN 等）返回 `resolution={"method":"NAME_STATE","alert_level":"YELLOW"}`，报告提示复核。不得覆盖矛盾 EIN。身份不明或多命中返回 `TASK_STATE_CONFLICT`，禁止泄露无权公司。

**人工处理**。`REVIEWER` 须获批次与新旧公司授权，未绑定时须有该批次复核权限。只允许封包后无在途写入时处理。`REBIND` 指定或纠正归属，`MERGE` 将本批证据归入另一已有档案。条件更新绑定版，过期 `REQ_VERSION_CONFLICT`，状态不符 `TASK_STATE_CONFLICT`。审计前后归属、理由及操作者，立即隔离误绑版本并撤销受影响下载，下次按批次发起 `FILL` 在目标公司重建或融合，历史 PDF 不改写。

按实体验型 PDF、PNG、JPG、TXT、DOCX、XLSX。默认每包 50 件、单件 100 MiB、总计 500 MiB、24 小时内封包。每件从 1 按 8 MiB 编片，末片可短，支持乱序和多文件并发，最多 3 流。`application/octet-stream`，如 `Content-Range: bytes 0-4095/4096`。校验长度、边界、片及整件 SHA-256 十六进制摘要。缺片补传，整件损坏置 `REJECTED`，原件或密级变化新建批次，过期返回 410。

封包冻结清单并为每份文档创建 `PARSE`。敏感包显式外部解析拒绝且不派单。`Location` 指向批次查询，按件订阅。任意重试与评测均反查原件。敏感外部模型强制先按文档 2 白名单脱敏再本地还原，映射失效拒绝还原并报 `POLICY_EGRESS_DENIED`。不接受客户端指定对象键、外部地址或关闭脱敏。`.eml/.msg` 和压缩包仅预留内部扩展口，当前 415 `UPLOAD_FORMAT`。

## 4. 模板接入、填表与档案

### 4.1 模板版本

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `POST /templates` | `multipart/form-data`，`template_key`、空白 PDF `file`、`sha256`、可选 `parent_id` | 202，`{"template_id":"<template_id>","task_id":"<task_id>","status":"QUEUED"}`，触发 `TEMPLATE_IMPORT` |
| `GET /templates` | `?status=PUBLISHED` | `items` 含 `template_id,template_key,version_no,mode,status` |
| `GET /templates/{template_id}` | 无请求体 | `template_id,version_no,status,mode,page_count,field_count,revision` 和 `ETag` |
| `GET /templates/{template_id}/fields` | `?mapping_status=PROPOSED` | `items` 含域、语义、Widget 与映射，见下例 |
| `PATCH /templates/{template_id}/fields/{template_field_id}` | `If-Match`，映射、转换器与默认配置 | 200，`template_field_id,mapping_status,revision` 和新 `ETag`，仅草稿 |
| `POST /templates/{template_id}/corrections` | `If-Match`，`{"template_field_id":"<template_field_id>","field_paths":["company.legal_name"],"transform_id":"identity","reason":"<reason>"}` | 201，`correction_id,template_id,status`，从已发布版派生 `DRAFT` |
| `POST /templates/{template_id}/publish` | `If-Match`，`{"rule_version":"rules@1"}` | `{"template_id":"<template_id>","status":"PUBLISHED","mapping_hash":"<digest>"}` |

只接收空白内部模板，默认上限 50 MiB。自动解析 AcroForm 域树、原始 `/TU`、页码和框，生成映射草稿。禁止固化示例映射。

```json
{"template_field_id":"<template_field_id>","field_id":"<opaque_field_id>","ft":"/Tx","tu":"Legal name / 法定名称",
 "page":1,"rect":[20,30,230,52],"widgets":[{"page":1,"rect":[20,30,230,52],"rotation":0}],
 "mapping_status":"PROPOSED","field_paths":["company.legal_name"],"transform_id":"identity","default_rule":null}
```

```json
{"field_paths":["company.legal_name"],"transform_id":"identity","parameters":{},"required":true,
 "mapping_status":"APPROVED","default_rule":null}
```

`field_paths` 按位置展开为 `template_mappings`，支持受控地址拼接、Checkbox/Radio 导出值映射。专属补抽改用空 `field_paths` 加 `parameters.ad_hoc={field_path,value_type,description}`，只生成一条无标准定义的模板映射。管理员确认发布后自动复用。拒绝未知或跨版本标准路径、可执行表达式、动态项默认和越权默认。`COORDINATE_OVERLAY` 只返回识别结果，发布和填表拒绝。禁止修改已发布版本。

### 4.2 填表与下载

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `POST /fill-tasks` | 见示例，`batch_id` 与 `base_profile_version_id` 恰选一个 | 202，`task_id,status,stage`，`Location` 指向统一任务查询 |
| `POST /fill-tasks/{task_id}/apply-defaults` | `{"confirmed":true}`，原任务 ID，显式确认 | 202，`task_id,source_task_id,status,stage,defaults_applied`，`Location` 指向新的 `FILL` |
| `PATCH /fill-tasks/{task_id}/application` | `Idempotency-Key`，`{"application":{"application.xxx":{"value":...,"evidence":[...]}},"use_latest_profile":true}` | 202，`task_id,source_task_id,status,stage,base_profile_version_id,application_keys`，合并 `application.*` 并按需取最新活跃档案重填 |
| `GET /fill-tasks/{task_id}` | 无请求体 | `task_id,status,company_id,batch_id,resolution,template_id,base_profile_version_id,as_of_date,source_task_id,defaults_applied,application,task_trust_score,has_red_alerts,render_check,pdf_available,errors` |
| `GET /fill-tasks/{task_id}/fields` | 可按 `value_source_tier,render_status,alert_level` 筛选 | 按域返回 `field_id,output_value,value_source_tier,confidence_score,alert_level,conflicts,render_status,reason,inputs` |
| `GET /fill-tasks/{task_id}/report` | 可按 `exceptions_only=true` 筛选 | `task_trust_score,has_red_alerts,resolution,conflicts,summary,missing_required,uncovered_documents,checks,items`，逐域项同字段接口并附证据与待补项 |
| `POST /fill-tasks/{task_id}/download` | `{"purpose":"<purpose_code>"}` | `{"url":"<temporary_internal_url>","expires_at":"<time>","sha256":"<digest>","has_red_alerts":true}`，仅可下载成品 |
| `GET /downloads/{ticket_id}` | 签发 URL 的短时签名参数及同主体 Bearer | 200，`application/pdf`、`Content-Disposition: attachment`，响应头 `X-Has-Red-Alerts: true` 或 `false`，审计 `PDF_DOWNLOAD_EXPORT` |
| `GET /fill-tasks/{task_id}/preview` | 无请求体（限 `OPERATOR`/`REVIEWER`，`ADMIN` 返回 403） | 200，`task_id,status,pdf_available,has_red_alerts,render_mode,page_count,pages,supported_formats,default_dpi,max_dpi` |
| `GET /fill-tasks/{task_id}/preview/pages/{page}` | `?dpi=150&format=png`（限 `OPERATOR`/`REVIEWER`，`ADMIN` 返回 403） | 200，`image/png` 或 `image/jpeg`、`Content-Disposition: inline`、`Cache-Control: no-store, max-age=0`、`X-Content-Type-Options: nosniff`，图面烧录半透明水印（用户+UTC时间+资源ID），审计 `PREVIEW_PAGE_VIEW` |

```json
{"batch_id":"<batch_id>","template_id":"<template_id>","as_of_date":"<business_date>"}
```

```json
{"company_id":"<company_id>","base_profile_version_id":"<base_profile_version_id>","template_id":"<another_template_id>","as_of_date":"<business_date>"}
```

```json
{"task_id":"<task_id>","status":"QUEUED","stage":"VALIDATE"}
```

按批次触发可省略 `company_id`，提供时须与已绑定公司一致。须封包、全部逐件任务终态且至少一份可抽取 IR，冻结每件最新任务和产物，不回用旧件。复用时 `base_profile_version_id` 即同公司档案的 `profile_version_id`。日期缺省为服务器冻结业务日，模板须已发布。可选 `application` 按注册路径提供 `{value,evidence}`，证据形状见 §4.3，限本次申请。模板专属值从冻结 `ir.v1` 即时补抽，两者仅存当次任务。`PROJECTION` 无版本号。`inputs` 每项含 `position,profile_field_id,field_path`，任务输入的 `profile_field_id=null`，无输入取 `[]`，另返规则、文档或模板依据。

**默认基线**。`POST /fill-tasks` 禁止传默认开关，初次仅写 `DOCUMENT_EXTRACTED/RULE_DERIVED`，合规默认空项为 `ABSTAIN_NULL`。`POST /api/v1/fill-tasks/{task_id}/apply-defaults` 复验源任务授权、有效绑定、可用成品及已发布模板。未明确确认报 `REQ_INVALID`，非成功或部分成功、已套用或无适用空项报 `TASK_STATE_CONFLICT`。沿用 §1 幂等，冻结源任务输入与基线版本，仅补无相反证据的适用空项为 `TEMPLATE_DEFAULT`。重新渲染、质检、出报告和下载，审计确认人，不覆盖原成品或新建档案。沿用原任务阶段、事件与轮询协议。

**实时质检**。每次填表均执行文档 2 §7 的本地确定性校验，逐域 `confidence_score` 和 `task_trust_score` 均为 0–1，任务质检完成前分数与红警标志可空。`alert_level=GREEN/YELLOW/RED`。报告顶层 `conflicts[]` 汇总全部同件、跨件与新旧冲突（含已裁决和未映射项），逐域含关联组，形状见 §4.3。任一字段或文档 `RED` 时，报告及下载签发均返回 `has_red_alerts=true`，文件流头同步为真，客户端在报告及下载前醒目提示核查。无红警返回 `false`。汇总不受分页或筛选影响，红警本身不阻断下载。

**来源与确认状态**。字段与逐域结果的 `value_source_tier` 仅允许 `DOCUMENT_EXTRACTED`、`RULE_DERIVED`、`TEMPLATE_DEFAULT`、`ABSTAIN_NULL`。推导和默认分别返回规则及模板依赖，实证沿 `inputs` 定位原件，弃权值为 `null` 并返回原因。档案 `confirmation_status` 为 `AUTO_CONFIRMED`、`HUMAN_CONFIRMED`、`LOW_CONFIDENCE`、`CONFLICT` 或 `MISSING`。两者均由服务端判定，不接受客户端改写。

**部分成功示例**。HTTP 200 查询可用成品。低分或冲突有可写值仍直出，缺依据的必填域留空。客户端展示异常与报告，不能将该状态显示为全部完成。

```json
{"request_id":"<request_id>","code":"PARTIAL_SUCCESS","message":"成品可用，存在待补字段",
 "data":{"task_id":"<task_id>","status":"PARTIAL_SUCCESS","template_id":"<template_id>",
   "company_id":"<company_id>","resolution":{"method":"EIN","alert_level":null},
   "base_profile_version_id":"<base_profile_version_id>","as_of_date":"<business_date>",
   "source_task_id":null,"defaults_applied":false,"task_trust_score":0.89,"has_red_alerts":true,
   "pdf_available":true,"render_check":{"page_count":11,"verified_count":165,"blank_count":1,"failed_count":0,"checks":[]},
   "errors":[{"scope":"FIELD","ref_id":"<template_field_id>","code":"FIELD_REQUIRED_MISSING","retryable":false}]},
 "errors":[{"scope":"FIELD","ref_id":"<template_field_id>","code":"FIELD_REQUIRED_MISSING","retryable":false}],"meta":{}}
```

**预签名**。核验公司、密级、权限、对象版本、任务终态及自检。内网代理签名地址绑定主体、`sid`、用途、对象版本、审计 ID 和截止时间，敏感最长 60 秒，其他 300 秒。客户端以 Bearer fetch 取流，代理复验后仅在服务端生成更短效 MinIO 预签名 GET。剥离日志签名参数，禁缓存与来源泄露，过期重签。

**免下载逐页光栅预览与双轨审计**。`GET /fill-tasks/{task_id}/preview`（及其 `/pages/{page}`）与 `GET /documents/{doc_id}/preview`（及其 `/pages/{page}`）由服务端在本地零出境渲染单页 PNG/JPEG 光栅图，图面烧录半透明防泄密水印（用户主体 + UTC 时间 + 资源 ID），响应强制 `Content-Disposition: inline`、`Cache-Control: no-store, max-age=0`、`X-Content-Type-Options: nosniff`。仅授权的 `OPERATOR`/`REVIEWER` 可预览，`ADMIN` 访问返回 403 `AUTH_FORBIDDEN`。PDF 走 `pypdfium2` 光栅化，PNG/JPEG 走 Pillow，TXT/DOCX/XLSX 走安全文本降级光栅渲染，损坏或不支持媒体类型返回结构化错误码（`415 UPLOAD_FORMAT` / `422 PARSE_INVALID_IR` / `422 PDF_VERIFY_FAILED`）。审计拆分为轻量 `PREVIEW_PAGE_VIEW` 与高风险正式下载 `PDF_DOWNLOAD_EXPORT`（既有 `/download` 红警确认与 60s/300s 票据链路不变）。

### 4.3 档案与纠错

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `GET /companies/{company_id}/profile` | 当前基础档案 | `company_id,profile_version_id,version_no,as_of_date` 与公司 `ETag` |
| `GET /companies/{company_id}/profile-versions` | 可按 `batch_id` 过滤 | `items` 含 `profile_version_id,parent_id,version_no,batch_id` |
| `GET /companies/{company_id}/profile-versions/{profile_version_id}/fields` | `?confirmation_status=CONFLICT` 或 `?exceptions_only=true` | 分页字段明细，含置信度、证据与可见冲突 |
| `GET /documents/{doc_id}/pages/{page}` | `?artifact_id=<artifact_id>` | `doc_id,page,page_kind,elements`，限被授权的冻结 IR 页面与定位，逻辑页返回源位置 |
| `GET /documents/{doc_id}/preview` | 无请求体（限 `OPERATOR`/`REVIEWER`，`ADMIN` 返回 403） | 200，`doc_id,batch_id,media_type,sensitivity_level,preview_supported,render_mode,page_count,pages,unsupported_reason` |
| `GET /documents/{doc_id}/preview/pages/{page}` | `?dpi=150&format=png`（限 `OPERATOR`/`REVIEWER`，`ADMIN` 返回 403） | 200，服务端光栅化/文本安全降级渲染并烧录水印，强制 `inline`、`no-store, max-age=0`、`nosniff`，审计 `PREVIEW_PAGE_VIEW` |
| `POST /companies/{company_id}/corrections` | 当前公司 `If-Match`、基版、`profile_field_id` 或 `standard_path`/`field_path`、修正值、理由、证据 | 201，`correction_id,profile_version_id,version_no,changed_paths` 和新 `ETag`；目标标准字段未抽出时按 `standard_path` 新建补录 `HUMAN_CONFIRMED` |

```json
{"profile_field_id":"<profile_field_id>","field_path":"company.legal_name","normalized_value":"<synthetic_a>",
 "value_source_tier":"DOCUMENT_EXTRACTED","confidence_score":0.74,"alert_level":"YELLOW","confirmation_status":"CONFLICT","reason":"<fallback_reason>",
 "conflicts":[{"field_path":"company.legal_name","selected_value":"<synthetic_a>","decision":"FALLBACK","reason":"<fallback_reason>",
   "candidates":[{"normalized_value":"<synthetic_a>","authority_level":1,"doc_id":"<doc_a>","page":1,"evidence_snippet":"<synthetic_a>"},
                 {"normalized_value":"<synthetic_b>","authority_level":4,"doc_id":"<doc_b>","page":2,"evidence_snippet":"<synthetic_b>"}]}]}
```

```json
{"base_profile_version_id":"<base_profile_version_id>","profile_field_id":"<profile_field_id>","new_value":"<verified_value>",
 "reason":"<reason>","evidence":[{"artifact_id":"<artifact_id>","doc_id":"<doc_id>","page":1,"element_id":"e1",
 "evidence_snippet":"<verified_value>","bbox":[0.1,0.2,0.4,0.3]}]}
```

```json
{"correction_id":"<correction_id>","profile_version_id":"<new_base_id>","version_no":2,"changed_paths":["company.legal_name"]}
```

接收当前基础档案中 `LOW_CONFIDENCE/CONFLICT/MISSING`、带黄红警字段，以及模板需要但基础档案尚未抽出的静态标准路径（无 `profile_field_id`，通过 `standard_path`/`field_path` 补录，`profile.v1` 注册路径校验且拒绝 `application.*`/`ad_hoc.*` 动态路径）的实证纠错/补录，包含模型已裁决冲突。服务端核验证据归属、规范值与权限，生成 `HUMAN_CONFIRMED` 的 `DOCUMENT_EXTRACTED`（缺失项补录置置信度 0.95），保留冲突轨迹，原有推导重新计算。无依据时拒绝写值。模板问题走模板纠错；本次专属上下文请通过 `PATCH /fill-tasks/{task_id}/application` 修订并自动重填，或新触发任务消费最新基版。

## 5. 双评测作为独立资源

### 5.1 数据集

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `POST /eval/datasets` | `{"dataset_key":"<key>","kind":"GOLDEN"}` | 201，`dataset_id,version_no,status`，初始 `DRAFT` |
| `GET /eval/datasets` | `?kind=GOLDEN&status=FROZEN` | `items` 含 `dataset_id,version_no,kind,status,sample_count` |
| `GET /eval/release-queue` | `?dataset_id=<id>&status=PENDING&limit=20`（需 `REDACTED_COPY_REVIEW`） | 分页返回 `redacted_copy=true` 的样本复核队列，含 `dataset_id,dataset_key,dataset_status,sample_id,sample_ref,release_decision,release_status,can_review` |
| `POST /eval/datasets/{dataset_id}/samples` | `multipart/form-data`，`metadata`（含可选 `redacted_copy`）、可选 `input_file`/`redacted_file`、`gold`、`gold_pdf` | 201，`sample_id,sample_hash,sensitivity_level,has_gold,has_gold_pdf,redacted_copy,release_status`；禁止把原始 `SENSITIVE` 未脱敏源标记为 `redacted_copy` |
| `GET /eval/datasets/{dataset_id}/samples` | 可按 `split` 过滤 | `items` 含 `sample_id,sample_ref,split,tags,has_gold,has_gold_pdf,redacted_copy,release_decision,release_status`，不含答案 |
| `PATCH /eval/datasets/{dataset_id}/samples/{sample_id}` | `Idempotency-Key`，JSON 或 `multipart/form-data`（`metadata`, `redacted_file`, `gold`, `gold_pdf`） | 200，仅 `DRAFT` 集允许更新字段/标记 `redacted_copy` 或上传 `redacted_file`，重置待复核状态 |
| `PUT /eval/datasets/{dataset_id}/samples/{sample_id}` | `Idempotency-Key`，`multipart/form-data`（同 POST） | 200，仅 `DRAFT` 集允许整体替换样本（含 `REJECT` 被驳回样本），清零 `release_audit_id` 与驳回决策 |
| `DELETE /eval/datasets/{dataset_id}/samples/{sample_id}` | `Idempotency-Key` | 200，`{"deleted":true,"sample_id":"<id>","dataset_id":"<id>","previous_release_decision":"REJECT"}`，仅 `DRAFT` 集（含 `REJECT` 样本），审计 `EVAL_SAMPLE_REMOVED` |
| `POST /eval/datasets/{dataset_id}/samples/{sample_id}/release` | `{"decision":"APPROVE","reason":"<reason_code>"}` | `{"release_audit_id":"<audit_id>"}`，仅独立审查 `redacted_copy=true` 样本 |
| `POST /eval/datasets/{dataset_id}/freeze` | `{"expected_sample_count":120}` | `dataset_id,status,manifest_hash`，校验标注、来源、划分和发布记录后冻结（驳回样本经 `DELETE` 移除或 `PUT`/`PATCH` 替换重审后即可冻结） |

```json
{"sample_ref":"<sample_ref>","batch_id":"<batch_id>","template_id":"<template_id>",
 "split":"HOLDOUT","tags":{"format":"PDF","multi_page":true,"redacted_copy":true}}
```

黄金包强制独立 `gold` 附件，结构按文档 3 §3.7。端到端按人工标准 PDF 复标规范字段、预期空值、来源及填表结果，仅少量难图另附转录和表格结构，模型回归附允许证据。脱敏副本须先在内网独立处理、人工重新定级为非敏感、分开上传并复核，原批次不变。冻结后只读。影子由内部采样器创建有限窗口的 `SHADOW` 数据集，自动引用经授权原件，不进入黄金集。

### 5.2 解析引擎

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `POST /eval/parser-runs` | 基准或影子示例，指定路由注册表版本和固定下游 | 202，`task_id,status,mode`，资格检查失败不派发 |
| `GET /eval/parser-runs` | `?mode=BENCHMARK&dataset_id=<dataset_id>` | `items` 含 `task_id,mode,dataset_id,status,created_at` |
| `GET /eval/parser-runs/{task_id}` | 无请求体 | `task_id,status,mode,dataset_id,parser_versions,fixed_pipeline,completed_units,total_units,errors` |
| `GET /eval/parser-runs/{task_id}/report` | 可按 `parser_version`、样本标签筛选 | 分层指标与配对差值，见下例 |
| `GET /eval/parser-runs/{task_id}/metrics` | `?sample_id=<sample_id>&parser_version=<version>` | `items` 为逐样本 `metrics,duration_ms,peak_rss_bytes,cost,currency,error_code` |

```json
{"mode":"BENCHMARK","dataset_id":"<dataset_id>","parser_versions":["local-cpu@1","external@1"],
 "fixed_pipeline":{"prompt_version":"extract@1","model_name":"<model>","model_revision":"<revision>",
 "template_id":"<template_id>","rule_version":"rules@1","as_of_date":"<business_date>","temperature":0},
 "budget":{"max_cost":"<amount>","currency":"USD","max_pages":500}}
```

```json
{"task_id":"<task_id>","mode":"BENCHMARK","coverage":{"attempted":120,"paired":120,"failed":0},
 "items":[{"parser_version":"local-cpu@1","cer":0.02,"wer":0.04,"numeric_exact":0.99,"teds":0.96,
 "cell_accuracy":0.97,"layout_f1":0.98,"reading_order":0.98,"header_footer_f1":0.98,"continuation_f1":0.95,
 "field_f1":0.96,"fill_accuracy":0.95,"page_p50_ms":180,"page_p95_ms":430,"peak_rss_bytes":83886080,
 "cost_per_page":"0.000000","currency":"USD"}],"paired_delta":{"field_f1":0.01,"fill_accuracy":0.02}}
```

完整报告示例含 Wave 3 指标。Wave 2 只接受 `BENCHMARK`，`SHADOW` 请求报 `REQ_INVALID`，TEDS、IoU 版面及阅读顺序等高阶指标均为 `null` 并附原因。对比至少含一个本地和一个外部版本，全清单必须 `NON_SENSITIVE`。差值按候选减首个基准计算，附分母与缺测原因。无真值影子仅报差异、性能、成本与覆盖率。

### 5.3 大模型回归与看板

| 方法与路径 | 请求 | 响应 |
|---|---|---|
| `POST /eval/llm-runs` | 仅手动创建 `REGRESSION`，见示例。`ONLINE` 由业务调用自动创建 | 202，`task_id,status,gate_status` |
| `GET /eval/llm-runs` | `?mode=REGRESSION&gate_status=PASS` | `items` 含 `task_id,mode,status,total_score,gate_status` |
| `GET /eval/llm-runs/{task_id}` | 无请求体 | `task_id,status,matrix,baseline_run_id,completed_units,total_units,gate_status,errors` |
| `GET /eval/llm-runs/{task_id}/report` | `?combination_key=<key>` 可选 | 返回分层均分、版本、门禁原因、基线差异、费用和分组统计 |
| `GET /eval/llm-runs/{task_id}/scores` | 可按 `sample_id,combination_key,purpose` 过滤 | `items` 含 `call_id,rule_score,golden_score,judge_score,total_score,details,error_code`，默认去值 |
| `GET /eval/llm-dashboard` | `?dataset_id=<dataset_id>&purpose=EXTRACT&model_name=<model>` | Wave 3，`items` 按运行与组合返回趋势点，含 `task_id,combination_key,created_at,total_score` 和版本维度 |
| `GET /eval/cutovers` | `?purpose=EXTRACT` 可选（限 `ADMIN`） | Wave 3，`active_versions,approved_versions,cutovers,rollbacks`，查询当前生效版本及切流/回滚历史 |
| `POST /eval/cutovers/approve` | `Idempotency-Key`，`{"offline_report_task_id":"<run_id>","candidate_version":{...},"rollback_target":{...},"reason":"<reason>"}`（限 `ADMIN`） | Wave 3，校验 `ENFORCE+PASS` 离线回归裁决，先持久化 `CUTOVER_APPROVED` 审计再更新内存生效版本 |
| `POST /eval/cutovers/rollback` | `Idempotency-Key`，`{"target_version":{...},"from_version":{...},"reason":"<reason>","trigger_source":"MANUAL_ADMIN"}`（限 `ADMIN`） | Wave 3，回滚至历史已批准可回滚版本，先持久化 `VERSION_ROLLED_BACK` 审计再切换生效版本，过期基线返回 412 `REQ_VERSION_CONFLICT` |

```json
{"mode":"REGRESSION","dataset_id":"<dataset_id>","baseline_run_id":"<baseline_task_id>",
 "matrix":[{"parser_version":"local-cpu@1","prompt_version":"extract@1","model_name":"<model_a>","purpose":"EXTRACT"},
           {"parser_version":"local-cpu@1","prompt_version":"extract@2","model_name":"<model_b>","purpose":"EXTRACT"}],
 "gate_policy":"<approved_policy_version>"}
```

```json
{"task_id":"<task_id>","status":"SUCCEEDED","gate_mode":"ENFORCE","gate_status":"FAIL","total_score":94.65,
 "items":[{"combination_key":"<key>","parser_version":"local-cpu@1","prompt_version":"extract@1","model_name":"<model_a>",
 "purpose":"EXTRACT","rule_score":0.96,"golden_score":0.97,"judge_score":0.8,"total_score":94.65,
 "exact_match":0.93,"normalized_match":0.96,"abstention_precision":0.98,"hallucination_rate":0.01,
 "grounding_accuracy":0.99,"input_tokens":4200,"output_tokens":640,"p95_ms":2100,"cost":"<amount>","currency":"USD",
 "gate_status":"FAIL","reasons":["ABSTENTION_BELOW_GATE"]}]}
```

每次矩阵限同用途。后端冻结模型修订、基线和门禁策略，入参 `gate_policy` 为版本名，存储展开为含模式、版本和阈值的 JSONB，`gate_mode` 取其 `mode`。禁止客户端覆盖策略。Wave 1～2 固定 `REPORT_ONLY`，只报告不阻断，`judge_score=null`。上例为 Wave 3 批准启用 `ENFORCE` 后的示意，首次无基线记 `INSUFFICIENT`（明确失败优先）。层分 0–1、总分 0–100。线上与离线分列。`SENSITIVE` 线上质检仅本地确定性执行，任何模式严禁外部 LLM-as-a-Judge，违规返回 `POLICY_EGRESS_DENIED`。两种评测共用任务取消、订阅及轮询，重跑使用新幂等键。

## 6. 异步协议

| 方法与路径 | 用途 | 响应 |
|---|---|---|
| `GET /tasks` | 按权限与 `kind,status,company_id` 过滤 | 分页任务摘要 |
| `GET /tasks/{task_id}` | 权威状态与轮询 | 200 返回快照，按 `revision` 判断变化 |
| `POST /tasks/{task_id}/cancel` | `{"reason":"<reason_code>"}` | 排队任务 200 `CANCELLED`，运行任务 202 且 `cancel_requested=true`，其他终态拒绝 |
| `GET /tasks/{task_id}/events` | `Accept: text/event-stream`，Bearer，可选 `Last-Event-ID` | 单任务有序 SSE 流，订阅前重新校验任务权限 |

```json
{"task_id":"<task_id>","kind":"FILL","status":"RUNNING","stage":"RENDER","completed_units":80,
 "total_units":166,"revision":12,"last_event_id":"27","cancel_requested":false,
 "company_id":"<company_id>","batch_id":"<batch_id>","template_id":"<template_id>",
 "resource_id":"<task_id>","created_at":"<time>","error_code":null,"errors":[]}
```

`QUEUED → RUNNING → SUCCEEDED/PARTIAL_SUCCESS/FAILED/CANCELLED`，排队可取消，受控重试从运行退回排队。`stage` 严格使用文档 3 的 `kind` 阶段表。`last_event_id` 是与当前快照一致的任务内十进制序号字符串，空历史为 `"0"`，与 `revision` 分开。

### 6.1 SSE 帧

采用带 Authorization 的 fetch 流。响应 `Content-Type: text/event-stream`，禁代理缓冲和缓存。每帧以空行结束，UTF-8 单行 JSON。每 15 秒发送注释心跳，无 ID、不落事件。示例仅含元数据。

```text
retry: 3000
id: 28
event: stage_changed
data: {"task_id":"<task_id>","revision":13,"status":"RUNNING","stage":"VERIFY","completed_units":166,"total_units":166}

: heartbeat

```

所有 `data` 必含 `task_id,revision`。`id` 来自 `task_events.seq`。下列为额外载荷，禁止其他事件名。

| `event` | 附加 `data` 示例 | 时机 |
|---|---|---|
| `stage_changed` | `{"status":"RUNNING","stage":"EXTRACT","completed_units":0,"total_units":166}` | 状态或阶段改变，包括排队与最终终态 |
| `doc_parsed` | `{"doc_id":"<doc_id>","page_count":3,"failed_page_count":0}` | 有效 IR 提交，属于 `PARSE` |
| `field_extracted` | `{"profile_version_id":"<base_id>","field_path":"company.legal_name","confirmation_status":"AUTO_CONFIRMED","value_source_tier":"DOCUMENT_EXTRACTED"}` | 字段持久化，无原值与片段 |
| `pdf_ready` | `{"base_profile_version_id":"<base_id>","pdf_available":true,"has_red_alerts":true}` | 成品已验证且可鉴权下载，无签名地址 |
| `eval_progress` | `{"completed_units":20,"total_units":120,"failed_units":1}` | 两类评测的单元提交 |
| `error` | `{"code":"UPSTREAM_TIMEOUT","scope":"DOCUMENT","ref_id":"<doc_id>","retryable":true}` | 业务错误，可恢复与否由状态和重试标志判断 |

**续传**。首次可先取任务快照，再携带 `Last-Event-ID` 请求严格大于该序号的事件。不携带从保留起点读取。服务端先订阅通知再取数据库高水位，按序回放、补查竞争窗口，后续通知只驱动查表，心跳前检查漏发。按 `(task_id,id)` 去重，不能按 `revision` 丢弃同一事务的多个事件。非法或超前序号 400，过期 410 `EVENT_CURSOR_EXPIRED`，重新取快照和结果后用新序号续传。终态 `stage_changed` 最后送达后关闭，已读完终态重连可返回 204。

**轮询兜底**。45 秒未收到帧，网络断开或代理阻断时用上次已处理 ID 重连，初始 3 秒、指数退避加抖动，最长 30 秒。连续三次失败切 `GET /tasks/{task_id}`，初始 2 秒，退避至 10 秒，遵守 `Retry-After`。取终态后拉明细并停止。401 仅刷新一次再续，权限撤销立即关闭且停止重试。慢客户端断开回放，服务端不无限缓存。`error` 业务帧与网络异常分开处理。

## 7. 分级错误与降级

顶层稳定码按领域分类。错误项统一 `{scope,ref_id,code,retryable}`，可选 `page,field_path,retry_after_seconds`。`scope` 取 `REQUEST/BATCH/DOCUMENT/PAGE/FIELD/TASK/SAMPLE/PROVIDER`。HTTP 列用于同步拒绝或直接读取依赖，异步失败保留同码在任务结果。原因和门禁标签均不充当 API 错误码。

| 层级 | HTTP / `code` | 行为 |
|---|---|---|
| 请求与上传 | 400 `REQ_INVALID`，413 `UPLOAD_LIMIT`，415 `UPLOAD_FORMAT`，422 `UPLOAD_CHECKSUM`，409 `UPLOAD_INCOMPLETE`，410 `UPLOAD_EXPIRED` | 修正参数、补缺片或重建批次 |
| 幂等与版本 | 409 `REQ_IN_PROGRESS`、`REQ_IDEMPOTENCY_CONFLICT`、`TASK_STATE_CONFLICT`，428 `REQ_PRECONDITION`，412 `REQ_VERSION_CONFLICT` | 在途稍后同键重试，版本冲突读取新版重新提交 |
| 身份与策略 | 401 `AUTH_REQUIRED`，403 `AUTH_FORBIDDEN`、`POLICY_SENSITIVE_EXTERNAL_PARSE`、`POLICY_EGRESS_DENIED`，404 `RESOURCE_NOT_FOUND` | 重新认证或拒绝，禁止以重试绕行 |
| 业务与证据 | 422 `PARSE_INVALID_IR`、`PARSE_PAGE_FAILED`、`FIELD_REQUIRED_MISSING`、`FIELD_EVIDENCE_INVALID`、`TEMPLATE_UNSUPPORTED`、`TEMPLATE_MAPPING_INVALID`、`PDF_VERIFY_FAILED` | 隔离坏页、明确留空、修正映射或阻断下载 |
| 评测与模型 | 422 `EVAL_DATASET_INVALID`、`EVAL_BUDGET_EXCEEDED`、`MODEL_SCHEMA_INVALID` | 不合格输入拒绝，失败样本入分母，禁止伪造成功 |
| 流与容量 | 410 `EVENT_CURSOR_EXPIRED`，429 `SYS_RATE_LIMITED`，503 `SYS_OVERLOADED` | 重建快照或按 `Retry-After` 退避 |
| 外部依赖 | 429 `UPSTREAM_RATE_LIMITED`，504 `UPSTREAM_TIMEOUT`，503 `UPSTREAM_CIRCUIT_OPEN`，502 `UPSTREAM_INVALID_RESPONSE` | 按出口独立熔断与降级，不透传供应商正文 |
| 基础设施 | 503 `SYS_UNAVAILABLE`，500 `SYS_INTERNAL` | 记录 `request_id`，停止不安全操作，查任务后再决定同键重试 |

**默认预算**。每个出口独立限并发和费用，连接 3 秒，解析单次 60 秒，模型单次 90 秒。仅对确认可安全重放的限流、超时或暂时不可用最多追加两次尝试，遵守 `Retry-After` 或指数退避加抖动。供应商结果未知且无幂等保证时先对账。最近 60 秒连续 5 次依赖故障熔断 60 秒，半开只放一个获准探测，失败重新打开。输入错误和安全拒绝不计为供应商故障。

- 非敏感业务外部解析可回落本地，保留原错误、实际 `parser_version` 与计量。本地敏感解析失败只走本地重试或局部失败。评测禁止偷换引擎和模型。
- 模型结构失败按文档 2 最多修复一次，业务仅使用获准的本地替代或已验证确定性结果。其余字段 `ABSTAIN_NULL`，不放宽证据和默认规则。强制脱敏失败禁止明文重试。
- 可用部分结果统一 `PARTIAL_SUCCESS`，失败页、样本和字段逐项列出。完全失败 `FAILED`，无安全成品时绝不签发下载。Redis 通知故障回查持久事件，数据库或授权不可判定时停止外联。

联调断言见[实施契约 §3](../../changes/CHG-20261212-001/design.md)。
