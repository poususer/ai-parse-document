# Portside 智能填表工作台

`public/` 包含浏览器端代码和本地图形，直接使用 `/api/v1`。`serve.py` 负责把静态目录挂到现有 FastAPI 应用，无需 Node 构建或第三方前端资源。`file://` 无法提供登录和业务接口。

## 启动

前端依赖包含 `apd.runtime.api.create_api_app` 的后端，本次联调使用 `feat/wave3-quality` 的 `b1d1bca`。仅有 `web/` 与设计文档的检出目录无法独立提供后端。

1. 按后端项目说明准备 Python 环境、数据库迁移、Redis、支持版本控制的对象存储以及 online / eval 两个任务进程。API 与任务进程需共用数据库、对象存储及加密配置。
2. 在后端根目录激活后端环境，确保能导入 `apd`。将 `$web` 设为本目录的绝对路径，在 PowerShell 中运行以下命令。

```powershell
$web = (Resolve-Path 'C:\agent_project\ai-parse-document\web').Path
python -B -m uvicorn serve:create_app --factory --app-dir $web --host 127.0.0.1 --port 8000 --no-access-log
```

3. 打开 `http://127.0.0.1:8000/`。入口重定向至 `/api/v1/auth/portside/`，以匹配后端 CSRF Cookie 的路径。如果由反向代理托管，静态目录与 API 应使用同一来源，保留末尾斜杠并配置后端允许的来源。正式环境使用 HTTPS 和安全 Cookie。仅在隔离的回环 HTTP 环境可设置 `APD_COOKIE_SECURE=false`。

访问凭据驻留于页面内存，刷新依赖后端会话。下载票据含短时签名，代理和访问日志应移除查询字符串。页面不会替代后端权限、版本检查或审计。

## 操作范围

- 管理员导入表单、核对映射、发布版本。模板标识不含空格。合规默认规则需先在草稿中启用，操作员仍需针对单次任务明确确认，随后生成独立任务。
- 操作员创建公司或选择自动归属，上传并封存资料，再从批次或 BASE 版本发起填表。上传按后端默认的 8 MiB 分片计算清单。任务详情轮询状态，页图和正式文件分别调用预览与签发接口。
- 批次列表显示本次登录访问过的批次。可按编号打开其他已授权批次。复核入口提供可访问档案和按编号核对的批次、样本。授权管理通过用户编号与授权回执操作。当前接口未提供全局批次清单、待复核队列或用户授权列表。
- 模型评测的在线任务由后端生成。解析器影子评测当前未开放。模型回归和外部解析需要后端配置相应服务。

## 真实浏览器回归

仅在可丢弃的本机测试实例运行。测试会创建合成公司、模板、资料、填表任务和评测数据，临时授权并撤销公司级复核角色，实际下载文件并读取 PDF 字段。不会清空数据库。

测试环境需安装 Edge、Python 的 `playwright`、`reportlab` 与 `pypdf`。通过环境提供测试实例的 `APD_DEV_ADMIN_EMAIL`、`APD_DEV_OPERATOR_EMAIL`、`APD_DEV_DEFAULT_PASSWORD`，不要将值写入前端文件。后端需已启用本地测试账号和两个任务队列。

```powershell
$env:PORTSIDE_TEST_URL = 'http://127.0.0.1:8000/'
$env:PORTSIDE_ISOLATED = 'yes'
python -B "$web\tests\live_smoke.py"
```

回归检查双分辨率布局、身份隔离、会话恢复、模板映射与发布、上传解析、166 域核对、服务端翻页、红警逐条知悉、11 页 PDF 内容、默认项派生、审计、数据集冻结及本地解析评测。双标签页复核会主动触发一次预期的 `412`，并验证草稿保留和最新版本重读。
