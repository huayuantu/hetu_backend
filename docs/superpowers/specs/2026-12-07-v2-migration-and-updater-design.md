# Hetu SCADA V1 → V2 平稳迁移与 V2 客户端更新机制设计规范

- **日期**：2026-12-07
- **状态**：待评审
- **适用范围**：`backend/v2`（FastAPI 后端、迁移脚本与生产编排）、`hetu-scada-client`（Electron 桌面端 + Vue 3 前端 + GitHub Actions 发布流水线）

---

## 1. 背景、约束与架构决策依据

### 1.1 已确认的业务与技术约束
1. **旧服务与旧客户端持续可用（核心要求）**：V2 上线后，V1 后端（Django）与存量 V1 客户端（Tauri v0.2.8）须**一直保持可用且无需改动配置**，实现 V1 / V2 长期并行共存。
2. **V1 历史数据保留范围**：仅保留 V1 的 **Prometheus 时序数据**（`prometheus_data` 卷）与 PostgreSQL 中的 **SCADA 配置数据**；不迁移 V1 告警流水、统计快照、更新日志及 Django/Casbin 系统表。
3. **账号与密码迁移策略**：V2 使用独立逻辑库，迁移后用户可重置密码，不影响 V1 原库中的账号与密码。
4. **V1 → V2 客户端过渡方式**：存量 V1（Tauri v0.2.8）用户直接重新下载安装 V2（Electron v2.0.0），不在 V2 后端维护 Tauri 历史更新协议。
5. **V2 客户端长期运行约束**：
   - 目标操作系统：**Windows（x64）为主 + 少量 macOS（arm64/x64）**；
   - 证书现状：**暂无商业代码签名证书**（无 Windows EV 证书、无 Apple Developer 公证证书）；
   - 发布链路：**GitHub Actions 自动构建 → 上传阿里云 OSS → 自动调用 V2 API 注册版本**，同时 V2 管理后台支持人工启停、回滚与强制更新配置。

### 1.2 V2 客户端更新方案选型依据

| 对比维度 | 方案 A（选定）：自研统一更新协议 + 主进程流式下载与 SHA-256 校验 | 方案 B：混合方案（Win 用 `electron-updater`，Mac 走自定义） | 方案 C：弹窗提示 + 跳转浏览器下载 |
| :--- | :--- | :--- | :--- |
| **无签名证书可行性** | **全平台一致可用**：不依赖 Squirrel.Mac 签名校验 | **Mac 不可用**：无 Apple Developer 证书时 Squirrel.Mac 硬报错，被迫维护两套逻辑 | 可用 |
| **安全性** | **高**：发布接口鉴权 + OSS 域名白名单 + 下载后 SHA-256 强校验 | 中：Win 需关闭签名校验，仍需自建强制更新接口 | 低：无完整性校验 |
| **工业值守体验** | **佳**：应用内进度条、可选更新不打断值守、重大变更登录前强制拦截 | 复杂：两套状态机与发布清单（`latest.yml` + API） | 差：跳出全屏工控窗口 |
| **CI 改造成本** | **最低**：直接复用现有 OSS 上传与 API 注册流水线 | 高：需额外生成与维护 `.blockmap` / `latest.yml` | 低 |

**决策结论**：采用 **方案 A**。它以最小复杂度解决了无签名证书下跨 Windows/macOS 的一致性问题，修复了 V1 更新接口无鉴权的安全漏洞，并与现有阿里云 OSS + GitHub Actions 体系无缝衔接。

---

## 2. 第一部分：V1 / V2 长期双活共存与数据迁移设计

### 2.1 双活共存总体架构（保证旧服务与旧客户端一直可用）

经核对源码，V1 后端（`apps/scada/view/variable.py`）的实时点位读取和历史趋势查询均直接查询 Prometheus 的 `grm_{module_number}_gauge{name="..."}`，而非直连 GRM；且 V2 采集器（`v2/app/collector/runner.py`）导出的指标名与标签与 V1 **100% 一致**。

因此采用 **“单一采集源 + 共享 Prometheus + 同实例双逻辑库 + Nginx 同域分流”** 架构：

