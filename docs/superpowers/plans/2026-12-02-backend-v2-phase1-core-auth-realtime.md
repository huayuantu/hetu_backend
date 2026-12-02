# 河图 SCADA 后端 v2（阶段 1：核心骨架、现代认证与实时数据引擎）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有 `backend` 仓库中建设可独立运行验证的 FastAPI v2 核心后端，交付 `/api/v2/capabilities`、`账号/手机/邮箱` 密码限流登录、WebAuthn Passkey 登录、集中式 GRM 唯一 SID 异步客户端、WebSocket 实时订阅与 Delta 推送引擎，以及 Two-way RPC 控制指令闭环。

**Architecture:** 在 `backend/v2/` 下按领域模块化组织 FastAPI 异步服务，直接映射现有 PostgreSQL 业务表（`sys_user`、`scada_site`、`scada_module`、`scada_variable` 等）并通过 Alembic 仅新增 4 张轻量表。实时热路径采用「单进程异步 GRM 采集器（单模块唯一 Redis SID + 串行 3~5s 节流）→ Redis Hash/PubSub → FastAPI WebSocket」，冷路径保持 Prometheus 15s 抓取与 Alertmanager 告警不变。

**Tech Stack:** Python 3.12 (`uv`), FastAPI, Uvicorn, SQLAlchemy 2.0 (`asyncpg`), Alembic, Pydantic v2, `redis.asyncio`, `httpx`, `argon2-cffi`, `PyJWT`, `webauthn` (`py_webauthn`), `pytest`, `pytest-asyncio`, `fakeredis`, `ruff`, `pyright`.

---

## 文件结构总览

| 文件路径 | 职责 |
| :--- | :--- |
| `v2/__init__.py` | v2 包初始化 |
| `v2/core/config.py` | 环境变量与默认参数（DB、Redis、JWT、WebAuthn RP、GRM 节流） |
| `v2/core/database.py` | SQLAlchemy 2.0 `AsyncEngine` 与 `get_db` 依赖 |
| `v2/core/redis.py` | 异步 Redis 连接池与依赖注入 |
| `v2/core/security.py` | Argon2id 密码哈希（兼容旧 Django PBKDF2）、JWT Access/Refresh Token 工具 |
| `v2/models/base.py` | SQLAlchemy DeclarativeBase |
| `v2/models/existing.py` | 只读/复用映射现有 `sys_user`、`scada_site`、`scada_module`、`scada_variable` 表 |
| `v2/models/v2_tables.py` | 新增 4 张表：`auth_passkey_credential`、`auth_refresh_session`、`scada_command_audit`、`scada_query_preset` |
| `v2/domains/auth/rate_limit.py` | Redis 登录失败计数与 5 次锁定 15 分钟策略 |
| `v2/domains/auth/passkey.py` | WebAuthn Passkey 注册与认证业务逻辑（基于 `py_webauthn` + Redis challenge） |
| `v2/domains/auth/router.py` | `/api/v2/capabilities`、`/api/v2/auth/login`、`/refresh`、`/logout`、`/passkey/*` |
| `v2/collector/grm_client.py` | 异步 GRM 客户端（Redis 全局唯一 SID + `SET NX` 刷新锁 + 修复双调 Bug + 串行节流） |
| `v2/domains/realtime/hub.py` | WebSocket 订阅管理器 + Redis 快照读取 + Pub/Sub 增量广播 + `stale` 判定 |
| `v2/domains/realtime/commands.py` | Two-way RPC 控制下发闭环（写审计表 → GRM `OP=W` → 单点回读 → WS 广播） |
| `v2/domains/realtime/router.py` | `/api/v2/ws/realtime` 与 `POST /api/v2/sites/{site_id}/commands` |
| `v2/main.py` | FastAPI 应用组装、Lifespan 生命周期与路由注册 |
| `tests/v2/conftest.py` | 异步测试夹具（SQLite in-memory + `fakeredis` + `httpx.AsyncClient`） |

---

### Task 1: 安装依赖并搭建 FastAPI v2 核心骨架与 `/api/v2/capabilities`

**Files:**
- Modify: `pyproject.toml`
- Create: `v2/__init__.py`
- Create: `v2/core/__init__.py`
- Create: `v2/core/config.py`
- Create: `v2/main.py`
- Create: `tests/v2/test_capabilities.py`

