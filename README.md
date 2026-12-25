# AI Parse Document（溯页）

面向企业级多源文档解析、权威档案融合、AcroForm PDF 自动化填表与可溯源人工复核的全栈工作台系统。

## 核心能力

- **收件与多源解析**：支持批量上传企业注册、税号、地址、联系人等 PDF/Office/图片原件，自动分类、密级隔离与本地解析封存。
- **档案融合与版本化**：按权威来源分级抽取并融合企业档案，自动标记跨文件冲突与必填缺失，支持业务员在工作台原地纠错/补录并生成新版档案重填。
- **可填写 PDF 模板蓝图**：导入空白 AcroForm PDF 自动解析表单域与语义映射，支持必填项、复合规则与默认合规项配置及版本发布。
- **溯页智能复核工作台**：左侧高清可缩放（240/300 DPI）PDF 稿面与右侧字段复核卡双向联动，带证据连线、同块去重、原件双侧高亮溯源与免下载在线水印预览。
- **合规审计与评测门禁**：内置组织/公司级 RBAC、预览与签发下载分轨审计、独立复核队列以及离线评测数据集冻结门禁。

## 技术栈

- **后端**：Python 3.12 · FastAPI · SQLAlchemy 2 · Alembic · PostgreSQL (`pgvector`) · Redis · Celery · MinIO · PyMuPDF / pypdf / Pillow
- **前端**：React 19 · TypeScript · Vite 8（生产构建静态产物与 FastAPI 同源挂载于 `frontend/serve.py`）
- **质量保障**：`pytest`（单测 + 三库集成 + 166 域冒烟）、`mypy --strict`、`ruff`、`gitleaks`、Playwright 浏览器端到端回归（`frontend/e2e/`）

## 快速开始

1. 复制 `.env.example` 为 `.env` 并按需配置本地连接参数。
2. 启动基础存储服务（PostgreSQL、Redis、MinIO）并执行数据库迁移：
   ```bash
   docker compose up -d --wait postgres minio redis
   python -m alembic upgrade head
   ```
3. 构建前端并启动一体化服务（或使用 `docker compose up -d --build`）：
   ```bash
   cd frontend && npm ci && npm run build && cd ..
   uvicorn frontend.serve:app --host 127.0.0.1 --port 8000
   ```
4. 启动在线与评测 Celery Worker：
   ```bash
   celery -A apd.runtime.worker_online:celery_app worker --queues=online --concurrency=1
   celery -A apd.runtime.worker_eval:celery_app worker --queues=eval --concurrency=1
   ```

## 验证命令

```bash
# 后端静态检查与测试
python -m mypy src
python -m ruff check src tests
python -m pytest -q

# 前端类型检查、单测与构建
cd frontend && npx tsc --noEmit && npm test && npm run build
```

## 开源协议

本项目采用 **MIT + NO CLAUDE License (MITNC-1.0)** 协议发布，详情见 [LICENSE](./LICENSE)。
