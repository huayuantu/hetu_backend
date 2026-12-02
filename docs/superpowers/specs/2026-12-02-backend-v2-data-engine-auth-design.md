# 河图 SCADA 后端 v2、实时数据引擎与现代身份认证设计规范

- **日期**：2026-12-02
- **状态**：待审阅定稿
- **适用仓库**：`backend`（Python 3.12 + `uv`）
- **关联前端规范**：`hetu-scada-client/docs/superpowers/specs/2026-12-02-client-ui-ux-redesign.md`

---

## 1. 背景与重构目标

现有后端基于 Django 4.2 + Django Ninja（同步 WSGI）+ Supervisor 多进程 `hetu-collector` + 5 秒 HTTP 轮询 Prometheus，存在以下核心问题：
1. **实时性差且资源浪费**：客户端每 5 秒轮询 Django → 查 PostgreSQL → 拼超长正则 PromQL 查询 15 秒才抓一次的 Prometheus，端到端延迟达 15~20 秒，控制下发后画面反馈迟缓。
2. **数据质量与控制闭环缺失**：缺乏 `stale`（离线/过期）状态语义与下发回读确认闭环，24 小时控制中心大屏存在挂假数据风险。
3. **采集进程模型臃肿**：每接入一个 GRM 模块需生成 Supervisor 配置并启动独立 Python 进程，在 **2C / 3.4 GiB 内存** 生产机上维护脆弱。
4. **认证与权限过时**：强制依赖老旧图形验证码，不支持 Passkey（WebAuthn），缺乏服务端失败重试锁定保护，且强绑定 `casbin-django-orm-adapter`。

本次重构旨在建设 **FastAPI 异步模块化后端（`/api/v2/*`）**，借鉴 **ThingsBoard / FUXA** 的实时数据引擎模型，在**零新增重型中间件、100% 兼容现有 PostgreSQL 业务数据与 Prometheus 历史数据**的前提下，全面升级实时体验、认证安全与可维护性。

---

## 2. 技术栈与目录结构

### 2.1 核心技术栈
- **Web 框架**：FastAPI + Uvicorn（原生异步 + WebSocket + 自动 OpenAPI Schema）
- **数据访问**：SQLAlchemy 2.0 (`asyncpg` 异步驱动) + Alembic（数据库迁移管理，所有迁移创建交由开发者确认执行）
- **校验与配置**：Pydantic v2 + `pydantic-settings`
- **认证与安全**：`py_webauthn`（Passkey / WebAuthn）、`argon2-cffi`（密码哈希）、`PyJWT`（短期 Access Token）、Redis（登录失败限流锁定 + Refresh Token 吊销）
- **实时与时序**：现有 **Redis**（最新值热快照 Hash + Pub/Sub 增量事件总线）+ 现有 **Prometheus & Alertmanager**（专职 180 天历史时序存储、范围聚合查询与告警规则触发）
- **代码质量**：沿用 `uv` + `ruff` + `pyright`

### 2.2 模块化目录规划（平滑演进）
在现有 `backend` 仓库中建设 `v2/` 目录，与旧 Django `apps/` 隔离并行，全量验证完成后下线旧 Django 代码与 Supervisor：

```text
backend/
├── v2/
│   ├── main.py                 # FastAPI 入口、生命周期（Redis/DB/WS 管理器）、CORS
│   ├── core/
│   │   ├── config.py           # 环境变量配置
│   │   ├── database.py         # AsyncEngine / AsyncSession
│   │   ├── redis.py            # Redis 连接池（热缓存 / PubSub / 限流）
│   │   ├── security.py         # JWT / Argon2 / 依赖注入权限校验
│   │   └── exceptions.py       # 统一错误响应结构
│   ├── models/                 # SQLAlchemy ORM（映射现有 PG 表 + 4 张新表）
│   ├── domains/
│   │   ├── auth/               # Passkey(WebAuthn)、密码登录与锁定、Refresh、Capabilities
│   │   ├── scada/              # 站点、模块、变量、组态图、视频源、Dashboard 卡片
│   │   ├── realtime/           # WebSocket 订阅管理器、Redis 快照/PubSub、Two-way RPC 指令
│   │   ├── analytics/          # Prometheus Range 查询 + 统计聚合、常用查询模板
│   │   └── alerts/             # Alertmanager Webhook 去重、活跃告警状态、WS 实时广播
│   └── collector/
│       └── runner.py           # 单进程 asyncio 异步采集器（热写 Redis + 冷暴露 /metrics）
└── alembic/                    # 仅管理新增表迁移
```

