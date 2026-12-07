# Hetu SCADA V2 客户端更新机制全链路实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为 Hetu SCADA V2 实现端到端的跨平台（Windows / macOS，无商业签名证书）应用更新闭环，涵盖 FastAPI 更新服务、Electron 主进程流式下载与 SHA-256 强校验、Vue 3 状态机与交互 UI、Admin 发布管理页签以及 GitHub Actions 自动发布流水线。

**Architecture:** 后端在 `backend/v2/app/domains/updates/` 提供严格 SemVer 排序、`platform/arch`（含 macOS `universal` 回退）、强制更新判定、OSS 域名白名单及 `X-Release-Token` / Admin 双鉴权接口；客户端在 `electron/updater.ts` 实现流式写盘 `.part`、进度节流推送、取消与 SHA-256 校验原子落盘，并在安装前绕过退出确认弹窗释放文件锁；Vue 渲染层通过 `useUpdateStore` 驱动登录前强制拦截、值班期静默轮询与浏览器降级。

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 Async, Alembic, pytest, ruff, pyright; Electron 33, Vue 3, Pinia, PrimeVue 4, TypeScript, Vitest, GitHub Actions, 阿里云 OSS。

**设计规范依据:** `backend/docs/superpowers/specs/2026-12-07-v2-migration-and-updater-design.md`（第 3、4、5 章）

---

## 文件清单与职责边界

### 后端 (`backend/v2`)
- Modify: `v2/app/core/config.py` — 新增 `release_api_token` 与 `update_allowed_hosts` 配置项
- Modify: `v2/app/models/v2_tables.py` — 新增 `AppRelease` 与 `AppUpdateLog` ORM 模型
- Create: `v2/alembic/versions/d4e9f1a23c05_add_app_release_and_update_log.py` — 新增更新服务表迁移脚本（生产库执行前由用户确认）
- Create: `v2/app/domains/updates/__init__.py`
- Create: `v2/app/domains/updates/schemas.py` — Pydantic 请求/响应模型与 `sha256` 校验
- Create: `v2/app/domains/updates/service.py` — SemVer 比较、架构回退、强制更新判定、OSS 域名白名单校验
- Create: `v2/app/domains/updates/router.py` — `/api/v2/updates/*` 路由（含 `X-Release-Token` / Admin 鉴权与日志 IP 限流）
- Modify: `v2/app/main.py` — 挂载 `updates_router`
- Create: `v2/tests/test_updates.py` — 后端更新服务完整单元测试

### 客户端 (`hetu-scada-client`)
- Create: `electron/updater.ts` — 主进程流式下载（`.part`）、进度节流广播、`AbortController` 取消、SHA-256 校验、缓存复用、安装拉起
- Modify: `electron/preload.ts` — 暴露 `onUpdateProgress` 订阅桥接
- Modify: `electron/main.ts` — 注册 `get_app_info` / `download_update` / `cancel_update_download` / `install_update`，安装前联动 `allowCloseWithoutPrompt = true`
- Modify: `src/services/desktop.ts` — 封装跨桌面/浏览器降级的更新桌面桥接方法
- Create: `src/services/api/updates.ts` — `/api/v2/updates/*` REST 客户端
- Create: `src/stores/update.ts` — Pinia 更新状态机（强制更新、忽略版本、6 小时轮询、日志上报）
- Create: `src/stores/__tests__/update.spec.ts` — Vitest 状态机单元测试
- Create: `src/modules/updates/UpdateDialog.vue` — 更新/强制更新/进度条/错误兜底弹窗组件
- Modify: `src/modules/auth/LoginView.vue` — 登录前启动检查与强制更新拦截
- Modify: `src/layouts/AppShell.vue` — 顶栏低干扰更新徽章、手动检查入口与 6 小时定时检查
- Create: `src/modules/admin/ReleaseManagerTab.vue` — Admin 后台“版本发布”管理页签（列表、启停回滚、强制更新配置、日志排查）
- Modify: `src/modules/admin/AdminView.vue`（或对应管理入口） — 挂载“版本发布”页签
- Modify: `.github/workflows/build-windows.yml` & `.github/workflows/build-macos.yml` — 计算 `sha256`/`file_size`，上传 OSS `releases/{platform}/{arch}/{version}/`，携带 `X-Release-Token` 注册到 `/api/v2/updates/releases`

---

### Task 1: 后端配置、ORM 模型与 Alembic 迁移

