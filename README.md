# AI Parse Document（溯页）

> 面向企业级多源文档解析、权威档案融合、AcroForm PDF 自动化填表与可溯源人工复核的全栈工作台系统。

**AI Parse Document（溯页）** 通过引入与模板解耦的 **Canonical Company Profile（标准企业档案）**，将异构单证解析（IRS 税号函、公司章程、良好存续证明、地址验证单、护照/驾照等）与可复用 PDF 表单填报彻底解耦，内置 **双密级零出站硬拦截、四层写值来源防幻觉弃权、原件坐标双向溯源、免下载水印预览与离线双评测门禁**。

- **开源协议**：MIT + NO CLAUDE License ([MITNC-1.0](./LICENSE))
- **架构索引**：[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)（≤80 行目录与核心不变量）
- **决策记录**：[docs/DESIGN-DECISIONS.md](./docs/DESIGN-DECISIONS.md)（8 项硬核架构取舍与源码依据）
- **详细设计**：[系统架构](./docs/design/1_系统与技术架构设计.md) · [AI 编排](./docs/design/2_AI能力与编排设计.md) · [数据模型 (36 表)](./docs/design/3_数据模型与存储设计.md) · [API 契约 (75 路由)](./docs/design/4_API与通信契约设计.md) · [前端设计](./docs/design-frontend.md)

---

## 核心能力

| 模块 | 能力摘要 |
|---|---|
| **多源收件与双轨解析** | 分片上传（SHA-256 校验、断点续传、封包冻结）→ 本地 10 类预分流 → 护照 ICAO 9303 MRZ 与驾照 PDF417 AAMVA 专用解码（失败自动降级 CPU OCR，屏蔽背面退回地址）→ 视觉佐证仅归档 → 本地正则凭据清洗后输出 `ir.v1` |
| **权威档案融合与防幻觉** | EIN 精确优先、归一化名称+州次之自动归属；按权威等级/定位/校验/冲突惩罚可复算置信度（模型自报分不参与），支持分层单调分箱校准；严格区分 `DOCUMENT_EXTRACTED` / `RULE_DERIVED` / `TEMPLATE_DEFAULT` / `ABSTAIN_NULL` 四层值来源，动态项与缺依据项显式弃权 |
| **模板蓝图与 PDF 引擎** | 导入空白 AcroForm PDF 自动解析表单域树、`/TU` 与语义映射；支持复合拼接、必填校验与显式 `apply-defaults` 合规默认；回填 `/V` 与 `/AP` 后独立重开核验字形覆盖、裁切与像素差异，失败阻断签发 |
| **溯页智能复核工作台** | 左侧高清可缩放（150/300 DPI）服务端光栅水印稿面与右侧字段复核卡双向联动，支持默认聚焦需核对项、同块证据去重、原件双侧高亮溯源、原地纠错/缺失补录生成新版档案重填 |
| **安全隔离与双轨审计** | `SENSITIVE` 封包零外部解析、模型外呼仅放行 6 字段白名单占位符（Redis Fernet 加密映射 ≤10min 取用即毁）、严禁敏感外部 LLM-as-a-Judge；3 角色 RBAC（`ADMIN` 仅组织级且无客户原件读取权）；预览（`PREVIEW_PAGE_VIEW`）与下载（`PDF_DOWNLOAD_EXPORT`）分轨审计 + `audit_logs` 哈希链防篡改 |
| **双评测门禁与去值回流** | 解析器 Benchmark / 非敏感批次哈希影子采样（含 CER/WER 与 TEDS）；LLM 离线回归三层评分（规则 65% + 黄金集 25% + 非敏感盲评 10%）与 `FAIL > INSUFFICIENT > PASS` 强制门禁、可回滚切流；独立复核员审批后的去值规则/黄金集草稿与 SFT/LoRA JSONL 导出预留 |

---

## 系统架构

```mermaid
flowchart TB
  subgraph Client["浏览器工作台 · React 19 + Vite 8"]
    UI["溯页 SPA（智能填表 / 收件档案 / 任务中心 / 模板 / 评测 / 数据集 / 审计）"]
  end
  subgraph API["API 接入层 · 同源托管"]
    SRV["FastAPI · 75 条 /api/v1 路由 · RBAC · SSE 断点续传 · 15s Outbox 补投"]
  end
  subgraph Workers["单机 CPU Workers（默认并发 1）"]
    WO["worker-online（PARSE / TEMPLATE_IMPORT / FILL）"]
    WE["worker-eval（BENCHMARK / SHADOW / LLM_EVAL）"]
  end
  subgraph Egress["受控出站代理（独立凭据 · 限 1 在途）"]
    PP["parser-proxy（仅非敏感 + 凭据预检）"]
    MG["model-gateway（白名单占位符脱敏往返）"]
  end
  subgraph Core["领域引擎"]
    PA["ParserAdapter（ir.v1 / 10 类分流 / MRZ & PDF417）"]
    PF["Profile 融合 / 校准 / 确定性规则推导"]
    PDF["AcroForm 回填 / 像素复检 / 光栅水印预览"]
    EV["影子采样 / TEDS & CER / 盲评门禁 / 去值回流"]
  end
  subgraph Storage["三存储基础层"]
    PG[("PostgreSQL 16 + JSONB + pgvector\n36 表 / 审计哈希链 / Advisory Lock")]
    MO[("MinIO\n原件 / IR / PDF / 报告 / 轨迹")]
    RD[("Redis 7\nBroker / 缓存 / PubSub / 短时脱敏映射")]
  end

  UI -->|HTTPS / JWT + CSRF| SRV
  SRV --> PG
  SRV --> MO
  SRV --> RD
  RD --> WO
  RD --> WE
  WO --> PA & PF & PDF
  WE --> EV
  PA -->|NON_SENSITIVE| PP
  PF & EV --> MG
  WO & WE --> PG & MO
```

