# AI Parse Document（溯页）· 架构索引

单组织内网部署的模块化单体：围绕 **Canonical Company Profile** 解耦「多源文档解析 → 权威档案融合 → AcroForm PDF 回填与像素复检 → 双轨评测与去值回流」。

## 1. 目录地图

- `src/apd/contracts/` — 领域模型、75 条 `/api/v1` 路由（Wave 2 子集 57）、22 张排序白名单、枚举、错误码与端口协议。
- `src/apd/policy/` — 3 角色 RBAC（`OPERATOR`/`REVIEWER`/`ADMIN`）、零出站硬拦截、PII 占位符加密往返与凭据正则清洗。
- `src/apd/parsing/` — `ParserAdapter` 双轨解析、10 类预分流、TD3 护照 MRZ / PDF417 AAMVA 解码降级与 `ir.v1` 输出。
- `src/apd/ingest/` · `src/apd/parser_proxy/` — 分片上传、SHA-256 封包、出站解析代理（默认限 1 在途、熔断与本地回落）。
- `src/apd/gateway/` — `ModelGateway` 脱敏投影、Prompt 注册表、Strict JSON Schema 校验与 `model_calls` 计量留痕。
- `src/apd/profiles/` — EIN/名称+州主体归属、权威等级融合、可复算置信度与分层单调校准、冲突裁决、确定性规则推导与原地纠错。
- `src/apd/templates/` · `src/apd/filling/` · `src/apd/pdf/` — AcroForm 蓝图导入、四层合并、PyMuPDF 回填与 `/AP` 像素自检、光栅水印预览。
- `src/apd/tasks/` · `src/apd/maintenance/` · `src/apd/auth/` — 简化 Outbox、租约代次、SSE 断点续传、孤儿对象清理、JWT+CSRF 与幂等键。
- `src/apd/evaluation/` · `src/apd/shadow/` · `src/apd/quality/` · `src/apd/dashboard/` · `src/apd/feedback/` — 基准/影子对比、TEDS/CER、盲评与 `ENFORCE` 门禁、切流/回滚、去值 SFT JSONL 导出。
- `src/apd/knowledge/` — 非敏感 `RULE`/`MAPPING` 辅助知识（pgvector 稠密 + JSONB 稀疏混合检索，禁用案件切片向量化）。
- `src/apd/storage/` · `src/apd/runtime/` — SQLAlchemy 2 仓储（36 表）、HMAC/Fernet 加解密、API 与 `worker_online`/`worker_eval` 装配。
- `frontend/` — React 19 + TS + Vite 8 单页应用（7 视图），`frontend/serve.py` 同源挂载静态包与 FastAPI，`frontend/e2e/` 含 4 条 Playwright 剧本。
- `migrations/` — Alembic 单一初始迁移 `0001_initial_36_tables_and_pgvector.py`（36 张物理表 + `pgvector`）。

## 2. 设计契约索引

- [1_系统与技术架构设计.md](design/1_系统与技术架构设计.md) — 部署分区、信任边界、8 服务 Compose 拓扑与单机防 OOM。
- [2_AI能力与编排设计.md](design/2_AI能力与编排设计.md) — `ir.v1` 契约、白名单脱敏、四层写值、实时质检与三层评分公式。
- [3_数据模型与存储设计.md](design/3_数据模型与存储设计.md) — 36 表字典、不可变版本、统一状态机、对象键与 Redis TTL。
- [4_API与通信契约设计.md](design/4_API与通信契约设计.md) — 75 条 `/api/v1` 端点、RBAC 矩阵、SSE 帧协议与错误码。
- [design-frontend.md](design-frontend.md) — 溯页纸面材质、色板字体、动效与 `frontend/src/ui.tsx` 组件锚点。
- [DESIGN-DECISIONS.md](DESIGN-DECISIONS.md) — 关键架构取舍、约束与真实源码/提交依据。

## 3. 核心不变量

1. **零敏感外泄**：`SENSITIVE` 封包不可降级，解析严禁外联；外呼模型仅放行 6 个标准字段白名单占位符（Redis 最多 10 分钟加密映射，取用即毁）；`SENSITIVE` 任何模式下严禁外部 LLM-as-a-Judge。
2. **数据与权限隔离**：`ADMIN` 仅限组织级（`company_id=null`）且无原件/业务页图读取权；预览（`PREVIEW_PAGE_VIEW`）与下载（`PDF_DOWNLOAD_EXPORT`）分轨审计；`audit_logs` 以 `pg_advisory_xact_lock` 串行串联哈希链。
3. **值来源与版本不可变**：档案 `BASE` 版本与模板已发布版本不可变；写值严分 `DOCUMENT_EXTRACTED` / `RULE_DERIVED` / `TEMPLATE_DEFAULT` / `ABSTAIN_NULL`；合规默认仅显式 `apply-defaults` 派生，绝不覆盖实证或补填动态项。
4. **可信输出与门禁**：模型自报分不参与置信度；PDF 必须独立重开校验 `/V`、`/AP`、字形与像素差异；门禁裁决严格按 `FAIL > INSUFFICIENT > PASS`，未获批不得切入 `ENFORCE`。
5. **崩溃一致性**：任务与事件同事务提交 PostgreSQL（唯一事实源）；Redis 仅作 Broker/缓存/PubSub/短时映射，失效可回库补投，租约与代次阻止迟到写入；全机重计算默认并发 1。

## 4. 启动与验证命令

```bash
# 1) 启动三存储并迁移（本地开发端口：PG 15432 / Redis 16379 / MinIO 19000）
docker compose up -d --wait postgres minio redis
python -m alembic upgrade head

# 2) 构建前端并启动一体化站点（或 docker compose up -d --build 起全部 8 服务）
cd frontend && npm ci && npm run build && cd ..
uvicorn frontend.serve:app --host 127.0.0.1 --port 8000 --no-access-log

# 3) 启动在线与评测 Celery Worker（独立队列、单执行槽防 OOM）
celery -A apd.runtime.worker_online:celery_app worker --queues=online --concurrency=1 --prefetch-multiplier=1
celery -A apd.runtime.worker_eval:celery_app worker --queues=eval --concurrency=1 --prefetch-multiplier=1

# 4) 静态检查、测试与密钥扫描
python -m mypy src
python -m ruff check src tests
python -m pytest -q
cd frontend && npx tsc --noEmit && npm test && npm run build && cd ..
gitleaks detect --source . --exit-code 1
```