- [ ] **Step 1: 添加 v2 所需依赖到 `pyproject.toml` 并同步环境**

Run:
```bash
uv add fastapi "uvicorn[standard]" "sqlalchemy[asyncio]" asyncpg alembic pydantic-settings "redis>=5.0" httpx argon2-cffi webauthn
uv add --group dev pytest pytest-asyncio fakeredis aiosqlite
```
Expected: `pyproject.toml` 与 `uv.lock` 更新成功，无依赖冲突。

- [ ] **Step 2: 编写 `/api/v2/capabilities` 失败测试**

Create `tests/v2/test_capabilities.py`:
```python
import pytest
from httpx import ASGITransport, AsyncClient

from v2.main import app


@pytest.mark.asyncio
async def test_capabilities_endpoint_returns_modern_auth_and_ws():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v2/capabilities")

    assert resp.status_code == 200
    body = resp.json()
    assert body["version"] == "2.0.0"
    assert body["auth"]["passkey"] is True
    assert body["auth"]["password"] is True
    assert body["auth"]["captcha"] is False
    assert body["realtime"]["protocol"] == "ws"
    assert body["realtime"]["path"] == "/api/v2/ws/realtime"
```

- [ ] **Step 3: 运行测试确认失败**

Run: `uv run --no-sync pytest tests/v2/test_capabilities.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'v2'`)

- [ ] **Step 4: 实现配置与 FastAPI 入口骨架**

Create `v2/__init__.py` and `v2/core/__init__.py` (empty files).

Create `v2/core/config.py`:
```python
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_version: str = "2.0.0"
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/hetu"
    redis_url: str = "redis://localhost:6380/0"

    jwt_secret: str = "dev-secret-change-in-prod"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 30

    login_max_attempts: int = 5
    login_lock_seconds: int = 900

    webauthn_rp_id: str = "localhost"
    webauthn_rp_name: str = "Hetu SCADA Control Center"
    webauthn_origin: str = "http://localhost:3000"

    grm_poll_interval_seconds: int = 5
    grm_stale_threshold_seconds: int = 15
    grm_batch_size: int = 200


settings = Settings()
```

Create `v2/main.py`:
```python
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from v2.core.config import settings

app = FastAPI(title="Hetu SCADA API v2", version=settings.app_version)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/v2/capabilities")
async def get_capabilities() -> dict:
    return {
        "version": settings.app_version,
        "auth": {
            "passkey": True,
            "password": True,
            "captcha": False,
        },
        "realtime": {
            "protocol": "ws",
            "path": "/api/v2/ws/realtime",
        },
        "serverTime": int(time.time()),
    }
```

- [ ] **Step 5: 运行测试与 Lint 验证通过**

Run:
```bash
uv run --no-sync pytest tests/v2/test_capabilities.py -v
uv run --no-sync ruff check v2 tests/v2
uv run --no-sync pyright v2 tests/v2
```
Expected: 1 passed, 0 lint errors, 0 pyright errors.

- [ ] **Step 6: 确认 Commit Message 后提交**
```text
feat(v2): bootstrap FastAPI v2 skeleton and capabilities endpoint
```

---

### Task 2: Argon2id 密码校验（兼容 Django PBKDF2）与 Redis 失败重试锁定

**Files:**
- Create: `v2/core/security.py`
- Create: `v2/domains/__init__.py`
- Create: `v2/domains/auth/__init__.py`
- Create: `v2/domains/auth/rate_limit.py`
- Create: `tests/v2/test_security_and_rate_limit.py`

- [ ] **Step 1: 编写密码哈希与 5 次失败锁定的单元测试**

