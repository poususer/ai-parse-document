# CHG-20261212-001 实施契约

## 1. 冻结接口

业务以 [requirement.md](../../requirement.md) 叠加 [v1.1 变更单](../../requirement_delta_v1_1.md) 为准，ADR-01～07 不变。[架构](../../docs/design/1_系统与技术架构设计.md)定义进程和出站权限，[AI](../../docs/design/2_AI能力与编排设计.md)定义 IR、证据与评分，[数据](../../docs/design/3_数据模型与存储设计.md)定义表和状态机，[API](../../docs/design/4_API与通信契约设计.md)定义线协议。实施以这四份字典为准，不在各模块另起枚举。

### 1.1 Python 边界

根包 `src/apd/`。`contracts/` 只含类型、枚举、错误、纯校验与 Protocol，禁止依赖适配器。下表为逻辑签名，输入输出为具名、禁止未知字段的模型。耗时端口由 Worker 调用，外部资源通过注入的仓储和网关解析。`Ref` 只含不可变 ID、版本和摘要，禁止任意 URL、对象路径或可执行表达式。

| 端口 | 输入 → 输出 | 验收不变量 |
|---|---|---|
| `PackageExpander.expand` | `source_ref,kind,limits → list[ChildRef]` | `.eml/.msg` 与压缩包只留接口，上传拒绝 |
| `ParserAdapter.parse` | `ParseRequest → ParseIR` | 请求含 `doc_id,source_ref,pages,route,parser_version,deadline`，全输入重读授权。按 AI §2 十类路由，输出清洗后 `ir.v1`，完整页集合与失败页互斥，视觉佐证空内容页 |
| `ModelGateway.invoke` | `ModelRequest → ModelResult` | 用途、来源引用、Prompt 版本、模型别名、Schema、预算 → `call_id`、结构化候选、裁决与计量。敏感解析和外部 Judge 零外发，其他敏感外呼按 AI §3.1 脱敏，失效拒绝还原 |
| `ProfileService.materialize` | `ProfileRequest → BaseProfile` | 可选公司、批次、IR 集合、基版、规则、业务日 → `company_id,resolution,profile_version_id` 和静态 `field_path` 字段，含来源、确认、溯源及 `conflicts[]`。禁用 PDF 域名作业务键 |
| `TemplateRegistry.inspect` | `TemplateSource → TemplateSchema` | 读空白模板域树及所有 Widget，返回 `field_id,ft,tu,page,rect,widgets`，无域只登记坐标模式 |
| `TemplateRegistry.resolve` | `TemplateSchema,BaseProfile,TaskContext,RuleSnapshot,as_of_date,defaults_applied → FillPlan` | 已发布版按语义与映射生成投影，任务参数及 IR 补抽只取本次上下文，默认关闭。逐域含 `inputs,value_source_tier,output_value,reason,confidence_score,alert_level,conflicts` |
| `PdfEngine.render` | `TemplateSource,FillPlan → RenderResult` | 逐域结果、`render_check`、可选 PDF 字节。独立渲染复检失败无可发布 PDF |
| `EvaluationService.verify` | `FillPlan,RenderResult,TaskContext,IRRefs → TaskQuality` | 每次 `FILL` 同步本地确定性校验，输出 `task_trust_score,has_red_alerts,checks` 和逐域红黄绿，合并至最终报告，无黄金答案或模型依赖 |
| `EvaluationService.run` | `EvalRequest → EvalReport` | 冻结数据集、引擎或版本矩阵、基线和预算 → 计数、适用性、分数、成本与 `gate_status`，不改业务档案 |

### 1.2 存储与通信

