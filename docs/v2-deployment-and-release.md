# Hetu SCADA V2 生产部署与发布手册（V1/V2 双活共存）

> 本文档是 Hetu SCADA V2 生产环境架构、环境变量管理、CI/CD 发布流程与运维避坑的**单一事实来源（Single Source of Truth）**。任何新会话或新成员均以本文档为准。

---

## 1. 生产环境拓扑（`47.108.239.145`）

- **服务器**：阿里云 ECS `x86_64`（40GB 磁盘），SSH 登录 `ssh hetu@47.108.239.145`
- **域名**：`https://app1.xinhong.tech`
- **共存架构**：V1（Django + Tauri 旧客户端）与 V2（FastAPI + Electron V2 客户端）**永久双活共存**，共用同一套 PostgreSQL 实例、Redis 实例、Prometheus TSDB 数据卷与 Nginx 入口，由 `hetu-collector-v2` 作为唯一采集器同时服务 V1 与 V2。

### 关键容器与真实宿主机路径

| 组件 | 容器名 | 宿主机真实路径 / 挂载 | 说明 |
| :--- | :--- | :--- | :--- |
| **V2 API** | `hetu-api-v2` | `~/hetu_backend_v2/` | FastAPI（端口 `127.0.0.1:8001`），挂载 `hetu-backend_my_network` + `hetu_frontend_frontend_network` |
| **V2 采集器** | `hetu-collector-v2` | `~/hetu_backend_v2/` | 唯一线上采集器（端口 `9108` 暴露 Prometheus 指标），双轨冷热按需采集 |
| **V1 API** | `hetu-backend-api-1` | `/opt/hetu-backend/` | Django V1 API（`/api/*`），**保持运行不动** |
| **V1 采集器** | `hetu-backend-collector-1` | `/opt/hetu-backend/deploy/supervisor/include/collector_54513650108.conf` | **已停用**（`restart=no` 且 supervisor `autostart=false`），严禁重启以免重复消耗 4G 流量 |
| **PostgreSQL** | `hetu-backend-postgres-1` | 同实例双逻辑库 | V1 用 `hetu`，V2 用 `hetu_v2`（完全隔离） |
| **Redis** | `hetu-backend-redis-1` | 同实例分库 | V1 用 DB `0`，V2 用 DB `1` |
| **Prometheus** | `hetu-backend-prometheus-1` | `/opt/hetu-backend/deploy/prometheus/prometheus.yml` | 已切换为共存配置，抓取 `hetu-collector-v2:9108`；V1/V2 共享历史 TSDB |
| **Nginx** | `hetu_frontend-nginx-1` | `~/hetu_frontend/nginx.conf` | `^~ /api/v2/ws/` 与 `^~ /api/v2/` 转发至 `http://hetu-api-v2:8001`，`/api/` 保持转发 V1 |

### 备份文件位置（生产服务器）
- V1 数据库迁移前完整备份：`/home/hetu/hetu_v1_backup_20261207.dump`
- Nginx 变更前备份：`~/hetu_frontend/nginx.conf.before-v2-*`
- Prometheus 变更前备份：`/opt/hetu-backend/deploy/prometheus/prometheus.yml.before-v2-*`

---

## 2. 环境变量与 GitHub Secrets 统一管理

所有环境变量统一托管在 **GitHub Repository Secrets**，CI 部署时通过模板自动渲染并同步，避免手工抄录遗漏或新旧值不一致。

### 2.1 后端仓库（`hetu_backend`）GitHub Secrets

由 [.github/workflows/deploy-v2.yml](../.github/workflows/deploy-v2.yml) 读取并渲染 [env.v2.template](../env.v2.template) → `.env.v2`：

| 分类 | Secret 名称 | 必填 | 默认值 / 说明 |
| :--- | :--- | :---: | :--- |
| **ACR 镜像仓库** | `REGISTRY_USERNAME` / `REGISTRY_PASSWORD` | 是 | 阿里云个人版 ACR 凭据（与 V1 共用） |
| **SSH 自动部署** | `DEPLOY_HOST` / `DEPLOY_USER` / `DEPLOY_SSH_KEY` / `DEPLOY_PORT` | 是 | 生产服务器 SSH 凭据（与 V1 共用） |
| **部署路径** | `DEPLOY_V2_PATH` | 否 | 默认 `/home/hetu/hetu_backend_v2` |
| **V2 核心密钥** | `V2_JWT_SECRET` | **是** | >= 32 字节强随机串；**与 `RELEASE_API_TOKEN` 任一未配置时，CI 会自动保留服务器现有 `.env.v2` 防止误覆盖** |
| **客户端发版鉴权** | `RELEASE_API_TOKEN` | **是** | 必须与客户端仓库 `hetu_scada_client` 的 `RELEASE_API_TOKEN` 保持一致 |
| **数据库 / 缓存** | `V2_DATABASE_URL` / `V2_REDIS_URL` / `PROMETHEUS_URL` | 否 | 默认指向同实例 `hetu_v2`、Redis DB 1、`http://hetu-tsdb:9090` |
| **阿里云 OSS** | `OSS_ACCESS_KEY_ID` / `OSS_ACCESS_KEY_SECRET` / `OSS_ENDPOINT` / `OSS_BUCKET_NAME` | 是 | 组态图片上传 + 更新包域名白名单（与 V1 共用） |
| **视频监控（萤石云）** | `YS_APPKEY` / `YS_APPSECRET` | 是 | **注意**：确认 `YS_APPSECRET` 已更新为最新有效密钥，勿留旧值 |
| **视频监控（华为 IVM）** | `IVM_BASE_URL` / `IVM_USER_ID` / `IVM_ACCESS_KEY` / `IVM_SECRET_KEY` | 是 | 宁波奉化莼湖等 `VIM` 通道依赖这 4 项（与 V1 共用） |
| **AI 助手（可选）** | `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | 否 | 默认 `https://api.deepseek.com/v1` / `deepseek-chat` |
| **WebAuthn（可选）** | `WEBAUTHN_RP_ID` / `WEBAUTHN_RP_NAME` / `WEBAUTHN_ORIGIN` | 否 | 默认 `app1.xinhong.tech` / `https://app1.xinhong.tech` |