**Files:**
- Modify: `v2/app/core/config.py:13-18`
- Modify: `v2/app/models/v2_tables.py:1-120`
- Create: `v2/alembic/versions/d4e9f1a23c05_add_app_release_and_update_log.py`

- [ ] **Step 1: 在 `v2/app/core/config.py` 新增更新发布配置项**

在 `oss_access_key_secret: str = ""` 下方新增：
```python
    release_api_token: str = ""
    update_allowed_hosts: str = ""
```

- [ ] **Step 2: 在 `v2/app/models/v2_tables.py` 新增 `AppRelease` 与 `AppUpdateLog` 模型**

顶部导入补充 `BigInteger, Boolean`，并在文件末尾新增：
```python
class AppRelease(Base):
    """客户端发布版本元数据"""

    __tablename__ = "app_release"
    __table_args__ = (
        UniqueConstraint(
            "version", "platform", "arch", "channel", name="uq_app_release_ver_plat_arch_ch"
        ),
        Index("ix_app_release_lookup", "platform", "arch", "channel", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    channel: Mapped[str] = mapped_column(String(16), default="stable", nullable=False)
    platform: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    arch: Mapped[str] = mapped_column(String(16), default="x64", nullable=False)
    download_url: Mapped[str] = mapped_column(String(512), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    release_notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    min_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    force_update: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AppUpdateLog(Base):
    """客户端更新行为审计日志"""

    __tablename__ = "app_update_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_version: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    target_version: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    arch: Mapped[str] = mapped_column(String(16), default="x64", nullable=False)
    status: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )
```

- [ ] **Step 3: 编写 Alembic 迁移文件 `v2/alembic/versions/d4e9f1a23c05_add_app_release_and_update_log.py`**

`down_revision = "c3f8a2e91b04"`，包含 `app_release` 和 `app_update_log` 的完整 `upgrade()` 与 `downgrade()`。（注：只创建脚本文件，不自动对生产库执行 `alembic upgrade`。）

- [ ] **Step 4: 运行 lint 与类型检查**

Run: `cd /Users/huayuan/Workspace/Hetu_legacy/backend/v2 && uv run ruff check app/core/config.py app/models/v2_tables.py alembic/versions/d4e9f1a23c05_add_app_release_and_update_log.py`
Expected: `All checks passed!`

---

### Task 2: 后端 SemVer 排序、白名单校验与更新检查服务（TDD）

**Files:**
- Create: `v2/app/domains/updates/__init__.py`
- Create: `v2/app/domains/updates/schemas.py`
- Create: `v2/app/domains/updates/service.py`
- Test: `v2/tests/test_updates.py`

- [ ] **Step 1: 在 `v2/tests/test_updates.py` 编写 SemVer 与域名白名单失败测试**

覆盖：`compare_semver("2.0.0", "2.1.0") < 0`、`compare_semver("2.1.0-beta.1", "2.1.0") < 0`、`compare_semver("2.1.0", "2.1.0") == 0`、`validate_download_url` 放行 OSS 桶域名并拒绝未知外链。

- [ ] **Step 2: 运行 pytest 确认测试失败**

Run: `cd /Users/huayuan/Workspace/Hetu_legacy/backend/v2 && uv run pytest tests/test_updates.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.domains.updates'`)

- [ ] **Step 3: 实现 `schemas.py` 与 `service.py`**

- `schemas.py`：
  - `ReleaseCreateIn`（校验 `platform in {"windows", "macos", "linux"}`、`arch in {"x64", "arm64", "universal"}`、`channel in {"stable", "beta"}`、`sha256` 必须匹配 `^[0-9a-f]{64}$` 并统一转小写）；
  - `ReleasePatchIn`（可选更新 `is_active`、`force_update`、`min_version`、`release_notes`）；
  - `ReleaseOut`、`UpdateCheckOut`（`has_update`, `force_update`, `server_time`, `latest: ReleaseOut | None`）；
  - `UpdateLogCreateIn`（校验 `status in {"checking", "downloading", "verifying", "installing", "failed", "cancelled"}`）、`UpdateLogOut`。
