import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.domains.updates.service import compare_semver, validate_download_url
from app.models.existing import SysUser

VALID_SHA256 = "a" * 64
VALID_OSS_URL = (
    "https://hetu-scada.oss-cn-shanghai.aliyuncs.com/"
    "releases/windows/x64/2.1.0/HetuSCADA_2.1.0_x64-setup.exe"
)


def test_compare_semver_ordering() -> None:
    assert compare_semver("2.0.0", "2.1.0") == -1
    assert compare_semver("2.1.0-beta.1", "2.1.0") == -1
    assert compare_semver("2.1.0-beta.2", "2.1.0-beta.10") == -1
    assert compare_semver("2.1.0", "2.1.0") == 0
    assert compare_semver("2.2.0", "2.1.9") == 1


def test_validate_download_url_whitelist() -> None:
    validate_download_url(VALID_OSS_URL)
    validate_download_url("http://127.0.0.1:8080/installer.exe")

    with pytest.raises(ValueError, match="白名单"):
        validate_download_url("https://evil.example.com/malware.exe")

    with pytest.raises(ValueError, match="HTTPS"):
        validate_download_url("http://hetu-scada.oss-cn-shanghai.aliyuncs.com/a.exe")


@pytest.mark.asyncio
async def test_release_auth_semver_rollback_and_logs(
    api_client: AsyncClient,
    test_db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "release_api_token", "super-secret-ci-token-32bytes-minimum")

    await test_db.execute(
        text(
            "CREATE TABLE IF NOT EXISTS sys_role ("
            "id INTEGER PRIMARY KEY, code VARCHAR(64) NOT NULL, status INTEGER DEFAULT 1)"
        )
    )
    await test_db.execute(
        text(
            "CREATE TABLE IF NOT EXISTS sys_user_roles ("
            "user_id INTEGER NOT NULL, role_id INTEGER NOT NULL)"
        )
    )
    await test_db.execute(text("INSERT INTO sys_role (id, code, status) VALUES (1, 'ADMIN', 1)"))

    admin_user = SysUser(
        id=99,
        username="admin",
        password=hash_password("AdminPass#2026"),
        nickname="系统管理员",
        status=1,
    )
    readonly_user = SysUser(
        id=100,
        username="viewer1",
        password=hash_password("ViewerPass#2026"),
        nickname="值班只读",
        status=1,
    )
    test_db.add_all([admin_user, readonly_user])
    await test_db.commit()

    admin_token = create_access_token(admin_user.id, admin_user.username, ["admin"])
    readonly_token = create_access_token(readonly_user.id, readonly_user.username, ["readonly"])

    payload_210 = {
        "version": "2.1.0",
        "channel": "stable",
        "platform": "windows",
        "arch": "x64",
        "download_url": VALID_OSS_URL,
        "sha256": VALID_SHA256,
        "file_size": 84512768,
        "release_notes": "正式版 2.1.0",
        "min_version": "2.0.5",
        "force_update": False,
    }

    # 1. 未认证 / 错误令牌 / 非管理员均拒绝发布
    resp_unauth = await api_client.post("/api/v2/updates/releases", json=payload_210)
    assert resp_unauth.status_code == 401

    resp_bad_ci = await api_client.post(
        "/api/v2/updates/releases",
        json=payload_210,
        headers={"X-Release-Token": "wrong-token"},
    )
    assert resp_bad_ci.status_code == 401

    resp_readonly = await api_client.post(
        "/api/v2/updates/releases",
        json=payload_210,
        headers={"Authorization": f"Bearer {readonly_token}"},
    )
    assert resp_readonly.status_code == 403

    # 2. 携带合法 CI X-Release-Token 注册 2.1.0 成功，重复提交 409
    resp_create = await api_client.post(
        "/api/v2/updates/releases",
        json=payload_210,
        headers={"X-Release-Token": "super-secret-ci-token-32bytes-minimum"},
    )
    assert resp_create.status_code == 201
    rel_210_id = resp_create.json()["id"]

    resp_dup = await api_client.post(
        "/api/v2/updates/releases",
        json=payload_210,
        headers={"X-Release-Token": "super-secret-ci-token-32bytes-minimum"},
    )
    assert resp_dup.status_code == 409

    # 3. 补发旧版 2.0.8，检查更新仍应按 SemVer 返回 2.1.0
    payload_208 = {
        **payload_210,
        "version": "2.0.8",
        "download_url": (
            "https://hetu-scada.oss-cn-shanghai.aliyuncs.com/"
            "releases/windows/x64/2.0.8/HetuSCADA_2.0.8_x64-setup.exe"
        ),
        "min_version": None,
        "release_notes": "补发旧版 2.0.8",
    }
    resp_208 = await api_client.post(
        "/api/v2/updates/releases",
        json=payload_208,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp_208.status_code == 201

    # 低于 min_version (2.0.5) 触发强制更新
    check_force = await api_client.get(
        "/api/v2/updates/check",
        params={"version": "2.0.0", "platform": "windows", "arch": "x64"},
    )
    assert check_force.status_code == 200
    body_force = check_force.json()
    assert body_force["has_update"] is True
    assert body_force["force_update"] is True
    assert body_force["latest"]["version"] == "2.1.0"

    # 高于 min_version 但低于 latest 为可选更新
    check_opt = await api_client.get(
        "/api/v2/updates/check",
        params={"version": "2.0.6", "platform": "windows", "arch": "x64"},
    )
    assert check_opt.status_code == 200
    assert check_opt.json()["has_update"] is True
    assert check_opt.json()["force_update"] is False

    # 已是最新仍返回 HTTP 200
    check_latest = await api_client.get(
        "/api/v2/updates/check",
        params={"version": "2.1.0", "platform": "windows", "arch": "x64"},
    )
    assert check_latest.status_code == 200
    assert check_latest.json()["has_update"] is False
    assert check_latest.json()["latest"] is None

    # 4. 管理员停用 2.1.0（一键回滚），检查自动回退到 2.0.8
    patch_resp = await api_client.patch(
        f"/api/v2/updates/releases/{rel_210_id}",
        json={"is_active": False},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["is_active"] is False

    check_after_rollback = await api_client.get(
        "/api/v2/updates/check",
        params={"version": "2.0.0", "platform": "windows", "arch": "x64"},
    )
    assert check_after_rollback.status_code == 200
    assert check_after_rollback.json()["latest"]["version"] == "2.0.8"

    # 5. macOS arm64 自动回退 universal
    mac_payload = {
        "version": "2.2.0",
        "channel": "stable",
        "platform": "macos",
        "arch": "universal",
        "download_url": (
            "https://hetu-scada.oss-cn-shanghai.aliyuncs.com/"
            "releases/macos/universal/2.2.0/HetuSCADA_2.2.0_universal.dmg"
        ),
        "sha256": "b" * 64,
        "file_size": 90000000,
    }
    resp_mac = await api_client.post(
        "/api/v2/updates/releases",
        json=mac_payload,
        headers={"X-Release-Token": "super-secret-ci-token-32bytes-minimum"},
    )
    assert resp_mac.status_code == 201

    check_mac = await api_client.get(
        "/api/v2/updates/check",
        params={"version": "2.0.0", "platform": "macos", "arch": "arm64"},
    )
    assert check_mac.status_code == 200
    assert check_mac.json()["has_update"] is True
    assert check_mac.json()["latest"]["arch"] == "universal"

    # 6. 客户端日志上报与管理员查看
    log_resp = await api_client.post(
        "/api/v2/updates/logs",
        json={
            "client_version": "2.0.0",
            "target_version": "2.1.0",
            "platform": "windows",
            "arch": "x64",
            "status": "failed",
            "error_message": "SHA-256 校验失败",
            "device_id": "dev-001",
        },
    )
    assert log_resp.status_code == 201

    list_logs = await api_client.get(
        "/api/v2/updates/logs",
        params={"status": "failed"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert list_logs.status_code == 200
    assert len(list_logs.json()) == 1
    assert list_logs.json()[0]["device_id"] == "dev-001"