---

## 3. 实时 SCADA 数据引擎（热冷分离架构）

### 3.1 总体数据流
```text
                             ┌── 热路径 (3~5s批量) ─▶ Redis Hash(最新快照) + Pub/Sub
PLC / GRM ──▶ 单进程 asyncio 采集器                         │
  (单模块唯一SID + 串行限流)   │                             ▼
                             │                    FastAPI WebSocket (/api/v2/ws/realtime)
                             │                             │ (Delta 增量 + 告警广播)
                             │                             ▼
                             │                    客户端统一 ScadaDataEngine (Map 响应式)
                             │
                             └── 冷路径 (15s) ────▶ 单端口 /metrics ─▶ Prometheus TSDB + Alertmanager
```

### 3.2 单进程异步采集器与 GRM 平台限流适配（替代 Supervisor 多进程）
巨控 GRM 云端 HTTP 接口（`/exlog` 与 `/exdata`）存在明确的平台约束：**单模块 `SID` 有最大并发数限制且 10 分钟无交互自动过期（错误码 `8`）**、**禁止高频/多线程并发狂刷同一模块**（建议轮询周期 ≥ 3~5 秒且使用批量读取）。为此采集器与 GRM 客户端采用以下硬约束设计：
- **全局唯一 SID 管理（杜绝 SID 耗尽）**：
  - 放弃旧版 `threading.local()` 多进程/多线程各自登录的做法，**每个 GRM 模块全系统仅维护 1 个共享活跃 `SID`**（持久化在 Redis `grm:sid:{module_number}`，刷新时加分布式锁 `SET NX` 防并发重登）。
  - 采集读取（`OP=R`）与控制写入（`OP=W`）共用同一套集中式 GRM 网关通道，避免额外占用 SID 槽位；遇到错误码 `8` 时加锁刷新 SID 并仅重试 1 次（同时修复旧版 `_with_reconnect` 正常路径会重复执行 2 次请求的历史 Bug）。
- **单模块串行节流与退避**：
  - 默认采集周期设为 **`5s`（支持按模块在 `3s ~ 30s` 之间配置）**，且严格保证同一模块 **并发度 = 1（In-flight = 1）**——上一次请求返回后再进入下一次计时，失败时自动指数退避（5s → 10s → 30s）。
  - 每次使用 `OP=R` 批量读取变量（单模块超过 200 点时自动分批顺序读取），绝不逐点轮询；控制写入（`OP=W`）成功后仅针对被写点位做 1 次单点快速回读，实现控制反馈 < 1 秒且不增加读负荷。
- **热冷双写与离线判定**：
  - **热路径**：将最新点位写入 Redis Hash `scada:latest:{site_id}`（`var_id -> {v, ts, q}`），仅对数值变化超过死区或状态改变的点位发布至 `scada:delta:{site_id}`；若模块连续失败超过阈值（默认 15s），将点位标记 `q: "stale"` 并广播，防止大屏展示过期假数据。
  - **冷路径**：在单个 HTTP 端口（如 `:9100/metrics`）继续按 `grm_{module_number}_gauge{name="..."}` 格式暴露给 Prometheus 每 15 秒抓取，**100% 延续现有 180 天历史数据与 Alertmanager 告警规则**。

### 3.3 客户端 WebSocket 订阅协议（`/api/v2/ws/realtime`）
- **鉴权**：握手阶段通过短期 Access Token（或一次性 WS Ticket）校验身份及站点权限。
- **客户端上行消息**：
  - `{"type": "subscribe", "subId": "scada-1", "siteId": 1, "variableIds": [101, 102, ...]}`
  - `{"type": "unsubscribe", "subId": "scada-1"}`
  - `{"type": "ping"}`
