import pytest
from httpx import AsyncClient

from app.models.existing import SysUser


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["operator1", "13800138000", "operator1@hetu.tech"])
async def test_login_supports_username_mobile_and_email(
    api_client: AsyncClient,
    seed_user: SysUser,
    identifier: str,
) -> None:
    resp = await api_client.post(
        "/api/v2/auth/login",
        json={"identifier": identifier, "password": "HetuPass#2026", "device_info": "Win10-Desk"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "Bearer"
    assert body["user"]["username"] == seed_user.username
    assert body["has_passkey"] is False
    assert body["access_token"]
    assert body["refresh_token"]

    me_resp = await api_client.get(
        "/api/v2/auth/me",
        headers={"Authorization": f"Bearer {body['access_token']}"},
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["mobile"] == "13800138000"


@pytest.mark.asyncio
async def test_login_locks_after_five_wrong_passwords(
    api_client: AsyncClient,
    seed_user: SysUser,
) -> None:
    for expected_remaining in [4, 3, 2, 1]:
        resp = await api_client.post(
            "/api/v2/auth/login",
            json={"identifier": seed_user.username, "password": "wrong"},
        )
        assert resp.status_code == 401
        assert resp.json()["detail"]["remaining_attempts"] == expected_remaining

    locked_resp = await api_client.post(
        "/api/v2/auth/login",
        json={"identifier": seed_user.username, "password": "wrong"},
    )
    assert locked_resp.status_code == 429
    assert locked_resp.json()["detail"]["retry_after_seconds"] > 0

    # Even correct password is rejected while locked
    still_locked = await api_client.post(
        "/api/v2/auth/login",
        json={"identifier": seed_user.username, "password": "HetuPass#2026"},
    )
    assert still_locked.status_code == 429


@pytest.mark.asyncio
async def test_refresh_token_rotation_and_logout(
    api_client: AsyncClient,
    seed_user: SysUser,
) -> None:
    login_resp = await api_client.post(
        "/api/v2/auth/login",
        json={"identifier": seed_user.username, "password": "HetuPass#2026"},
    )
    old_refresh = login_resp.json()["refresh_token"]

    refreshed = await api_client.post(
        "/api/v2/auth/refresh",
        json={"refresh_token": old_refresh},
    )
    assert refreshed.status_code == 200
    new_refresh = refreshed.json()["refresh_token"]
    assert new_refresh != old_refresh

    # Old refresh token must be rejected after rotation
    reused = await api_client.post(
        "/api/v2/auth/refresh",
        json={"refresh_token": old_refresh},
    )
    assert reused.status_code == 401

    # Logout revokes new refresh token
    logout_resp = await api_client.post(
        "/api/v2/auth/logout",
        json={"refresh_token": new_refresh},
    )
    assert logout_resp.status_code == 200

    after_logout = await api_client.post(
        "/api/v2/auth/refresh",
        json={"refresh_token": new_refresh},
    )
    assert after_logout.status_code == 401