```mermaid
flowchart LR
    V1C["旧客户端 (Tauri v0.2.8)<br/>零配置改动"] -->|"/api/scada/*, /api/sys/*"| NGX["Nginx 同域反向代理"]
    V2C["新客户端 (Electron v2)"] -->|"/api/v2/*, /api/v2/ws/realtime"| NGX

    NGX --> V1API["V1 后端 (Django :8000)"]
    NGX --> V2API["V2 后端 (FastAPI :8001)"]

    V1API --> PG1[("PostgreSQL 同实例<br/>逻辑库: hetu (V1)")]
    V2API --> PG2[("PostgreSQL 同实例<br/>逻辑库: hetu_v2 (V2)")]

    V1API --> PROM[("共享 Prometheus<br/>原 prometheus_data 卷")]
    V2API --> PROM
    V2API --> REDIS[("Redis 同实例<br/>DB 1: 实时快照 + WS PubSub")]

    COL2["唯一采集源: collector-v2"] -->|"只读采集 OP=R"| GRM["GRM 现场网关"]
    COL2 -->|"写实时流"| REDIS
    COL2 -->|"/metrics 暴露同名指标"| PROM
```

**双活共存的 2 个明确边界**：
1. **远程控制（写操作 `OP=W`）**：日常远程控制优先在 V2 执行；若偶发在 V1 下发控制导致 GRM SID 被刷新，V2 的 `AsyncGrmClient` 已内置错误码 `8/9` 自动重登自愈机制，不会导致采集卡死。
2. **配置维护**：因 `hetu` 与 `hetu_v2` 为同一 PostgreSQL 实例内的两个独立逻辑库，双活期间新增站点/点位/组态以 V2 为主，V1 保持冻结或按需同步补录。

### 2.2 Prometheus 时序数据无缝接续（兼顾 V1 持续可用）

直接复用现有 `prometheus` 容器与 `prometheus_data` 数据卷，**保留 V1 所需的 `grm_local`（`hetu-pushgateway:9091`）、`alertmanagers` 及 `rule_files`**，仅将 `grm_module` 的抓取源从 V1 `http_sd_configs` 切换为 `hetu-collector-v2:9108`：

```yaml
global:
  scrape_interval: 15s
  scrape_timeout: 5s
  evaluation_interval: 15s

scrape_configs:
  - job_name: 'prometheus'
    static_configs:
      - targets: ['localhost:9090']

  - job_name: 'hetu_collector_v2'
    metrics_path: '/metrics'
    scheme: 'http'
    static_configs:
      - targets: ['hetu-collector-v2:9108']

  # 保留以兼容 V1 本地变量与旧版告警链路
  - job_name: 'grm_local'
    static_configs:
      - targets: ['hetu-pushgateway:9091']
    honor_labels: true

alerting:
  alertmanagers:
    - static_configs:
        - targets: ['hetu-alertmanager:9093']

rule_files:
  - '/etc/prometheus/include/grm_*.rules'
```

> **注意**：当前 `v2/app/collector/runner.py` 默认绑定 `127.0.0.1:9108`，容器化部署时需改为从环境变量读取（默认 `0.0.0.0:9108`），确保同 Docker 网络内的 Prometheus 可以正常抓取。

### 2.3 同实例双逻辑库设计与 SCADA 配置精确迁移

无需部署第二个 PostgreSQL 实例，直接**复用现有 `postgres` 容器**，在实例内新建独立逻辑库 `hetu_v2`（`CREATE DATABASE hetu_v2 OWNER hetu;`），V1 继续使用原逻辑库 `hetu`。Redis 同理，复用现有 `hetu-redis` 容器，V1 用默认 DB `0`，V2 使用 DB `1`（`redis://hetu-redis:6379/1`）。这样既节省宿主机内存与运维成本，又实现 V1/V2 数据与密码的彻底逻辑隔离。

#### 2.3.1 V2 完整 Schema 初始化（解决全新建库缺口）
当前 `v2/alembic/versions/` 仅包含 V2 增量变更，默认假设基础表（`sys_user`、`scada_*` 等）已由 V1 Django 创建。在全新 V2 库上，需提供幂等的 Schema 引导能力（`v2/app/db/bootstrap.py`）：
1. 创建 V2 基础配置表（对应 `v2/app/models/existing.py` 中的 `sys_user`、`scada_site`、`scada_module`、`scada_variable`、`scada_graph`、`scada_rule`、`scada_notify`、`scada_sitevideosource`、`scada_dashboardcard`）；
2. 创建两角色权限关联表 `sys_role(id, code, name)` 与 `sys_user_roles(user_id, role_id)`（供 `v2/app/domains/auth/deps.py` 与 `admin/router.py` 使用），并预置 `ADMIN` 与 `READONLY` 两条角色记录；
3. 执行 `alembic upgrade head` 创建所有 V2 增量表（`auth_passkey_credential`、`auth_refresh_session`、`scada_command_audit`、`scada_query_preset`、`scada_manual_entry`、`scada_manual_entry_audit` 以及本设计新增的 `app_release`、`app_update_log`）。

