# Hetu SCADA Backend - Gemini Context

## 1. 架构现状（V1/V2 永久双活共存）
- **V1（遗留只维护）**：根目录 Django 4.2 + Django Ninja，服务 `/api/*` 与旧 Tauri 客户端，数据库 `hetu`，Redis DB `0`。
- **V2（当前主力开发）**：`v2/` 目录 FastAPI + SQLAlchemy 2 Async + Alembic + Redis + Prometheus，服务 `/api/v2/*` 与 `/api/v2/ws/*`，数据库 `hetu_v2`（同 PostgreSQL 实例双逻辑库），Redis DB `1`。
- **唯一采集器**：`hetu-collector-v2`（`v2/app/collector/runner.py`），双轨冷热按需采集（冷归档 `history_push_interval_seconds=3600s`；热轮询 `poll_interval_seconds=5s` 仅在总览/SCADA 订阅时按 `variableIds` 触发，无人观看时 0 热请求），同时写 Prometheus 供 V1/V2 共享历史曲线。**旧 V1 采集器 `hetu-backend-collector-1` 已停用，严禁重启。**

## 2. 开发与质量规范
- **包管理与运行**：使用 `uv run`（如 `cd v2 && uv run pytest`、`uv run ruff check`、`uv run pyright`）。
- **代码规范**：修改任何 Python 文件后必须执行 `ruff` 和 `pyright` 检查；不要在方法内部 `import` 模块。
- **数据库迁移**：涉及创建/执行数据库 migration 等危险操作时，必须由用户确认后执行。
- **Git 提交**：执行 `git commit` 前必须先向用户确认 Commit Message。

## 3. 生产环境与发布规范（必读）
完整部署拓扑、GitHub Secrets 清单、发版与回滚步骤见：
- `docs/v2-deployment-and-release.md`

### 关键生产事实与红线
- **生产服务器**：`ssh hetu@47.108.239.145`（阿里云 ECS `x86_64`，40G 磁盘），域名 `https://app1.xinhong.tech`。
- **严禁在生产服务器上执行 `docker build`**：始终在 GitHub Actions（`.github/workflows/deploy-v2.yml`）构建 `linux/amd64` 镜像并推送阿里云 ACR（个人版 ACR 必须保持 `provenance: false` 与 `sbom: false`），生产只执行 `docker compose -f docker-compose.coexist.yml pull && up -d`。
- **实际生产路径**：
  - V2 运行目录：`~/hetu_backend_v2/`（`docker-compose.coexist.yml` + `.env.v2`）
  - V1 运行目录：`/opt/hetu-backend/`（含真实 Prometheus 配置 `/opt/hetu-backend/deploy/prometheus/prometheus.yml`）
  - Nginx 配置：`~/hetu_frontend/nginx.conf`（容器 `hetu_frontend-nginx-1`）
- **发布触发**：推送 `backend-v2-*` 标签（如 `backend-v2-2.0.1`）或手动触发 `Build and Deploy V2` workflow（**不要打 `v*` 标签，那会触发 V1 的 `deploy.yml`**）。
- **环境变量托管**：统一在 GitHub Repository Secrets 维护，由 `env.v2.template` 渲染；包含 `V2_JWT_SECRET`、`RELEASE_API_TOKEN`、`OSS_*`、`YS_*`、`IVM_*`、`LLM_*`。
