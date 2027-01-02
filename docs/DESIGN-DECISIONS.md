# AI Parse Document（溯页）· 核心架构与工程决策录

本文记录本仓库中经过代码实现与提交验证的 8 项核心架构决策，每项均标明权衡背景、落地约束与对应源码/提交依据。

---

## DD-01：PG-first 模块化单体与三存储极简分工

- **背景与取舍**：单组织企业单证系统包含大量强一致关系（公司/版本/证据/授权/任务/评测）和跨表引用，引入图数据库、独立向量库或 WebSocket 会成倍抬高运维与一致性成本。
- **决策**：采用 Python 模块化单体 + 三存储（PostgreSQL 16 + JSONB + `pgvector`、MinIO、Redis），不接图数据库、独立向量库或 WebSocket。
  - PostgreSQL 保存全部 36 张物理表，为任务终态、权限、审计链与非敏感辅助向量的唯一事实源。
  - MinIO 保存原件、分片、不可变 `ir.v1`、PDF 成品、报告与脱敏模型轨迹（对象键禁止含文件名与客户号）。
  - Redis 仅承担 Celery Broker、短时任务缓存、Pub/Sub 通知、限流熔断与最长 10 分钟加密脱敏映射。
- **收益与边界**：清空 Redis 后可从数据库完整恢复任务与事件流；案件原文严禁切片向量检索，仅非敏感 `RULE`/`MAPPING` 条目允许写入 `knowledge_entries`（`src/apd/knowledge/models.py` 强制拦截未脱敏 PII）。
- **源码与提交依据**：`src/apd/storage/models.py`、`src/apd/knowledge/store.py`、`migrations/versions/0001_initial_36_tables_and_pgvector.py`（提交 `12fdae5`）。

---

## DD-02：双密级零出站硬拦截与白名单占位符脱敏往返

- **背景与取舍**：企业证件含税号、护照、SSN、住址与联系人信息；单纯依赖提示词或事后脱敏无法抵御越权出站与模型侧记忆泄漏。
- **决策**：
  1. **密级不可降级**：上传时必须显式定级（`SENSITIVE` / `NON_SENSITIVE`），封包后不可降级；解析代理、队列消费与模型网关每次均按 ID 回库重算最高有效密级（未知密级一律按 `SENSITIVE` 处理）。
  2. **敏感解析零外联**：`enforce_parse_egress` 强拒 `SENSITIVE` 走 `EXTERNAL` 路线（`POLICY_SENSITIVE_EXTERNAL_PARSE`），外发前必过本地正则凭据预检。
  3. **最小白名单占位符往返**：`SENSITIVE` 外呼模型 `EXTRACT` 仅放行 6 个标准字段（`company.legal_name`、`company.ein`、`company.registration_number`、`company.formation_date`、`company.registration_country`、`company.registration_state`），值与证据仅以不透明占位符与随机别名出站；加密映射存于 Redis `apd:v1:mask:{call_id}`（TTL ≤ 600s，Fernet 认证加密），本地一次性取用即毁并校验源摘要与偏移。
  4. **禁止敏感外部盲评**：`SENSITIVE` 在任何模式下均严禁外部 LLM-as-a-Judge，即使脱敏后亦拒绝。
- **源码与提交依据**：`src/apd/policy/egress.py`、`src/apd/policy/masking.py`、`src/apd/policy/redaction.py`、`src/apd/parsing/redaction.py`、`src/apd/gateway/service.py`（提交 `cdf92f8`、`8166b1a`、`03894b3`）。

---

## DD-03：Canonical Company Profile 与四层写值防幻觉弃权

- **背景与取舍**：若直接「文档 → PDF 表单域编号」端到端生成，无法复用同一家公司的多份模板，且大模型极易将业务默认项、历史样例或本次动态保额混为一谈产生幻觉。
- **决策**：
  - 引入与模板解耦的 Canonical Company Profile 作为中间层：静态公司事实存不可变 `BASE` 版本，复用档案填表时仅在内存组装 `PROJECTION`，本次动态参数 `application.*` 与模板专属补抽仅存当次 `fill_tasks.task_context`。
  - 所有字段与回填结果严格区分 4 种 `value_source_tier`：`DOCUMENT_EXTRACTED`（有据实证或据证校正）、`RULE_DERIVED`（前提已确认的确定性规则推导，如经营年数与 Section 10 清单）、`TEMPLATE_DEFAULT`（仅显式调用 `apply-defaults` 派生且不覆盖实证/不填动态项）、`ABSTAIN_NULL`（缺依据或动态未提供时显式置 `null` 并写明原因）。
  - 特殊证件优先本地专用解码：护照走 ICAO 9303 TD3 MRZ（5 项校验位全验），驾照背面走 PDF417（AAMVA）并硬屏蔽退回地址；失败/超时降级本地 CPU OCR；街景与自拍仅归档不进抽取与模型。
