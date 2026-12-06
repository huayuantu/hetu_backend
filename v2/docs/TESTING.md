# 河图 SCADA 后端 v2 测试规范（TESTING.md）

本文档定义 `backend/v2` 的强制测试标准、分层策略、覆盖清单与工业安全红线。所有新增接口与缺陷修复均须遵守本规范。

---

## 1. 工业安全红线（不可违背）

1. **严禁在任何自动化测试中触发真实 GRM 写入（`OP=W`）**：
   - 控制下发、脉冲自动归零、崩溃恢复测试**必须**通过 `GrmGatewayProtocol` 注入 Mock/Fake 网关。
   - 涉及真实 PLC/GRM 设备的写入验证，必须由负责人明确指定测试设备与点位后人工执行。
2. **严禁在测试中污染生产或开发库业务数据**：
   - L1 / L2 测试一律使用隔离的内存 SQLite (`sqlite+aiosqlite:///:memory:`) 与 `fakeredis`。
   - L3 真实环境冒烟测试仅允许执行**只读查询**或使用隔离测试键并在退出前自动清理。

---

## 2. 三层测试金字塔与 Pytest 标记

| 层级 | Pytest Marker | 运行环境 | 职责与要求 | 目标耗时 |
| :--- | :--- | :--- | :--- | :--- |
| **L1 单元测试** | `@pytest.mark.unit` | 纯内存 / FakeRedis / MockTransport | 核心算法、密码哈希升级、限流器、GRM 分片/重连、PromQL 统计聚合 | < 1s |
| **L2 接口集成测试** | `@pytest.mark.integration` | FastAPI + SQLite 内存库 + FakeRedis | 全量 REST 与 WebSocket 契约验证（见第 3 节必备矩阵） | < 3s |
| **L3 真实环境冒烟** | `@pytest.mark.e2e` | 本地真实 PG `:5433` + Redis `:6380` + Prometheus `:9090` + Uvicorn `:18001` | 验证真实 PostgreSQL 表映射、真实 Redis TTL/锁定、真实 WS 连通、只读 403 防护 | < 5s |

---

## 3. REST 接口必备测试矩阵（每条路由必测项）

所有新增或修改的 `/api/v2/*` REST 接口，在 L2 集成测试中必须至少覆盖以下场景：

1. **鉴权边界**：受保护接口不带 Token 或带伪造 Token → 必须返回 `401 Unauthorized`。
2. **正常路径（Happy Path）**：参数合法时返回 `200 / 201` 且响应字段与 Pydantic Schema 完全一致。
3. **资源不存在**：站点 / 组态图 / 告警 / 模板 ID 不存在或跨站点越权访问 → 必须返回 `404 Not Found`。
4. **写保护 / 业务冲突**：只读变量写入返回 `403 Forbidden`；脉冲并发重复触发返回 `409 Conflict`；登录连续 5 次失败返回 `429 Too Many Requests`。
5. **边界与空集合**：空列表、空时间窗、重复 Webhook 去重、缺失值不崩溃。

---

## 4. 强制提交前质量门禁（Pre-Commit Gate）

每次提交后端 v2 代码前，必须在 `backend/v2/` 目录执行以下全部命令并确认 **0 报错、0 警告**：

```bash
# 1. 运行 L1 + L2 自动化测试
uv --directory backend/v2 run --no-sync pytest tests -v

# 2. Ruff 代码检查与格式检查
uv --directory backend/v2 run --no-sync ruff check app tests
uv --directory backend/v2 run --no-sync ruff format --check app tests

# 3. Pyright 静态类型检查
uv --directory backend/v2 run --no-sync pyright app tests
```

---

## 5. 编码约束（配合测试可维护性）

- **禁止在函数/方法内部 `import` 模块**（所有导入必须置于文件顶部）。
- 外部依赖（DB、Redis、GRM 网关、Prometheus HTTP 客户端）一律通过 FastAPI `Depends(...)` 或构造参数注入，禁止在路由函数内硬编码全局变量以保证可测性。

### 本地客户端连接的 V2 API

在 backend 根目录执行 `docker compose -f docker-compose.local.yml up -d --build api-v2 collector-v2 prometheus`。Compose 一并启动 PostgreSQL 和 Redis；客户端仍使用 `http://127.0.0.1:18001`。不要同时在宿主机上以 Uvicorn 占用此端口。Prometheus 直接抓取 collector-v2 的 /metrics；手工台账仍直接读写 PostgreSQL。不要同时运行宿主机采集器。

修改 V2 API 代码后重新执行上述命令。用 `docker compose -f docker-compose.local.yml ps api-v2` 查看健康状态，用 `docker compose -f docker-compose.local.yml logs api-v2` 查看服务日志。自定义数据库可通过 `V2_COMPOSE_DATABASE_URL` 指定容器可访问的地址。