Create `tests/v2/test_security_and_rate_limit.py`:
```python
import base64
import hashlib

import fakeredis.aioredis
import pytest

from v2.core.security import hash_password, verify_and_upgrade_password
from v2.domains.auth.rate_limit import LoginRateLimiter


def make_django_pbkdf2_hash(password: str, salt: str = "testsalt", iterations: int = 1000) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    encoded = base64.b64encode(dk).decode("ascii")
    return f"pbkdf2_sha256${iterations}${salt}${encoded}"


def test_argon2_hash_and_verify():
    hashed = hash_password("StrongPass123!")
    ok, upgraded = verify_and_upgrade_password("StrongPass123!", hashed)
    assert ok is True
    assert upgraded is None


def test_django_pbkdf2_verifies_and_returns_argon2_upgrade():
    legacy = make_django_pbkdf2_hash("LegacyPass!99")
    ok, upgraded = verify_and_upgrade_password("LegacyPass!99", legacy)
    assert ok is True
    assert upgraded is not None
    assert upgraded.startswith("$argon2")


@pytest.mark.asyncio
async def test_login_rate_limiter_locks_after_five_failures():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    limiter = LoginRateLimiter(redis=redis, max_attempts=5, lock_seconds=900)

    for idx in range(4):
        status = await limiter.record_failure("operator", "127.0.0.1")
        assert status.locked is False
        assert status.remaining_attempts == 4 - idx

    fifth = await limiter.record_failure("operator", "127.0.0.1")
    assert fifth.locked is True
    assert fifth.retry_after_seconds > 0

    check = await limiter.check_locked("operator", "127.0.0.1")
    assert check.locked is True

    await limiter.reset("operator", "127.0.0.1")
    after_reset = await limiter.check_locked("operator", "127.0.0.1")
    assert after_reset.locked is False
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run --no-sync pytest tests/v2/test_security_and_rate_limit.py -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: 实现 `v2/core/security.py` 与 `v2/domains/auth/rate_limit.py`**

Create `v2/core/security.py`:
```python
import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from v2.core.config import settings

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def _verify_django_pbkdf2(password: str, stored_hash: str) -> bool:
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    iterations = int(parts[1])
    salt = parts[2]
    expected = parts[3]
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    actual = base64.b64encode(dk).decode("ascii")
    return hmac.compare_digest(actual, expected)


def verify_and_upgrade_password(password: str, stored_hash: str) -> tuple[bool, str | None]:
    if stored_hash.startswith("$argon2"):
        try:
            _hasher.verify(stored_hash, password)
        except VerifyMismatchError:
            return False, None
        if _hasher.check_needs_rehash(stored_hash):
            return True, hash_password(password)
        return True, None

    if stored_hash.startswith("pbkdf2_sha256$"):
        if _verify_django_pbkdf2(password, stored_hash):
            return True, hash_password(password)
        return False, None

    return False, None


def create_access_token(user_id: int, username: str, roles: list[str]) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "username": username,
        "roles": roles,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.access_token_expire_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict:
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])


def generate_refresh_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    return raw, token_hash


def hash_refresh_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()
```

Create `v2/domains/auth/rate_limit.py`:
```python
from dataclasses import dataclass

from redis.asyncio import Redis


@dataclass(frozen=True)
class RateLimitStatus:
    locked: bool
    remaining_attempts: int
    retry_after_seconds: int


class LoginRateLimiter:
    def __init__(self, redis: Redis, max_attempts: int = 5, lock_seconds: int = 900) -> None:
        self._redis = redis
        self._max_attempts = max_attempts
        self._lock_seconds = lock_seconds

    @staticmethod
    def _fail_key(identifier: str, ip: str) -> str:
        return f"auth:fail:{identifier.lower()}:{ip}"

    @staticmethod
    def _lock_key(identifier: str, ip: str) -> str:
        return f"auth:lock:{identifier.lower()}:{ip}"

    async def check_locked(self, identifier: str, ip: str) -> RateLimitStatus:
        ttl = await self._redis.ttl(self._lock_key(identifier, ip))
        if ttl and ttl > 0:
            return RateLimitStatus(locked=True, remaining_attempts=0, retry_after_seconds=int(ttl))
        fails = int(await self._redis.get(self._fail_key(identifier, ip)) or 0)
        return RateLimitStatus(
            locked=False,
            remaining_attempts=max(self._max_attempts - fails, 0),
            retry_after_seconds=0,
        )

    async def record_failure(self, identifier: str, ip: str) -> RateLimitStatus:
        fail_key = self._fail_key(identifier, ip)
        lock_key = self._lock_key(identifier, ip)
        fails = int(await self._redis.incr(fail_key))
        await self._redis.expire(fail_key, self._lock_seconds)
        if fails >= self._max_attempts:
            await self._redis.set(lock_key, "1", ex=self._lock_seconds)
            return RateLimitStatus(locked=True, remaining_attempts=0, retry_after_seconds=self._lock_seconds)
        return RateLimitStatus(
            locked=False,
            remaining_attempts=self._max_attempts - fails,
            retry_after_seconds=0,
        )

    async def reset(self, identifier: str, ip: str) -> None:
        await self._redis.delete(self._fail_key(identifier, ip), self._lock_key(identifier, ip))