- **源码与提交依据**：`src/apd/contracts/enums.py`、`src/apd/parsing/decoders.py`、`src/apd/parsing/classifier.py`、`src/apd/profiles/rules.py`、`src/apd/filling/service.py`（提交 `3a361de`、`33bc3f6`）。

---

## DD-04：可复算权威融合、分层单调校准与冲突双留痕

- **背景与取舍**：大模型自报置信度普遍过度自信且不可复现；跨文件存在大小写、地址变更或日期歧义时，直接覆盖会丢失审计依据。
- **决策**：
  - **模型自报分不参与**：按公式综合权威等级 `A`（IRS/章程 Level 1 = 1.00，州务卿/验证护照 Level 2 = 0.85，地址验证 Level 3 = 0.70，客户文本 Level 4 = 0.60）、OCR 质量 `Q`、定位分 `E`、软校验比例 `V`、独立支持数 `D` 与冲突惩罚 `I`。
  - **分层 PAVA 单调分箱校准**：按公司切分观测集，按「字段族 × 解析版本」做保序回归分箱校准（样本不足逐级回退全局/未校准），并产出 ECE、Brier 分数与直出覆盖率。
  - **冲突裁决与回退**：裁决输入限定为候选 ID 与依据，超时/拒答/越界时确定性回退最佳可写值，**即使裁决成功也保留全部 `conflicts[]` 候选与来源页片段**。主体归属优先 EIN 精确匹配，仅名称+州唯一命中标 `YELLOW` 提示人工复核。
  - **克制纠偏**：章程城市拼写笔误仅在 `IRS_CP575_EIN` 与 `ADDRESS_VERIFICATION` 同时印证时才归一，保留原文轨迹。
- **源码与提交依据**：`src/apd/profiles/scoring.py`、`src/apd/profiles/calibration.py`、`src/apd/profiles/extractor.py`（提交 `8166b1a`、`895514d`）。

---

## DD-05：原件坐标双向溯源与 AcroForm PDF 独立重开复检

- **背景与取舍**：填表软件最常见的隐性事故是 `/V` 已写入但阅读器外观流 `/AP` 缺失、中文字形丢失或文本框裁切，导致导出成品“看起来填好了，打印出来却是空白”。
- **决策**：
  - `ir.v1` 保存归一化左上原点坐标 `bbox=[x0,y0,x1,y1]` 与 `element_id`，前端 `Workbench` 将 PDF 左下原点域名框与服务端光栅 DPI 对齐（常规 150 DPI，≥150% 缩放/展开/全屏升至 300 DPI），联动证据卡片高亮并去重同块冗余摘录。
  - PDF 渲染引擎逐域测量边框、字号与换行，ASCII/英文域阻断静默丢字，CJK 域按字形检查；写入 `/V` 与 `/AP` 后**独立重新打开成品**核验值、字形覆盖与像素差异（`_PIXEL_DIFF_THRESHOLD = 10`）。自检失败域清空重绘，仍失败则置 `FAILED` 并阻断成品签发。
  - 合并逐域复验与优化无损水印页编码后，显著减少重复打开与渲染开销（提交 `4e2b059`）。
- **源码与提交依据**：`src/apd/pdf/engine.py`、`src/apd/pdf/preview.py`、`frontend/src/domain.ts`、`frontend/src/Paper.tsx`、`frontend/src/ReviewPanel.tsx`（提交 `3a361de`、`1dabe4d`、`895514d`、`4e2b059`）。

---

## DD-06：免下载逐页光栅水印预览、双轨审计与哈希链日志

- **背景与取舍**：在线复核需要清晰看图，但直接向浏览器下发原始 PDF 会绕开红警确认与下载审计；同时，`ADMIN` 角色虽管理模板和评测，不应具备读取客户原件的越权通道。
- **决策**：
  - **免下载服务端光栅预览**：`/fill-tasks/{id}/preview/pages/{p}` 与 `/documents/{id}/preview/pages/{p}` 在服务端零出境渲染单页 PNG/JPEG，图面烧录半透明水印（用户主体 + UTC 时间 + 资源 ID），响应强制 `Content-Disposition: inline`、`Cache-Control: no-store, max-age=0` 与 `X-Content-Type-Options: nosniff`。PDF 走 `pypdfium2`，图片走 Pillow，Office/TXT 走安全文本降级光栅渲染。
  - **RBAC 硬边界**：`ADMIN` 仅允许 `ORG` 级授权（`company_id=null`），访问预览与客户原件返回 `403 AUTH_FORBIDDEN`；撤销授权或登出即递增 `users.auth_version` 使全部旧 JWT 失效。
  - **双轨审计与哈希链**：轻量预览记 `PREVIEW_PAGE_VIEW`，正式下载签发短时票据（敏感 60s / 非敏感 300s）并记 `PDF_DOWNLOAD_EXPORT`（强传 `X-Has-Red-Alerts`）。`audit_logs` 在写入事务内获取 `pg_advisory_xact_lock("audit_logs:chain")`，串联 `prev_hash -> entry_hash`，确保只追加与防篡改。