### 2.2 客户端仓库（`hetu_scada_client`）GitHub Secrets

由 `build-windows.yml` 与 `build-macos.yml` 读取：

| Secret 名称 | 必填 | 说明 |
| :--- | :---: | :--- |
| `OSS_ENDPOINT` / `OSS_BUCKET_NAME` / `OSS_ACCESS_KEY_ID` / `OSS_ACCESS_KEY_SECRET` | 是 | 安装包上传至 `releases/{windows\|macos}/{arch}/{version}/` |
| `UPDATE_API_BASE_URL` | 否 | 默认 `https://app1.xinhong.tech` |
| `RELEASE_API_TOKEN` | **是** | 调用 `POST /api/v2/updates/releases` 自动注册版本，须与后端一致 |

---

## 3. 标准发布流程

### 3.1 后端 V2 发布（全自动 CI/CD）

1. 在 `feat/backend-v2`（或主干）确认 `uv run ruff check`、`uv run pyright`、`uv run pytest` 通过并推送代码。
2. 打 V2 版本标签并推送（**不要用 `v*`，`v*` 会触发 V1 的 `deploy.yml`**）：
   ```bash
   git tag backend-v2-2.0.1
   git push origin backend-v2-2.0.1
   ```
   > 也可在 GitHub Actions 页面手动运行 **Build and Deploy V2**（`workflow_dispatch`），填入版本号（如 `2.0.1`）。
3. GitHub Actions（`ubuntu-latest`）自动执行：
   - 构建 `linux/amd64` 镜像（关闭 `provenance` & `sbom` 以兼容阿里云个人版 ACR）并推送至 ACR；
   - 渲染 `.env.v2`（若已配齐 `V2_JWT_SECRET` + `RELEASE_API_TOKEN`）并同步 `docker-compose.coexist.yml` 到 `~/hetu_backend_v2`；
   - SSH 登录生产服务器 `docker compose -f docker-compose.coexist.yml pull && up -d`；
   - 自动验证 `http://127.0.0.1:8001/api/v2/capabilities` 和 `hetu-collector-v2:9108/health`。
4. **若本次包含数据库 Schema 变更（Alembic 迁移）**：
   - 在生产服务器手动确认并执行迁移：
     ```bash
     ssh hetu@47.108.239.145 "docker exec hetu-api-v2 /app/.venv/bin/alembic upgrade head"
     ```

### 3.2 桌面客户端 V2 发布（Windows + macOS 双端自动构建与热更新）

1. 在 `hetu-scada-client` 更新 `package.json` 版本号，确认 `npm run build:check` 和 `npm run test` 通过并推送。
2. 打 `v*` 标签并推送：
   ```bash
   git tag v2.0.1
   git push origin v2.0.1
   ```
3. GitHub Actions 自动并行执行：
   - **`windows-latest`**：`npm ci` → `npm test` → `npm run electron:build:win` → 产出 NSIS `.exe`；
   - **`macos-latest`**：`npm ci` → `npm test` → `npm run electron:build:mac` → 产出 `.dmg`；
   - 双端自动创建 GitHub Release、上传安装包至阿里云 OSS、计算 `SHA-256` 并调用 `POST https://app1.xinhong.tech/api/v2/updates/releases` 注册新版本。
4. 已安装的 V2 客户端在登录页、顶栏定期检查（6h）或「设置 → 个人与终端 → 账户与安全」点击检查更新时，会自动拉取新版本、流式下载 `.part`、校验 `SHA-256` 并唤起安装。

---

## 4. 回滚与运维避坑清单

1. **严禁在 40G 生产服务器上执行 `docker build`**：始终在 GitHub Actions（或本机 `DOCKER_BUILDKIT=0 docker build --platform linux/amd64`）构建并推送 ACR，服务器只做 `docker compose pull`。
2. **严禁重启老采集器 `hetu-backend-collector-1`**：现场模块 `54513650108` 为 4G 移动流量卡，目前由 `hetu-collector-v2` 独占采集，采用双轨策略（全量 614 点每 `3600s` 冷归档一次；仅当有用户打开总览/SCADA 时，才对订阅点位按 `5s` 热轮询，无人观看时热轮询 0 请求）。
3. **快速回滚后端 V2**：
   ```bash
   ssh hetu@47.108.239.145 "cd ~/hetu_backend_v2 && sed -i 's/^HETU_V2_VERSION=.*/HETU_V2_VERSION=2.0.0/' .env.v2 && docker compose -f docker-compose.coexist.yml up -d"
   ```
4. **快速排查视频通道在线状态**：
   ```bash
   ssh hetu@47.108.239.145 "docker exec hetu-api-v2 /app/.venv/bin/python -c \"import asyncio, redis.asyncio as aioredis; from app.core.config import settings; from app.domains.scada.video_client import probe_ivm_channels, probe_ys_devices
   async def main():
       r = aioredis.from_url(settings.redis_url, decode_responses=True)
       print('IVM:', await probe_ivm_channels(r, [('2102414366LDR4800076', str(i)) for i in range(6)]))
       print('YS:', await probe_ys_devices(r, {'G32593002'}))
       await r.aclose()
   asyncio.run(main())\""
   ```