#### 2.3.2 迁移表清单与外键拓扑顺序

按外键依赖顺序从 V1 只读导出并写入 V2，**原样保留主键值 `id`**（确保 `scada_graph.data` 中的 `variable_id` 引用和站点关系完全不失效）：

| 顺序 | 表名 | 迁移字段与默认值处理 | 说明 |
| :---: | :--- | :--- | :--- |
| 1 | `scada_site` | `id, name, contact, mobile, status, longitude, latitude, create_time, remark` | 站点基础信息 |
| 2 | `scada_module` | V1 原列 + V2 缺省列：`protocol='grm'`, `config='{}'`, `poll_interval_seconds=5`, `history_push_interval_seconds=60`, `enabled=true` | 采集模块配置 |
| 3 | `scada_variable` | V1 原列 + V2 缺省列：`address=''`, `meta='{}'` | 点位配置 |
| 4 | `scada_graph` | `id, name, status, data, remark, order, site_id` | 客户端 `fabricAdapter.ts` 已原生兼容 V1 Fabric JSON |
| 5 | `scada_rule` | `id, variable_id, name, description, alert_type, alert_level, threshold, state, weight, duration` | 告警规则 |
| 6 | `scada_sitevideosource` | `id, device_id, device_type, channel, status, site_id, source_type` | 摄像头配置 |
| 7 | `scada_dashboardcard`（可选） | 原列导入 | 按 `--include-dashboard-cards` 开关控制，默认开启 |
| 8 | `sys_user` + `sys_user_roles` | 迁移 `id, username, nickname, mobile, email, status, dept_id, create_time`；密码统一重置为指定初始 Argon2 哈希；保留 `admin` 用户的 `ADMIN` 角色绑定 | 迁移后由管理员分发初始密码或引导改密 |

#### 2.3.3 迁移 CLI 工具设计（`v2/scripts/migrate_from_v1.py`）
- **参数**：`--v1-dsn`、`--v2-dsn`、`--default-password`（或自动生成并输出到受限终端/文件）、`--dry-run`（仅校验连接、行数、JSON 合法性，不写库）。
- **幂等与序列修复**：
  - 写入前检查目标表是否为空（防止误覆盖已上线数据，除非显式传入 `--truncate-target`）；
  - 全部导入完成后，对每张含自增主键的表执行 `SELECT setval(pg_get_serial_sequence(<table>, 'id'), COALESCE((SELECT MAX(id) FROM <table>), 1))`，杜绝后续新建记录时主键冲突。
- **自动校验报告**：
  - 逐表比对 V1 与 V2 行数；
  - 校验每条 `scada_graph.data` 可被 `json.loads` 正常解析；
  - 校验所有 `scada_module` 的 `module_number`、`module_secret`、`module_url` 非空；
  - 输出迁移汇总报告（含受影响用户数及管理员账号列表）。

### 2.4 共存编排、Nginx 分流与零感知切换 SOP

在现有 `docker-compose.prod.yml` 的同一个 Docker 网络（`my_network`）下，通过补充编排文件（`docker-compose.v2.yml`）仅新增 **2 个容器**：
1. `collector-v2`（连接 `hetu-db/hetu_v2` 与 `hetu-redis/1`，暴露 `9108/metrics`）
2. `api-v2`（FastAPI + Uvicorn，连接 `hetu-db/hetu_v2`、`hetu-redis/1`、`hetu-tsdb:9090`，监听 `8001`）

原有的 `postgres`、`redis`、`prometheus`、`pushgateway`、`alertmanager`、`api`（Django `:8000`）全部保留在线，**仅停用原有 `collector` 容器**。