- **源码与提交依据**：`src/apd/pdf/preview.py`、`src/apd/policy/rbac.py`、`src/apd/auth/tokens.py`、`src/apd/storage/repositories.py`（提交 `b1d1bca`、`99cb165`、`5df9993`）。

---

## DD-07：非敏感影子采样、强制质量门禁与去值 SFT 导出闭环

- **背景与取舍**：解析器与 Prompt/模型迭代缺乏量化回归基准，容易出现“修好一类文档却打崩另一类”；线上纠错若直接喂给模型微调，会引入未审噪音、跨公司泄密与留出集污染。
- **决策**：
  - **影子与诊断评测**：仅允许 `NON_SENSITIVE` 封包按批次哈希桶（`% 10_000`）受限窗口抽样，配每日样本/页数/费用上限与紧急退出开关；诊断指标支持硬例 CER/WER 与有序 HTML 树编辑距离 TEDS，但主门禁指标以冻结下游链的字段 F1 与填表准确率为准。
  - **三层评分与强制门禁**：`R`（规则 65%）+ `G`（黄金集 25%）+ `J`（Wave 3 非敏感独立盲评 10%）。Wave 1–2 默认 `REPORT_ONLY`，经服务端审批才可启 `ENFORCE`。裁决严格遵循 `FAIL > INSUFFICIENT > PASS`，越权外发、关键幻觉或动态项乱填直接 `FAIL` 并阻断切流。
  - **可回滚切流与去值回流**：切流审批绑定 `ENFORCE + PASS` 离线报告，先持久化 `CUTOVER_APPROVED` / `VERSION_ROLLED_BACK` 审计再切换版本；线上纠错须经独立复核员（禁自审）审批后，离线剥离 PII/凭据与原始客户值并排除 `HOLDOUT` 同源客户，才可导出 `rule_sets` 草稿、`GOLDEN` 草稿或预留的 SFT/LoRA JSONL（本期不训练、不自动部署）。
- **源码与提交依据**：`src/apd/shadow/sampling.py`、`src/apd/shadow/teds.py`、`src/apd/quality/gate.py`、`src/apd/quality/cutover.py`、`src/apd/feedback/sanitization.py`、`src/apd/feedback/service.py`（提交 `961bb69`、`a090f18`、`01c306a`、`b1d1bca`）。

---

## DD-08：简化 Outbox、租约代次与单机 CPU 防 OOM 许可

- **背景与取舍**：单机 CPU 部署内存受限，并发 OCR/PDF 渲染/BGE 极易触发 OOM；同时引入 Kafka 或独立 Outbox 进程会过度复杂化拓扑。
- **决策**：
  - **数据库 Outbox + 定时补投**：`tasks` 表 `QUEUED` 行即待投记录，状态与 `task_events` 同事务提交；API 内置 15s 后台扫描线程对到期行与过期租约做恢复补投，Redis 60s 去重键仅抑制重复投递而不参与原子领取。Worker 凭 `RUNNING + revision + lease_owner + lease_until` 条件更新，阻止迟到写入污染新代次。
  - **重计算许可锁**：两个 Celery Worker（`online` / `eval`）各自 `--concurrency=1 --prefetch-multiplier=1`，通过 PostgreSQL advisory lock 协调全机重计算默认并发 1（逐页归还）；高水位优先停影子与离线队列再返回 `503 SYS_OVERLOADED`。
  - **孤儿对象清理**：每日 UTC 02:00 持单实例锁分页对账 MinIO 版本与 DB 外键/JSONB 引用，仅清理超 24h 且无保留锁的临时版本。
- **源码与提交依据**：`src/apd/tasks/outbox.py`、`src/apd/runtime/api.py`、`src/apd/runtime/worker_online.py`、`src/apd/storage/db.py`、`compose.yaml`（提交 `6e70b2e`、`d6a0dac`）。