- **服务端下行消息**：
  - `snapshot`：订阅成功后立即从 Redis Hash 返回一次全量当前值（`{ subId, points: [{ id, v, ts, q }] }`）。
  - `delta`：仅推送变化点位（`{ siteId, points: [{ id, v, ts, q }] }`）。
  - `alert`：Alertmanager Webhook 到达或某操作员确认告警时实时广播（`{ action: "firing" | "resolved" | "acked", notify }`），前端无需再 30 秒轮询告警。
  - `command_status`：控制指令状态变化广播（`{ commandId, siteId, variableId, status, actualValue, operator }`）。

### 3.4 控制指令闭环（Two-way RPC，含脉冲/电平分层）
- **接口**：`POST /api/v2/sites/{site_id}/commands`
- **请求体**：`{ variable_id, target_value, reason? }`（校验 `control` 站点权限）
- **脉冲（Pulse）与电平（Level）三层职责划分**：
  - **数据层（PostgreSQL 元数据）**：沿用 `scada_variable.pulse: bool`（可选扩展 `pulse_ms` 默认 `2000`）描述点位物理特性。
  - **后端应用服务层（`CommandService`）**：脉冲动作的唯一执行与兜底责任人（严禁交给前端发 `1` 后定时发 `0`，防止客户端断网导致 PLC 线圈卡死；亦不硬编码进底层 `AsyncGrmClient` 驱动锁内）：
    - **电平变量（`pulse=False`）**：写审计表 `PENDING` → 调用 GRM `OP=W` 写入目标值 → 单点快速回读更新 Redis 快照 → 更新为 `CONFIRMED` 并通过 WebSocket 广播 `command_status`。
    - **脉冲变量（`pulse=True`）**：写审计表 `PULSING` 并在 Redis 记录未归零脉冲锁（拒绝同一变量并发重复触发）→ 调用 GRM 写 `1` → 异步等待脉冲宽度（默认 2s，不阻塞模块读锁）→ 自动写 `0` 归零并更新为 `CONFIRMED` 广播；后端进程启动时扫描 Redis 未归零记录自动补发 `0` 做崩溃兜底。
  - **前端 UI 交互层**：仅根据 `pulse` 渲染控件形态——电平渲染为保持态开关/分段按钮，脉冲渲染为瞬态触发按钮（点击确认后进入「执行中」禁用态，收到 `CONFIRMED` 恢复）。
- **异常与超时**：若超过设定超时（默认 8 秒）或写入异常，标记 `TIMEOUT` / `FAILED` 并通过 WebSocket 广播错误详情。

### 3.5 历史查询与聚合增强
- `POST /api/v2/sites/{site_id}/analytics/query`：
  - 基于 Prometheus Range Query，支持多变量批量查询与自定义步长；
  - 响应除时序曲线 `series` 外，同时返回每个变量的区间统计摘要：`{ avg, min, max, latest, sampleCount, exceedRatio }`，直接驱动新版 Dashboard 卡片与 Analytics 统计摘要条。
- `GET/POST/DELETE /api/v2/sites/{site_id}/analytics/presets`：管理用户/站点常用查询模板。

---

## 4. 现代身份认证与简化权限模型

### 4.1 取消图形验证码，双模式现代认证
1. **Passkey 登录（WebAuthn，`py_webauthn`）**：
   - `POST /api/v2/auth/passkey/login/options` → 下发随机 Challenge（存入 Redis，TTL 120s）
   - `POST /api/v2/auth/passkey/login/verify` → 校验签名、更新 `sign_count`、签发 Token 对
   - 已登录用户可在个人设置绑定/管理多台设备的 Passkey：`register/options`、`register/verify`、`GET/DELETE /api/v2/auth/passkeys`
   - 兼容 Electron 33 内置 Chromium 的 WebAuthn API（Touch ID / Windows Hello / 安全密钥）。