**Nginx 同域分流核心配置**：
```nginx
# V2 WebSocket 实时通道
location /api/v2/ws/ {
    proxy_pass http://127.0.0.1:8001;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_read_timeout 3600s;
}

# V2 REST API
location /api/v2/ {
    proxy_pass http://127.0.0.1:8001;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}

# V1 存量接口（完全保持不变）
location /api/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

**切换步骤（旧客户端全程不断线，仅采集器切换约 10~30 秒）**：
1. 对 `hetu` 逻辑库执行 `pg_dump` 归档，备份原 `prometheus.yml`。
2. 在现有 `postgres` 容器内创建逻辑库 `hetu_v2`，运行 `migrate_from_v1.py --dry-run` 预演通过后正式迁移 SCADA 配置与账号骨架。
3. 启动 `api-v2` 并加载 Nginx 分流配置（此时 V1 与 V2 API 已同时在线）。
4. **切换单一采集源**：停止 V1 `collector` 容器 → 启动 `collector-v2` → 更新 `prometheus.yml` 并 reload Prometheus。
5. **双端验收**：
   - 旧客户端（Tauri v0.2.8）：登录、组态数值刷新、历史趋势、告警全部正常；
   - 新客户端（Electron v2）：登录、WebSocket 实时推送、历史趋势衔接切换前数据、告警求值与运行台账全部正常。
6. **30 秒回滚预案**：若 `collector-v2` 异常，停止 `collector-v2` → 还原 `prometheus.yml` 并 reload → 重启 V1 `collector`，V1 服务立刻恢复原状。

---

## 3. 第二部分：V2 后端应用更新服务设计

在 `v2/app/domains/updates/` 下新建独立领域模块，包含 `models.py`（或纳入 `v2_tables.py`）、`schemas.py`、`service.py`、`router.py`。

### 3.1 数据模型设计（新增 Alembic 迁移）

#### 表 1：`app_release`（客户端发布版本表）
| 字段 | 类型 | 约束 / 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `id` | `Integer` | PK | 主键 |
| `version` | `String(50)` | NOT NULL, index | 语义化版本号（如 `2.1.0`、`2.1.0-beta.1`） |
| `channel` | `String(16)` | NOT NULL, default `'stable'` | 发布通道：`stable` / `beta` |
| `platform` | `String(16)` | NOT NULL, index | 平台：`windows` / `macos` / `linux` |
| `arch` | `String(16)` | NOT NULL, default `'x64'` | 架构：`x64` / `arm64` / `universal` |
| `download_url` | `String(512)` | NOT NULL | 安装包下载地址（OSS 公网/内网 URL） |
| `sha256` | `String(64)` | NOT NULL | 安装包 SHA-256 十六进制摘要（小写 64 位） |
| `file_size` | `BigInteger` | NOT NULL, default `0` | 安装包字节大小 |
| `release_notes` | `Text` | NOT NULL, default `''` | 更新说明（Markdown/纯文本） |
| `min_version` | `String(50)` | NULL | 最低兼容版本（低于此版本自动升级为强制更新） |
| `force_update` | `Boolean` | NOT NULL, default `false` | 是否强制更新 |
| `is_active` | `Boolean` | NOT NULL, default `true`, index | 是否激活（停用即可实现“一键回滚”） |
| `published_at` | `DateTime(tz)` | NOT NULL, default `now()` | 发布时间 |
| `created_at` | `DateTime(tz)` | NOT NULL, default `now()` | 创建时间 |

- **唯一约束**：`UNIQUE(version, platform, arch, channel)`。
- **索引**：`IX(platform, arch, channel, is_active)`。

#### 表 2：`app_update_log`（客户端更新行为审计表）
| 字段 | 类型 | 约束 / 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `id` | `Integer` | PK | 主键 |
| `client_version` | `String(50)` | NOT NULL, index | 客户端当前版本 |
| `target_version` | `String(50)` | NOT NULL, index | 目标更新版本 |
| `platform` | `String(16)` | NOT NULL | 平台 |
| `arch` | `String(16)` | NOT NULL, default `'x64'` | 架构 |
| `status` | `String(20)` | NOT NULL, index | `checking` / `downloading` / `verifying` / `installing` / `failed` / `cancelled` |
| `error_message` | `Text` | NULL | 失败原因（如网络中断、SHA-256 校验不匹配） |
| `client_ip` | `String(64)` | NULL | 客户端来源 IP |
| `device_id` | `String(64)` | NULL | 客户端生成的匿名设备标识（便于排查单机失败） |
| `created_at` | `DateTime(tz)` | NOT NULL, default `now()`, index | 上报时间 |

### 3.2 版本比较、架构回退与强制更新规则
1. **严格 SemVer 排序（修复 V1 按时间排序的缺陷）**：
   - V1 使用 `order_by("-published_at").first()`，如果补发旧版本热修复包会误覆盖最新主版本。
   - V2 在内存中对所有 `is_active=True` 的匹配候选记录按 SemVer `(major, minor, patch, is_release, prerelease_tuple)` 排序，取**最高版本号**作为 `latest`。
2. **架构匹配策略**：
   - 精确匹配 `(platform, arch, channel)`；
   - 若 macOS 端请求 `arch=arm64` 或 `arch=x64` 且无精确记录，自动回退匹配 `arch='universal'`。
3. **强制更新判定**：
   ```python
   has_update = compare_semver(current_version, latest.version) < 0
   is_forced = has_update and (
       latest.force_update
       or (latest.min_version is not None and compare_semver(current_version, latest.min_version) < 0)
   )
   ```
4. **始终返回 HTTP 200**：
   - 无更新时返回 `{"has_update": false, "force_update": false, "latest": null}`，不再沿用 V1 返回 `404` 的做法，避免前端控制台与反向代理监控误报错误。

### 3.3 安全与鉴权设计（修复 V1 裸奔漏洞）

在 `v2/app/core/config.py` 新增两项配置：
- `release_api_token: str = ""`（CI/CD 专用发布密钥，生产必须配置 >= 32 字节随机串）
- `update_allowed_hosts: str = ""`（逗号分隔的允许下载域名白名单，默认包含 `f"{oss_bucket_name}.{oss_endpoint}"`）

| 端点 | 方法 | 鉴权方式 | 用途 |
| :--- | :--- | :--- | :--- |
| `/api/v2/updates/check` | `GET` | **公开** | 客户端检查更新（参数：`version`, `platform`, `arch=x64`, `channel=stable`） |
| `/api/v2/updates/logs` | `POST` | **公开 + IP 限流**（如 30 次/分钟） | 客户端上报下载/校验/安装状态与错误 |
| `/api/v2/updates/releases` | `POST` | **`X-Release-Token`（常量时间比对）或 Admin JWT** | GitHub Actions 自动注册版本，或管理员手动录入；校验 `sha256` 格式与 `download_url` 域名白名单 |
| `/api/v2/updates/releases` | `GET` | **Admin JWT** | 管理后台分页/筛选查看所有发布版本 |
| `/api/v2/updates/releases/{id}` | `PATCH` | **Admin JWT** | 启停版本（一键回滚）、修改 `force_update` / `min_version` / `release_notes` |
| `/api/v2/updates/releases/{id}` | `DELETE` | **Admin JWT** | 删除误发版本记录 |
| `/api/v2/updates/logs` | `GET` | **Admin JWT** | 管理后台查询更新日志与失败排查 |

### 3.4 `GET /api/v2/updates/check` 响应契约示例

```json
{
  "has_update": true,
  "force_update": false,
  "server_time": 1796601600,
  "latest": {
    "id": 12,
    "version": "2.1.0",
    "channel": "stable",
    "platform": "windows",
    "arch": "x64",
    "download_url": "https://hetu-scada.oss-cn-shanghai.aliyuncs.com/releases/windows/x64/2.1.0/HetuSCADA_2.1.0_x64-setup.exe",
    "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "file_size": 84512768,
    "release_notes": "### 本次更新\n- 优化实时告警去重\n- 修复运行台账导出格式",
    "min_version": "2.0.0",
    "force_update": false,
    "published_at": "2026-12-07T08:00:00Z"
  }
}
```

### 3.5 GitHub Actions 发布流水线对接
改造 `hetu-scada-client/.github/workflows/build-windows.yml` 与 `build-macos.yml`：
1. Electron 打包完成后，计算安装包精确 `sha256`（小写 64 位）与 `file_size`（字节）；
2. 上传阿里云 OSS 固定规范路径：`releases/{platform}/{arch}/{version}/{filename}`；
3. 携带 `Header: X-Release-Token: ${{ secrets.RELEASE_API_TOKEN }}` 调用 `POST ${UPDATE_API_BASE_URL}/api/v2/updates/releases`，自动完成版本注册（若同版本重试触发则支持幂等提示）。

---

## 4. 第三部分：V2 客户端（Electron + Vue）更新闭环设计

### 4.1 职责分层与模块边界

```mermaid
flowchart LR
    subgraph Renderer["Vue 3 渲染进程"]
        UI["UpdateDialog / AppShell 徽章 / Admin 发布管理"]
        Store["useUpdateStore (状态机)"]
        Api["updatesApi (/api/v2/updates/*)"]
    end
    subgraph Main["Electron 主进程 (electron/updater.ts)"]
        Info["get_app_info (version/platform/arch)"]
        DL["流式下载 (.part) + AbortController + 进度广播"]
        Verify["SHA-256 摘要强校验 + 原子重命名"]
        Install["绕过关闭确认 + 独立拉起安装器 + 退出释放文件锁"]
    end
    UI --> Store
    Store --> Api
    Store -- "IPC invoke / onProgress" --> Main