- `service.py`：
  - `parse_semver(version: str)` 与 `compare_semver(v1: str, v2: str) -> int`；
  - `validate_download_url(url: str) -> None`：解析 `urlparse(url)`，仅允许 `https`（本地开发允许 `http://localhost` / `http://127.0.0.1`）且 `hostname` 在 `allowed_hosts`（默认含 `{oss_bucket_name}.{oss_endpoint}` + `update_allowed_hosts` 逗号拆分列表）；
  - `select_latest_release(releases: Sequence[AppRelease], platform: str, arch: str) -> AppRelease | None`：优先精确匹配 `arch`，若 macOS 无精确匹配则回退 `arch == "universal"`，在候选集中按 `parse_semver` 选最高版本；
  - `evaluate_update(current_version: str, latest: AppRelease | None) -> tuple[bool, bool]`：返回 `(has_update, force_update)`。

- [ ] **Step 4: 运行 pytest 验证通过**

Run: `cd /Users/huayuan/Workspace/Hetu_legacy/backend/v2 && uv run pytest tests/test_updates.py -v`
Expected: PASS

---

### Task 3: 后端更新路由、双鉴权与日志限流（TDD）

**Files:**
- Create: `v2/app/domains/updates/router.py`
- Modify: `v2/app/main.py:11-41`
- Test: `v2/tests/test_updates.py`

- [ ] **Step 1: 在 `v2/tests/test_updates.py` 补充 API 端到端测试**

覆盖：
1. 未携带 Token 或非 Admin 调用 `POST /api/v2/updates/releases` 返回 `401/403`；
2. 携带正确 `X-Release-Token` 可注册版本，重复 `(version, platform, arch, channel)` 返回 `409`；
3. 注册 `2.1.0` 后再补发 `2.0.5`，`GET /api/v2/updates/check?version=2.0.0&platform=windows&arch=x64` 仍返回 `2.1.0`（验证 SemVer 排序而非发布时间）；
4. 当前版本已是最新时返回 **HTTP 200** 且 `has_update=false, latest=null`；
5. 当 `current < min_version` 时 `force_update=true`；
6. macOS `arch=arm64` 无精确包时自动命中 `arch=universal`；
7. Admin 调用 `PATCH /api/v2/updates/releases/{id}` 将 `is_active=false` 后，检查接口自动回退到上一激活版本；
8. `POST /api/v2/updates/logs` 公开上报成功，超限触发 `429`，Admin 调用 `GET /api/v2/updates/logs` 可分页查询。

- [ ] **Step 2: 实现 `v2/app/domains/updates/router.py` 并在 `v2/app/main.py` 挂载**

- 双鉴权依赖 `require_release_publisher`：若请求头含 `X-Release-Token` 且 `settings.release_api_token` 非空且 `hmac.compare_digest` 相等则放行；否则回退到 `require_admin` JWT 校验；
- 日志上报限流：基于 Redis `INCR` + `EXPIRE 60`，单 IP 每分钟上限 30 次，超限返回 HTTP 429；
- 所有接口挂载前缀 `/api/v2/updates`。

- [ ] **Step 3: 运行后端测试 + ruff + pyright 全量验证**

Run:
```bash
cd /Users/huayuan/Workspace/Hetu_legacy/backend/v2
uv run pytest tests/test_updates.py -v
uv run ruff check app/domains/updates tests/test_updates.py app/main.py
uv run pyright app/domains/updates tests/test_updates.py
```
Expected: 全部测试 PASS，0 lint/type 错误。

---

### Task 4: Electron 主进程流式下载、SHA-256 强校验与安全安装

**Files:**
- Create: `hetu-scada-client/electron/updater.ts`
- Modify: `hetu-scada-client/electron/preload.ts`
- Modify: `hetu-scada-client/electron/main.ts`
- Modify: `hetu-scada-client/src/services/desktop.ts`

- [ ] **Step 1: 创建 `hetu-scada-client/electron/updater.ts`**

实现以下聚焦职责函数：
- `getAppInfo()` → `{ version: app.getVersion(), platform: getNormalizedPlatform(), arch: normalizeArch(process.arch) }`；
- `cleanupStaleUpdates()`：应用启动时异步清理 `userData/updates` 下超过 7 天的旧文件与残留 `.part`；
- `computeFileSha256(filePath: string): Promise<string>`：使用 `fs.createReadStream` + `crypto.createHash('sha256')` 流式计算摘要；
- `downloadUpdateWithVerify(params, onProgress)`:
  1. 维护单例 `activeController: AbortController | null`，若已有下载在进行则抛明确错误；
  2. 目标目录 `path.join(app.getPath('userData'), 'updates')`，目标文件名保留版本号；
  3. **缓存命中检查**：若正式文件已存在且 `computeFileSha256(finalPath) === expectedSha256`，直接上报 100% 进度并返回 `{ filePath: finalPath, sha256: expectedSha256, cached: true }`；
  4. 否则流式写入 `finalPath + '.part'`，同时流式喂入 `hash.update(chunk)`，按 150ms 节流调用 `onProgress({ downloaded, total, percent, speedBps })`；
  5. 下载完毕核对 `hash.digest('hex') === expectedSha256`：一致则 `fs.rename(partPath, finalPath)`；不一致或被取消/异常则 `fs.unlink(partPath)` 并抛错；