- 仓储接口 `TaskStore` 提供 `enqueue/claim/renew/commit/replay`，`ObjectStore` 提供 `put_verified/open_version/delete_unreferenced`。业务事务写状态及事件，Redis 只投任务 ID 与通知序号。单机 8 个常驻服务主进程，重计算并发默认 1。
- PostgreSQL 最终 36 表。只存静态 `BASE`，清单 `company_profile_versions.document_refs`，逐域有序输入 `fill_field_results.provenance.inputs`。`fill_tasks.base_profile_version_id` 指向基础档案，`task_context` 隔离动态和专属值。`PROJECTION` 不落版本行，重复填表不得倍增档案。
- `/api/v1` 以方法和路径为键，Wave 2 共 57 条，Wave 3 加 `GET /eval/llm-dashboard` 至 58 条。增量为 `POST /batches`、`POST /batches/{batch_id}/resolve-company`、`POST /fill-tasks/{task_id}/apply-defaults`。错误码 35 个，排序白名单 18 组。角色仅 `OPERATOR/REVIEWER/ADMIN`。档案和模板四处 `If-Match`，归属另验 `binding_revision`。
- `tasks.kind` 仅 `PARSE/TEMPLATE_IMPORT/FILL/PARSER_EVAL/LLM_EVAL`。`QUEUED → RUNNING → SUCCEEDED/PARTIAL_SUCCESS/FAILED/CANCELLED`，允许排队取消、运行重试回队。各阶段和五种字段确认状态按数据 §4。`run_id` 即 `task_id`。
- 仅 `stage_changed/doc_parsed/field_extracted/pdf_ready/eval_progress/error`。按 `(task_id,id)` 去重，`Last-Event-ID` 续传，过期 410 取快照，短轮询兜底。事件及错误不得携原值。
- Wave 1～2 `REPORT_ONLY` 只报告不阻断，Wave 3 才允许经批准的 `ENFORCE` 拦截切流。各波次测试、授权、密级、凭据及渲染安全检查始终强制。

## 2. 文件域与任务 DAG

编码主力为 `gemini-4-hydrogen`，按依赖施工。表中模块名 `x/` 同时独占 `src/apd/x/**` 与 `tests/x/**`，根路径以 `./` 标出。每波先由 `0` 号任务一次性冻结本波公共类型、依赖、迁移和测试夹具接口。其余任务只用公共接口，自建域内测试，不修改公共文件。聚合任务独占挂载和集成测试，发现域内缺陷退回原任务修正。同一文件跨波次只在上波验收后移交。

实施期间 `requirement.md`、`requirement_delta_v1_1.md`、四份设计、本契约与 `docs/` 下所有样例只读。工作区基线为 12 个样例（5 PDF、2 TXT、2 PNG、3 JPG），连同两份需求共 14 个受保护原件。禁止将真实客户资料、输出 PDF、调用正文、`.env` 或凭据纳入版本、CI 日志和制品。测试仅读指定空白模板，其余用合成数据。未列路径不归并行任务写入。

```mermaid
flowchart LR
  W10 --> W11 & W12 & W13 & W14
  W11 & W12 & W13 & W14 --> W15
  W15 --> W20
  W20 --> W21 & W22 & W23 & W24 & W25
  W21 & W22 & W23 & W24 & W25 --> W26
  W26 --> W30
  W30 --> W31 & W32 & W33 & W34
  W31 & W32 & W33 & W34 --> W35
```

### Wave 1 · 本地真实 PDF 闭环和 CI

| 任务 | 依赖 | 独占文件域 | 验收产物 |
|---|---|---|---|
| W10 工程与契约 | 无 | `contracts/`、`./src/apd/__init__.py`、`./pyproject.toml`、`./requirements.lock`、`./.gitignore`、`./tests/conftest.py` | Python 3.12、锁定依赖、构建/类型/Lint/pytest 配置，冻结 §1 类型和合成夹具 |
| W11 原生解析 | W10 | `parsing/` | 真实 TXT 与文本 PDF、十类路由、视觉跳过、正则清洗事件、逐页 `ir.v1` 及坏页测试，敏感输入限本地 |
| W12 档案与规则 | W10 | `profiles/` | 归属匹配、静动态隔离、规范化、证据、Level 1～4 先验与裁决回退、按业务日推导，输出静态 `BASE` |
| W13 模板与渲染 | W10 | `templates/`、`pdf/` | 实际域树、语义对齐、拼接和选项映射、低分冲突直出、默认关闭及显式重绘，独立复检无域与不可见文字 |
| W14 安全及评测基线 | W10 | `policy/`、`evaluation/` | 三角色与出站拒绝、占位符往返、实时确定性质检与信任分、双评测计数器及只报告模式，禁真实外呼 |
| W15 冒烟与 CI | W11、W12、W13、W14 | `./tests/smoke/`、`./.github/workflows/ci.yml` | 串起真实端口，完成 §3 的 166 域单测与全套 CI，不能用 Mock 替代解析、映射或渲染 |