```

- [ ] **Step 4: 运行测试与 Lint 验证通过**

Run:
```bash
uv run --no-sync pytest tests/v2/test_security_and_rate_limit.py -v
uv run --no-sync ruff check v2 tests/v2 && uv run --no-sync pyright v2 tests/v2
```
Expected: 3 passed, 0 errors.

- [ ] **Step 5: 确认 Commit Message 后提交**
```text
feat(v2-auth): add Argon2 password upgrade helper and Redis login rate limiter
```

---

### Task 3: ORM 模型映射、`账号/手机/邮箱` 登录接口与 Refresh Token 轮换

**Files:**
- Create: `v2/core/database.py`
- Create: `v2/core/redis.py`
- Create: `v2/models/__init__.py`
- Create: `v2/models/base.py`
- Create: `v2/models/existing.py`
- Create: `v2/models/v2_tables.py`
- Create: `v2/domains/auth/router.py`
- Modify: `v2/main.py`
- Create: `tests/v2/conftest.py`
- Create: `tests/v2/test_auth_login.py`

- [ ] **Step 1: 定义 SQLAlchemy ORM（精确映射 `sys_user.username / mobile / email` 与 4 张新表）**

Create `v2/models/base.py`:
```python
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass
```

Create `v2/models/existing.py`:
```python
from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from v2.models.base import Base