2. **`账号 / 手机 / 邮箱` + 密码登录**：
   - `POST /api/v2/auth/login` 接收统一 `identifier`（自动匹配 `username` / `phone` / `email`）与 `password`。
   - 密码哈希采用 **Argon2id**；兼容历史 Django PBKDF2 密码，并在用户首次成功登录时自动无感升级为 Argon2id。
   - **Redis 失败重试保护**：按 `identifier + IP` 记录连续失败次数；**连续失败 5 次自动锁定 15 分钟**，返回明确状态码、剩余尝试次数或解锁倒计时（秒）；登录成功后清零计数。

### 4.2 会话与连接能力探测
- **Token 策略**：短期 Access Token（JWT，30 分钟）+ 不透明 Refresh Token（30 天，哈希存入 `auth_refresh_session` 表，刷新时自动轮换并支持单设备吊销），保障 24 小时值班大屏稳定在线。
- **连接能力探测接口**：`GET /api/v2/capabilities`（无需鉴权）
  - 返回 `{ "version": "2.0.0", "auth": { "passkey": true, "password": true, "captcha": false }, "realtime": { "protocol": "ws", "path": "/api/v2/ws/realtime" }, "serverTime": ... }`，直接服务于客户端「连接设置」弹窗的一键测速与能力展示。

### 4.3 简化权限模型（移除 Casbin Django Adapter）
- **全局角色**：`admin`（全站管理与用户配置）、`operator`（受控站点监控与控制）、`viewer`（只读大屏与巡检）。
- **站点级权限**：基于现有站点权限关系映射为清晰的 `view` / `control` / `edit` 三级权限，通过 FastAPI `Depends(require_site_perm("control"))` 统一拦截，简单直观、零隐式策略同步风险。

---

## 5. 数据库兼容与新增表清单

### 5.1 现有核心业务表（100% 复用，不破坏结构）
- `sys_user`（补充兼容查询 `phone` / `email` 索引）
- `scada_site`、`scada_module`、`scada_collector`、`scada_variable`、`scada_graph`、`scada_rule`、`scada_notify`、`scada_videosource`、`scada_dashboard_card`（按实际表名映射）

### 5.2 新增 4 张表（由 Alembic 管理，迁移脚本由开发者确认后生成执行）
| 表名 | 用途 | 核心字段 |
| :--- | :--- | :--- |
| `auth_passkey_credential` | Passkey 公钥凭证 | `id`, `user_id`, `credential_id (unique)`, `public_key`, `sign_count`, `device_name`, `created_at`, `last_used_at` |
| `auth_refresh_session` | 可吊销刷新会话 | `id`, `user_id`, `token_hash (unique)`, `device_info`, `expires_at`, `revoked_at`, `created_at` |
| `scada_command_audit` | 控制指令审计与闭环 | `id`, `command_id`, `site_id`, `variable_id`, `operator_id`, `old_value`, `target_value`, `actual_value`, `status`, `error_msg`, `created_at`, `finished_at` |
| `scada_query_preset` | Analytics 常用查询模板 | `id`, `site_id`, `user_id`, `name`, `variable_ids (JSONB)`, `time_range`, `step`, `is_shared`, `created_at` |

---

## 6. 迁移与验证策略

1. **分阶段替换，零停机风险**：
   - 阶段 1：搭建 `v2/` 骨架、`/api/v2/capabilities`、现代认证（Passkey + 密码限流）与基础只读接口。
   - 阶段 2：落地单进程异步采集器（热写 Redis + 冷暴露 `/metrics`）与 `/api/v2/ws/realtime` + Two-way RPC 控制闭环。
   - 阶段 3：对接新版客户端全部 5 大模块，验证通过后统一切换生产入口并移除 Django + Supervisor。
2. **质量与自动化测试**：
   - 使用 `pytest` + `httpx.AsyncClient` 覆盖认证限流锁定、Passkey 流程、WebSocket 订阅/Delta 推送、控制指令超时与回读、Alertmanager Webhook 去重。
   - 所有 Python 文件修改后强制执行 `uv run --no-sync ruff check`、`ruff format` 与 `pyright` 零报错。