---

## 2 分钟手工演示包（安全合成 · 零真实 PII）

仓库内置一套完全虚构脱敏的手工端到端测试包 [`docs/manual-test-pack/`](./docs/manual-test-pack/)（虚构企业 **Pacific Crest Outdoor Gear LLC**，俄勒冈州，EIN `85-4193620`），无需准备任何真实公司材料即可点通全链路：

- **`01_template/Enterprise_KYB_Bond_Application_Blank.pdf`** — 2 页、28 个 AcroForm 表单域的中英双语空白申请表模板。
- **`02_company_docs/`** — 5 份仿真 PDF 原件（IRS CP 575 A、俄勒冈州公司章程、良好存续证明、USPS 地址验证单、联系人与授权签字确认函）。
- **刻意设计的 3 处复核演练点**：
  1. 公司名称大小写跨文件冲突（`PACIFIC CREST OUTDOOR GEAR LLC` vs `Pacific Crest Outdoor Gear LLC`）→ 双侧原件高亮溯源与修改档案；
  2. 门牌单元冲突（`SUITE 200` vs `SUITE 210`）→ 按最新 USPS 验证单生成新版档案；
  3. 必填缺失项 `company.business_activity`（正文存在但不走自动抽取）→ 触发红警，演练「补录档案 → 用新版档案重填 → 签发导出」。

完整图文步骤见 **[`docs/manual-test-pack/README_手工点通指引.md`](./docs/manual-test-pack/README_手工点通指引.md)**。

---

## 快速开始

### 环境要求

- Python **3.12**（依赖见 `pyproject.toml` / `requirements.lock`）
- Node.js **22+** 与 npm
- Docker & Docker Compose（用于 PostgreSQL `pgvector`、Redis 7、MinIO）

### 方式一：本地开发一键联调

```bash
# 1. 准备环境变量并填入必填密钥/口令（默认绑定 127.0.0.1，防未配置口令启动）
cp .env.example .env
# 在 .env 中填入：POSTGRES_PASSWORD、MINIO_ROOT_USER/PASSWORD、APD_DATABASE_URL、
# APD_MINIO_ACCESS_KEY/SECRET_KEY，以及 >=32 字符的 APD_JWT_SECRET / APD_HMAC_KEY / APD_ENCRYPTION_KEY；
# 注意 APD_ALLOWED_ORIGINS 须写成 JSON 数组（如 ["http://127.0.0.1:8000"]）；
# 若仅本地开发体验种子账号，另设 APD_SEED_DEV_ACCOUNTS=true 并填写 APD_DEV_DEFAULT_PASSWORD。

# 2. 启动基础三存储（PG:15432 / Redis:16379 / MinIO:19000）并执行 36 表迁移
docker compose up -d --wait postgres minio redis
python -m alembic upgrade head

# 3. 安装后端并构建前端生产包
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
cd frontend && npm ci && npm run build && cd ..

# 4. 启动一体化站点（同源托管 React SPA 与 /api/v1 接口）
uvicorn frontend.serve:app --host 127.0.0.1 --port 8000 --no-access-log
```

另开两个终端启动独立队列的 Celery Worker（`online` 与 `eval` 各单执行槽）：

```bash
celery -A apd.runtime.worker_online:celery_app worker --queues=online --concurrency=1 --prefetch-multiplier=1
celery -A apd.runtime.worker_eval:celery_app worker --queues=eval --concurrency=1 --prefetch-multiplier=1
```

打开 `http://127.0.0.1:8000` 即可登录体验（本地开发在 `.env` 显式开启 `APD_SEED_DEV_ACCOUNTS=true` 并设置 `APD_DEV_DEFAULT_PASSWORD` 后会自动初始化 `.env.example` 中列出的开发演示账号；生产环境务必保持 `false`）。随后按 [手工点通指引](./docs/manual-test-pack/README_手工点通指引.md) 上传 `docs/manual-test-pack/` 中的文件即可完成全流程验收。

### 方式二：Docker Compose 全栈启动（8 服务）

```bash
docker compose up -d --build --wait
# API 健康检查: http://127.0.0.1:18100/healthz
# OpenAPI 文档: http://127.0.0.1:18100/openapi.json
```

---

## 技术栈

- **后端**：Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2 · Alembic · PostgreSQL 16 (`pgvector`) · Redis 7 · Celery 5 · MinIO · PyMuPDF · pypdf · pypdfium2 · pdfplumber · Pillow · PyJWT · pwdlib
- **前端**：React 19 · TypeScript · Vite 8 · Motion · Lucide Icons（静态产物由 `frontend/serve.py` 同源挂载）
- **质量与安全**：`pytest`（单测 + 三库集成 + 166 域真实表单冒烟）· `mypy --strict` · `ruff` · `node --test` · `gitleaks` · Playwright 端到端回归（`frontend/e2e/`）

## 验证命令

```bash
# 后端类型检查、代码规范与测试
python -m mypy src
python -m ruff check src tests
python -m pytest -q

# 前端类型检查、单测与生产构建
cd frontend && npx tsc --noEmit && npm test && npm run build && cd ..

# 密钥扫描
gitleaks detect --source . --exit-code 1
```

## 开源协议

本项目采用 **MIT + NO CLAUDE License (MITNC-1.0)** 协议发布，详情见 [LICENSE](./LICENSE)。