- `cancelActiveDownload()`：触发 `activeController?.abort()`；
- `launchInstallerAndQuit(filePath: string, onBeforeQuit: () => void)`:
  1. 校验文件存在；
  2. 调用 `onBeforeQuit()`（由 `main.ts` 置位 `allowCloseWithoutPrompt = true`）；
  3. `win32`：`spawn(filePath, [], { detached: true, stdio: 'ignore' }).unref()` 后 `app.quit()`；
  4. `darwin`：`await shell.openPath(filePath)` 并返回 `{ action: 'dmg_opened' }`（由前端引导用户拖入 Applications 后点击退出或手动退出）。

- [ ] **Step 2: 更新 `electron/preload.ts`、`electron/main.ts` 与 `src/services/desktop.ts`**

- `preload.ts` 新增 `onUpdateProgress(listener)`（订阅 `hetu:update-progress` 并返回清理函数）；
- `main.ts` 移除旧的简易 `downloadUpdateFile` / `installUpdateFile`，改为委托 `electron/updater.ts`，注册 `get_app_info`、`download_update`、`cancel_update_download`、`install_update`、`quit_for_update`；
- `desktop.ts` 导出强类型封装：`getAppInfo()`、`downloadUpdate()`、`cancelUpdateDownload()`、`installUpdate()`、`quitForUpdate()`、`onUpdateProgress()`。

- [ ] **Step 3: 运行 TypeScript 类型检查确认无误**

Run: `cd /Users/huayuan/Workspace/Hetu_legacy/hetu-scada-client && npm run build:check`
Expected: 0 TypeScript 错误，构建通过。

---

### Task 5: 客户端更新 API、Pinia 状态机与 Vitest 单元测试（TDD）

**Files:**
- Create: `hetu-scada-client/src/services/api/updates.ts`
- Create: `hetu-scada-client/src/stores/update.ts`
- Test: `hetu-scada-client/src/stores/__tests__/update.spec.ts`

- [ ] **Step 1: 创建 `src/services/api/updates.ts`**

定义 `ReleaseItem`、`UpdateCheckResponse`、`UpdateLogItem`、`ReleaseCreatePayload`、`ReleasePatchPayload` 与接口方法：
- `checkUpdate(params)` → `GET /api/v2/updates/check`（`skipAuth: true`）
- `reportUpdateLog(payload)` → `POST /api/v2/updates/logs`（`skipAuth: true`，失败静默忽略）
- `listReleases()` / `createRelease()` / `patchRelease()` / `deleteRelease()` / `listUpdateLogs()`（Admin 管理接口）

- [ ] **Step 2: 编写 `src/stores/__tests__/update.spec.ts` 失败测试**

覆盖：
1. 检查到可选更新 → 状态变为 `available`，`isForced=false`，调用 `dismissCurrentVersion()` 后 `showBadge=false`；
2. 检查到强制更新 → `isForced=true`、`dialogVisible=true`，`dismissCurrentVersion()` 无法关闭；
3. 下载 → 校验 → 准备安装状态流转与进度更新；
4. 下载失败 / SHA-256 校验失败 → 状态变为 `error`，保留 `errorMessage`，并上报 `failed` 日志；
5. 浏览器降级模式下 `startDownload()` 直接打开 `download_url` 而不调用 Electron IPC。

- [ ] **Step 3: 实现 `src/stores/update.ts`**

实现完整状态机 `idle | checking | up_to_date | available | downloading | verifying | ready_to_install | installing | error`，维护持久化匿名 `deviceId`（`localStorage`），支持 6 小时周期静默检查 `startPeriodicCheck()` / `stopPeriodicCheck()`。

- [ ] **Step 4: 运行 Vitest 验证全部通过**

Run: `cd /Users/huayuan/Workspace/Hetu_legacy/hetu-scada-client && npm run test`
Expected: 全部测试 PASS。

---

### Task 6: 客户端更新 UI、登录前拦截、顶栏入口与 Admin 版本发布页签