```

### 4.2 Electron 主进程设计（`electron/updater.ts` + `preload.ts`）

将当前散落在 `electron/main.ts` 中的简易 `downloadUpdateFile`（一次性读入内存 `arrayBuffer()`、无进度、无校验）重构为独立模块 `electron/updater.ts`，通过 `preload.ts` 暴露：
- `electronAPI.invoke('get_app_info')` → `{ version: app.getVersion(), platform, arch }`
- `electronAPI.invoke('download_update', { downloadUrl, version, sha256, fileSize })` → `{ filePath, sha256 }`
- `electronAPI.invoke('cancel_update_download')` → `{ cancelled: true }`
- `electronAPI.invoke('install_update', { filePath })` → `{ ok: true }`
- `electronAPI.onUpdateProgress(callback)` → 返回取消订阅函数，监听主进程推送的 `hetu:update-progress`（节流至每 150ms 推送一次 `{ downloaded, total, percent, speedBps }`）

**关键健壮性细节**：
1. **流式写盘 + 原子落盘**：
   - 下载目录统一放在 `path.join(app.getPath('userData'), 'updates')`（比 `Downloads` 目录更干净可控，也避免用户误删，且每次启动可清理 7 天前的旧安装包）；
   - 先写入 `<filename>.part`，若下载完成且 `crypto.createHash('sha256')` 与服务端 `sha256` 一致，才 `fs.rename` 为正式文件名；若校验失败或取消，立即删除 `.part` 并抛出明确错误；
   - **本地缓存复用**：若目标文件已存在且本地重算 `sha256` 与服务端一致，直接秒进 `ready_to_install`，不重复下载。
2. **安装拉起与退出确认联动（关键防卡死）**：
   - 核对 `electron/main.ts`，主窗口监听了 `close` 事件并弹出“确认关闭河图 SCADA 控制中心？”对话框；
   - 执行 `install_update` 前，主进程必须先置位 `allowCloseWithoutPrompt = true`，否则 `app.quit()` 会被关闭确认框拦截导致覆盖安装失败（Windows 文件被占用）。
   - **Windows 行为**：`spawn(filePath, [], { detached: true, stdio: 'ignore' }).unref()` 后调用 `app.quit()`，释放主进程文件锁，NSIS 安装向导自动覆盖升级；
   - **macOS 行为**：`shell.openPath(filePath)` 挂载并打开 `.dmg` 窗口，同时在 UI 给出清晰指引（“请将 HetuSCADA 拖入 Applications 文件夹替换，然后重新打开”），点击“立即退出以完成替换”后退出应用。
3. **并发保护**：主进程维护单例 `activeDownloadAbortController`，防止重复点击触发并发下载。

### 4.3 Vue 渲染进程状态机与交互设计

#### 状态机（`src/stores/update.ts`）
```text
idle ──▶ checking ──▶ up_to_date
                  └──▶ available ──▶ downloading ──▶ verifying ──▶ ready_to_install ──▶ installing
                          │              │               │                  │
                          └──────────────┴───────────────┴──(异常)──▶ error ◀┘