class SysUser(Base):
    __tablename__ = "sys_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password: Mapped[str] = mapped_column(String(255), nullable=False)
    nickname: Mapped[str] = mapped_column(String(255), default="")
    mobile: Mapped[str | None] = mapped_column(String(20), nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    status: Mapped[int] = mapped_column(Integer, default=1)


class ScadaSite(Base):
    __tablename__ = "scada_site"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    status: Mapped[int] = mapped_column(Integer, default=1)


class ScadaModule(Base):
    __tablename__ = "scada_module"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    module_number: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    module_secret: Mapped[str] = mapped_column(String(255), nullable=False)
    module_url: Mapped[str] = mapped_column(String(255), nullable=False)
    site_id: Mapped[int | None] = mapped_column(ForeignKey("scada_site.id"), nullable=True)


class ScadaVariable(Base):
    __tablename__ = "scada_variable"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[str] = mapped_column(String(255), nullable=False)
    group: Mapped[str] = mapped_column(String(255), default="")
    rw: Mapped[bool] = mapped_column(Boolean, default=False)
    pulse: Mapped[bool] = mapped_column(Boolean, default=False)
    local: Mapped[bool] = mapped_column(Boolean, default=False)
    module_id: Mapped[int] = mapped_column(ForeignKey("scada_module.id"), nullable=False)
```

Create `v2/models/v2_tables.py`:
```python
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from v2.models.base import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AuthPasskeyCredential(Base):
    __tablename__ = "auth_passkey_credential"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), index=True, nullable=False)
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, unique=True, nullable=False)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    device_name: Mapped[str] = mapped_column(String(128), default="Workstation")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuthRefreshSession(Base):
    __tablename__ = "auth_refresh_session"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), index=True, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    device_info: Mapped[str] = mapped_column(String(255), default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ScadaCommandAudit(Base):
    __tablename__ = "scada_command_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    command_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    site_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    variable_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    operator_id: Mapped[int] = mapped_column(Integer, nullable=False)
    old_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_value: Mapped[float] = mapped_column(Float, nullable=False)
    actual_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING", nullable=False)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ScadaQueryPreset(Base):
    __tablename__ = "scada_query_preset"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    variable_ids: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    time_range: Mapped[str] = mapped_column(String(32), default="24h")
    step: Mapped[str] = mapped_column(String(16), default="5m")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
```

- [ ] **Step 2: 编写 `POST /api/v2/auth/login` 与 `/refresh` 集成测试**

Create `tests/v2/test_auth_login.py` 覆盖：
1. 使用 `username` / `mobile` / `email` 三种方式均可成功登录；
2. 密码连续错误 5 次返回 `429` 且携带 `retry_after_seconds`；
3. 使用 `refresh_token` 轮换新 Token 对，旧 `refresh_token` 立即失效。

- [ ] **Step 3: 实现 `v2/core/database.py`、`v2/core/redis.py` 与 `v2/domains/auth/router.py` 并注册至 `v2/main.py`**

- [ ] **Step 4: 运行测试与 Lint 验证通过**

Run:
```bash
uv run --no-sync pytest tests/v2/test_auth_login.py -v
uv run --no-sync ruff check v2 tests/v2 && uv run --no-sync pyright v2 tests/v2
```
Expected: 全部通过，0 errors.

- [ ] **Step 5: 确认 Commit Message 后提交**
```text
feat(v2-auth): add identifier password login, lockout protection, and refresh token rotation
```

---

### Task 4: WebAuthn Passkey 注册与一键登录

**Files:**
- Create: `v2/domains/auth/passkey.py`
- Modify: `v2/domains/auth/router.py`
- Create: `tests/v2/test_passkey.py`

- [ ] **Step 1: 编写 Passkey `login/options`、`register/options` 与 Challenge TTL 单元测试**
  - 验证生成合法的 `PublicKeyCredentialRequestOptions`（含 `rpId`、`challenge`）并将 challenge 存入 Redis（TTL 120s）；
  - 验证无效或过期 challenge 返回 `400`。
- [ ] **Step 2: 基于 `py_webauthn` 实现 `PasskeyService` 与 5 个路由**
  - `POST /api/v2/auth/passkey/login/options`
  - `POST /api/v2/auth/passkey/login/verify`
  - `POST /api/v2/auth/passkey/register/options`（需登录）
  - `POST /api/v2/auth/passkey/register/verify`（需登录）
  - `GET/DELETE /api/v2/auth/passkeys`（管理已绑定工作站设备）
- [ ] **Step 3: 运行测试与 Lint 验证通过**

Run: `uv run --no-sync pytest tests/v2/test_passkey.py -v`
Expected: 全部通过。

- [ ] **Step 4: 确认 Commit Message 后提交**
```text
feat(v2-auth): add WebAuthn Passkey registration and authentication endpoints
```

---

### Task 5: 集中式 GRM 异步客户端（全局唯一 Redis SID + 串行节流 + 修复双调 Bug）

**Files:**
- Create: `v2/collector/__init__.py`
- Create: `v2/collector/grm_client.py`
- Create: `tests/v2/test_grm_client.py`

- [ ] **Step 1: 编写覆盖 GRM 平台硬约束的单元测试**

Create `tests/v2/test_grm_client.py` 验证：
1. **修复双调 Bug**：正常 `read_batch` 只发 **1 次** `/exdata?OP=R` 请求（旧版发了 2 次）；
2. **唯一 SID 复用**：多次读取复用 Redis 中缓存的同一个 `SID`，仅调用 1 次 `/exlog`；
3. **错误码 8 自动刷新**：返回 `ERROR\r\n8\r\n...` 时加分布式锁刷新 SID 并精准重试 1 次；
4. **超 200 点自动分片**：传入 250 个变量名时，顺序拆为 2 批（200 + 50）读取，绝不并发冲击 GRM。

- [ ] **Step 2: 实现 `AsyncGrmClient`（`httpx.AsyncClient` + Redis `grm:sid:{module_number}` + `SET NX` 锁 + 模块级 `asyncio.Lock` 保证 In-flight = 1）**

- [ ] **Step 3: 运行测试与 Lint 验证通过**

Run: `uv run --no-sync pytest tests/v2/test_grm_client.py -v`
Expected: 全部通过。

- [ ] **Step 4: 确认 Commit Message 后提交**
```text
feat(v2-collector): add async GRM client with Redis shared SID and serial rate limiting
```

---

### Task 6: 实时 SCADA 数据引擎（Redis 热快照 + Pub/Sub + WebSocket 增量推送）

**Files:**
- Create: `v2/domains/realtime/__init__.py`
- Create: `v2/domains/realtime/hub.py`
- Create: `v2/domains/realtime/router.py`
- Modify: `v2/main.py`
- Create: `tests/v2/test_realtime_ws.py`

- [ ] **Step 1: 编写 WebSocket 订阅与 Delta 推送测试**
  - 连接 `/api/v2/ws/realtime` 发送 `subscribe` → 立即收到 Redis 热快照 `snapshot`；
  - 向 Redis Pub/Sub `scada:delta:{site_id}` 发布变化点位 → 订阅客户端立刻收到 `delta` 包；
  - 点位 `ts` 超过 `grm_stale_threshold_seconds` → 下发 `q: "stale"`；
  - 发送 `unsubscribe` 后不再收到该组推送。

- [ ] **Step 2: 实现 `RealtimeHub` 与 `/api/v2/ws/realtime` 路由**

- [ ] **Step 3: 运行测试与 Lint 验证通过**

Run: `uv run --no-sync pytest tests/v2/test_realtime_ws.py -v`
Expected: 全部通过。

- [ ] **Step 4: 确认 Commit Message 后提交**
```text
feat(v2-realtime): add WebSocket subscription hub with Redis snapshot and delta broadcast
```

---

### Task 7: Two-way RPC 控制指令闭环（电平/脉冲分层与崩溃兜底）

**Files:**
- Create: `v2/domains/realtime/commands.py`
- Modify: `v2/domains/realtime/router.py`
- Create: `tests/v2/test_commands.py`

- [ ] **Step 1: 编写电平写入、脉冲自动归零、防重入、崩溃恢复与超时 5 条路径的测试**
  - **电平（`pulse=False`）**：`POST /api/v2/sites/1/commands` → 创建 `PENDING` 审计记录 → 调用 `AsyncGrmClient.write_single` → 成功后单点回读并更新 Redis 快照 → 状态更新为 `CONFIRMED` 且通过 `RealtimeHub` 广播 `command_status`。
  - **脉冲（`pulse=True`）**：触发后写 `1`、在 Redis 记录 `scada:pulse:pending:{var_id}`（防并发重复触发）、状态进入 `PULSING` → 等待脉冲宽度（测试中注入 `pulse_seconds=0.05`）后自动写 `0` 归零、清理 Redis 键、更新为 `CONFIRMED` 并广播。
  - **脉冲防抖**：同一脉冲变量在 `PULSING` 期间再次触发返回 `409 Conflict`。
  - **启动崩溃恢复**：模拟 Redis 残留未归零键，调用 `recover_pending_pulses()` 自动补发 `0` 并清理残留键。
  - **异常/超时**：模拟写入异常或超时 → 状态更新为 `FAILED` / `TIMEOUT` 并广播错误原因。

- [ ] **Step 2: 实现 `CommandService`（含 `recover_pending_pulses` 挂载至 FastAPI lifespan）与 `POST /api/v2/sites/{site_id}/commands`**

- [ ] **Step 3: 运行测试与 Lint 验证通过**

Run: `uv run --no-sync pytest tests/v2/test_commands.py -v`
Expected: 全部通过。

- [ ] **Step 4: 确认 Commit Message 后提交**
```text
feat(v2-realtime): add two-way RPC command service with pulse/level handling and crash recovery
```

---

### Task 8: Alembic 迁移准备与阶段 1 全量验证

**Files:**
- Create: `alembic.ini`
- Create: `alembic/env.py`

- [ ] **Step 1: 初始化 Alembic 配置并仅包含 4 张新增表的 `include_object` 过滤（不触碰现有 Django 表）**
- [ ] **Step 2: 提示用户手动执行迁移生成与升级命令**
  - 按项目安全约定，由用户亲自执行 `uv run --no-sync alembic revision --autogenerate -m "add v2 auth and command tables"` 与 `uv run --no-sync alembic upgrade head`。
- [ ] **Step 3: 运行阶段 1 全量回归与静态检查**

Run:
```bash
uv run --no-sync pytest tests/v2 -v
uv run --no-sync ruff check v2 tests/v2
uv run --no-sync ruff format --check v2 tests/v2
uv run --no-sync pyright v2 tests/v2
```
Expected: 全部测试通过，0 lint 错误，0 pyright 错误。

---

## 下一阶段预告
阶段 1 后端 v2 跑通并验证后，紧接着制定并执行 **阶段 2（客户端 PrimeVue + ISA-101 壳层 + 现代登录与连接设置 + `ScadaDataEngine` + 五大模块重设计）** 实施计划。