**Files:**
- Create: `hetu-scada-client/src/modules/updates/UpdateDialog.vue`
- Modify: `hetu-scada-client/src/modules/auth/LoginView.vue`
- Modify: `hetu-scada-client/src/layouts/AppShell.vue`
- Create: `hetu-scada-client/src/modules/admin/ReleaseManagerTab.vue`
- Modify: `hetu-scada-client/src/modules/admin/`（挂载新页签）

- [ ] **Step 1: 实现 `UpdateDialog.vue`（PrimeVue v4 Dialog）**

- 当 `isForced=true` 时禁用右上角关闭按钮、ESC 与遮罩点击关闭；
- 展示当前版本 → 目标版本、安装包大小、更新日志内容；
- 下载中展示 PrimeVue `ProgressBar`、已下载/总大小、实时速率与“取消下载”按钮；
- `ready_to_install` 展示“立即退出并安装”（Windows）或“打开安装包并查看指引”（macOS）；
- `error` 态展示明确错误原因 + “重试下载”与“使用浏览器手动下载”双兜底按钮。

- [ ] **Step 2: 接入 `LoginView.vue` 与 `AppShell.vue`**

- `LoginView.vue`：`onMounted` 静默调用 `updateStore.checkForUpdate()`；若 `isForced=true` 自动弹出强制更新弹窗并禁用登录提交；可选更新仅在页脚显示轻量版本提示；
- `AppShell.vue`：`onMounted` 启动 6 小时后台静默检查；顶栏显示当前版本号、手动“检查更新”按钮及有新版本时的低干扰徽章，挂载 `<UpdateDialog />`。

- [ ] **Step 3: 实现 Admin “版本发布”管理页签 `ReleaseManagerTab.vue`**

- 版本列表（版本、平台/架构、通道、大小、激活开关、强制开关、最低版本、发布时间、操作）；
- 一键切换 `is_active` 实现秒级回滚；弹窗支持手动登记新版本与编辑 `force_update`/`min_version`/`release_notes`；
- 下方或子页签展示近期客户端更新日志（支持按状态 `failed` 筛选）。

- [ ] **Step 4: 运行前端类型检查与测试**

Run: `cd /Users/huayuan/Workspace/Hetu_legacy/hetu-scada-client && npm run build:check && npm run test`
Expected: 构建与测试全部通过。

---

### Task 7: GitHub Actions 自动发布流水线改造

**Files:**
- Modify: `hetu-scada-client/.github/workflows/build-windows.yml`
- Modify: `hetu-scada-client/.github/workflows/build-macos.yml`

- [ ] **Step 1: 改造 `build-windows.yml`**

1. 计算安装包 `sha256`（PowerShell `Get-FileHash -Algorithm SHA256` 转小写）与 `file_size`（字节）；
2. 上传 OSS 路径规范为 `releases/windows/x64/${version}/${fileName}`；
3. 调用 `POST ${UPDATE_API_BASE_URL}/api/v2/updates/releases`，请求头携带 `X-Release-Token: ${{ secrets.RELEASE_API_TOKEN }}`，请求体包含 `version`, `channel`, `platform: "windows"`, `arch: "x64"`, `download_url`, `sha256`, `file_size`, `release_notes`。

- [ ] **Step 2: 改造 `build-macos.yml`**

1. 计算 `.dmg` 的 `sha256`（`shasum -a 256`）与 `file_size`（`stat -f%z`）；
2. 按实际构建架构（`arm64` / `x64`）上传 OSS `releases/macos/${arch}/${version}/${fileName}`；
3. 携带 `X-Release-Token` 注册到 `POST ${UPDATE_API_BASE_URL}/api/v2/updates/releases`。

- [ ] **Step 3: 人工核对 Workflow YAML 语法与 Secrets 清单**

确认所需 GitHub Secrets 清单完整：`OSS_ENDPOINT`、`OSS_BUCKET_NAME`、`OSS_ACCESS_KEY_ID`、`OSS_ACCESS_KEY_SECRET`、`UPDATE_API_BASE_URL`、`RELEASE_API_TOKEN`。

---

## 计划外说明（下一份计划）
本计划完成后，V2 将具备完整的客户端自更新闭环。紧接着我们再制定 **Plan 2：V1 → V2 双活共存迁移脚本与部署编排计划**（`bootstrap.py`、`migrate_from_v1.py`、共存版 `prometheus.yml`、`docker-compose.v2.yml`、Nginx 分流模板）。