### Wave 2 · 服务闭环和双评测

| 任务 | 依赖 | 独占文件域 | 验收产物 |
|---|---|---|---|
| W20 基础设施 | W15 | `contracts/`、`storage/`、`./migrations/`、`./alembic.ini`、`./compose.yaml`、`./Dockerfile`、`./.env.example`、`./pyproject.toml`、`./requirements.lock`、`./tests/conftest.py` | 36 表迁移、pgvector、MinIO、Redis、仓储与事务，预置 8 服务入口和资源限额 |
| W21 身份与任务 | W20 | `auth/`、`tasks/`、`maintenance/` | API §2、§6 共 11 路由，JWT 撤权、审计、幂等、租约、补投、SSE、清理与背压 |
| W22 上传与解析 | W20 | `ingest/`、`parsing/`、`parser_proxy/` | API §3 共 11 路由，可选公司、改绑合并、分片封包、混合页 OCR、Office、MRZ/PDF417 与降级、外部适配及敏感硬拒绝 |
| W23 模型与融合 | W20 | `gateway/`、`policy/`、`knowledge/`、`profiles/` | 脱敏网关、Prompt、抽取校准、自动归属、大模型冲突裁决与明细、专属补抽、辅助检索及纠错重算 |
| W24 模板与填表 | W20 | `templates/`、`pdf/`、`filling/` | API §4 共 19 路由，建档复用、映射发布、纠错、默认重渲染、实时质检、局部失败、CJK 复检及红警下载 |
| W25 双评测 | W20 | `evaluation/` | API §5 除看板共 16 路由，人工标准 PDF 配对基准、在线规则评分、离线黄金回归与报告 |
| W26 联调 | W21～W25 | `runtime/`、`./tests/integration/`、`./.github/workflows/ci.yml` | 挂载 API、Worker、定时器和出口，真实三存储联调、57 路由契约比对、故障恢复与报告 CI |

### Wave 3 · 审核回流与质量控制

| 任务 | 依赖 | 独占文件域 | 验收产物 |
|---|---|---|---|
| W30 高阶契约 | W26 | `contracts/`、`./pyproject.toml`、`./requirements.lock`、`./tests/conftest.py` | 冻结影子窗口、Rubric、回流审批、报告维度和切流策略接口 |
| W31 影子与版面 | W30 | `shadow/` | 非敏感采样、TEDS、IoU、阅读顺序与配对区间，失败样本计入分母 |
| W32 盲评与门禁 | W30 | `quality/` | 仅 `NON_SENSITIVE` 可用外部 LLM-as-a-Judge，回归门禁、审批与回滚，线上抽检不递归 |
| W33 看板查询 | W30 | `dashboard/` | 第 58 条路由，按用途、模式、版本、覆盖策略分组，授权和分页排序 |
| W34 离线回流 | W30 | `feedback/` | `python -m apd.feedback review` 与 `python -m apd.feedback export`，独立审核后离线生成去值规则及复标黄金集草稿，幂等。预留高分与纠错 SFT/LoRA JSONL 结构 |
| W35 集成验收 | W31～W34 | `runtime/`、`./tests/integration/`、`./.github/workflows/ci.yml` | 注入高阶实现，核对 58 路由、强制门禁与回滚、回流审计，重跑前两波 |

## 3. 验收命令与断言

以下为各波次需交付并运行的命令。项目根目录、已激活 Python 3.12 虚拟环境，CI 预装 Gitleaks。每条命令独立检查退出码。仅评测质量结论按波次处理。

### Wave 1 起每次执行

```powershell
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
python -m pytest -q tests/smoke/test_customs_bond_166.py
python -m pytest -q
python -m mypy src
python -m ruff check src tests
python -m build --no-isolation
gitleaks dir . --redact --no-banner
```