```

#### 触发时机与工控值守友好策略
1. **启动 / 登录前检查**：应用启动加载 `LoginView` 时自动静默检查一次：
   - 若 `force_update === true`：立即弹出**不可关闭、无忽略按钮**的 `UpdateDialog`，阻断登录流程直到升级完成；
   - 若为可选更新：登录页角落显示轻量提示标签，不打断操作员快速登录。
2. **值班期间后台检查**：
   - 进入 `AppShell` 后每 **6 小时**静默检查一次；
   - 有可选更新时，仅在顶栏显示醒目但不遮挡画面的更新徽章（如 `新版本 v2.1.0`），绝不强行弹窗遮挡 SCADA 工艺图或实时告警；
   - 支持“本次会话忽略”（存入内存/sessionStorage，下次重启或有更高版本再提示）；
   - 顶栏提供手动“检查更新”按钮与当前版本号展示。
3. **浏览器模式降级**：
   - 通过 `isElectronDesktop()` 判定；在纯浏览器访问时，仍可展示新版本提示与更新说明，点击按钮直接打开 `download_url` 触发浏览器下载，不调用 Electron IPC。
4. **失败兜底与日志上报**：
   - 在 `downloading`、`verifying`、`installing`、`failed`、`cancelled` 节点异步调用 `POST /api/v2/updates/logs`（上报失败静默吞掉，绝不影响主更新流程）；
   - 若应用内下载或校验失败，弹窗提供“重试下载”与“使用浏览器手动下载”双按钮兜底。

#### 管理后台 UI（Admin 模块新增“版本发布”页签）
- 仅 `admin` 角色可见；
- 展示各平台/架构发布列表（版本号、通道、大小、强制标志、激活状态、发布时间）；
- 支持一键切换 `is_active`（紧急回滚）、编辑 `force_update` / `min_version` / `release_notes`、手动登记新版本以及查看近期客户端更新日志（筛选 `failed` 快速定位现场问题）。

---

## 5. 测试与验收策略

| 层次 | 覆盖内容 | 验证方式 |
| :--- | :--- | :--- |
| **迁移脚本** | 外键拓扑导入、默认值填充、序列 `setval` 重置、`scada_graph.data` 校验、`--dry-run` 零副作用、密码 Argon2 重置与 `admin` 角色保留 | 使用 SQLite/临时 Postgres 构造模拟 V1 表运行 `pytest` 集成测试 |
| **后端更新服务** | SemVer 排序（含补发旧版不覆盖新版）、`platform`/`arch`/`universal` 回退、`min_version` 与 `force_update` 触发、`X-Release-Token` 与 Admin 鉴权拒绝未授权写入、OSS 域名白名单拦截、日志限流 | `v2/tests/test_updates.py`（`pytest` + `httpx.AsyncClient`） |
| **客户端前端** | `useUpdateStore` 状态流转、强制更新拦截登录、忽略版本逻辑、浏览器模式降级、日志上报失败不影响主流程 | `vitest run` 单元测试 |
| **桌面端真机联调** | 1. Windows 实测流式下载进度 → SHA-256 校验通过 → 自动绕过退出弹窗并拉起 NSIS 覆盖安装；<br>2. macOS 实测下载 → 打开 `.dmg`；<br>3. 篡改后端 `sha256` 验证客户端拒绝执行并删除 `.part`；<br>4. 下载中途点击取消验证清理 `.part` | 打包后在 Windows 10/11 与 macOS 实机验收 |

---

## 6. 交付物清单（后续实施计划范围）

1. **后端 (`backend/v2`)**：
   - `app/db/bootstrap.py`（V2 完整基础表与两角色幂等初始化）
   - `scripts/migrate_from_v1.py`（V1 → V2 SCADA 配置与用户骨架迁移 CLI）
   - `alembic/versions/<rev>_add_app_release_and_update_log.py`（更新表迁移）
   - `app/domains/updates/`（模型、Schema、SemVer 服务、路由与单元测试）
   - `deploy/prometheus/prometheus.v2.yml` 与 `docker-compose.v2.yml`（生产编排与采集器监听配置）
2. **客户端 (`hetu-scada-client`)**：
   - `electron/updater.ts` + `electron/main.ts` + `electron/preload.ts` + `src/services/desktop.ts`
   - `src/services/api/updates.ts` + `src/stores/update.ts` + `src/modules/updates/UpdateDialog.vue`
   - `LoginView.vue` / `AppShell.vue` 接入更新检查，Admin 模块接入版本管理页签
   - `.github/workflows/build-windows.yml` 与 `build-macos.yml` 对接 V2 鉴权发布接口与 SHA-256 计算