1. `tests/smoke/test_customs_bond_166.py` 只读 `docs/Customs_Bond_Client_Application_Fillable空白表格.pdf`。CI 从受控只读夹具通过 `APD_BLANK_PDF` 指定同一文件，SHA-256 必须为 `6ea7c967fe7a1ce708d9ab653605d1482e5ed172b9dc49cc04839f7d3a4f0298`。缺件、摘要变化、跳过或零收集均失败。禁止打包整个 `docs/`。
2. 域树和 Widget 双查，断言 11 页、166 个不同 `/Tx`、166 个非空 `/TU`、166 个有效 Widget，a–j 分组计数 `[12,25,20,29,14,14,11,18,9,14]`。同时含拉丁字母与汉字的标签实测 132 个，另 34 个无汉字。完整保存提示、页与正面积框。
3. 测试临时生成含虚构公司名与成立日期的文本型 PDF，真实解析至 `ir.v1`，按出处建档。用 `/TU` 语义定位公司名、成立日期、经营年数和缺证动态项，冻结业务日并断言周年前后的推导。首填无默认，确认重绘才写一个适用默认项。验证四层来源、实证定位、基版无动态或默认、缺证动态为空且有原因。变换域名后同语义仍命中，禁硬编码域编号。
4. 实际输出至测试临时目录，重开验证 11 页、166 行结果、目标 `/V` 与预期完全一致、非空 Widget 有 `/AP`，独立渲染对比填入区域像素与空白基准，检查字形和裁切。故障用例验证必填缺失为 `PARTIAL_SUCCESS`、复检失败不发布。前后源文件哈希相同。
5. CI 在提交和 PR 上运行上述命令。仅为受信任作业挂载空白夹具，禁止依赖客户包、生产密钥或真实外网调用。明确断言冒烟通过数大于零且无跳过，检查质量报告可生成。禁止吞掉业务测试、类型、构建、Lint 或安全检查失败。
6. 合成夹具覆盖十类路由、视觉佐证零 OCR、清洗后 IR 无凭据且事件无原值、地址分槽、日期歧义和错字归一。断言低分与裁决回退仍写 `/V`，报告含全部候选、理由、`confidence_score` 与 `alert_level`，过期证照触发 `RED`，零模型调用也有可复算 `task_trust_score`。

### Wave 2 起追加

```powershell
docker compose config --quiet
docker compose up -d --wait postgres minio redis
python -m alembic upgrade head
docker compose up -d --build --wait
python -m pytest -q tests/integration -m wave2
```

服务相关测试用独立测试库和对象前缀，Wave 2 起全量 `pytest` 前先执行服务准备。验证真实存储、重复封包单次派发效果、断 Redis 后补投、迟到结果拒绝、孤儿清理不误删、重计算互斥。核对 36 表、57 路由、35 错误码、17 个分页白名单和 6 事件，断线重放 `pdf_ready`，游标过期恢复。断言跨公司拒绝、敏感解析与外部 Judge 调用数为零、模型载荷无原值、映射过期不还原、四处 `If-Match` 冲突、重复填表不新增档案。

- CR-01 验证省略公司、EIN 优先、无 EIN 名称与州命中报黄、并发新建去重、改绑合并验权及旧下载失效。同批次第二任务不继承动态项，专属字段从 IR 补抽且不扩档案。
- CR-02/04 验证模型裁决成功与失败都有明细，黄红警可写值直出，报告、签发、`pdf_ready` 的 `has_red_alerts=true` 与文件流头一致。显式套用幂等派生新任务，重验质检和渲染，旧 PDF 摘要不变。
- CR-03 验证两类证件真实解码、失败自动降级 OCR、单页失败整包继续、两路均禁抽背面退回地址，凭据不进出站载荷、报告和 PDF。
- CR-05 用非敏感合成集走实际适配器与隔离测试端点，按人工标准 PDF 对比固定链路字段 F1 和填表准确率，核对失败分母、弃权、费用与 `REPORT_ONLY`，单列未接真实供应商的验证范围。

### Wave 3 追加

```powershell
python -m pytest -q tests/integration -m wave3
python -m pytest -q
```

核对 58 路由、18 个分页白名单，复验 Wave 2 的 57 条子集。断言未审、自审或驳回零回流，批准后各生成一份规则与黄金集草稿且无线上自动发布。验证脱敏训练划分高分与纠错样本 JSONL 结构，排除同源留出数据，不训练或部署。仅难图测 CER/TEDS，无标签影子准确率为空，敏感外部 Judge 零调用且盲评不递归。样本不足、门禁失败、审批缺失均无法在强制模式切流，历史批准版本可回滚。
