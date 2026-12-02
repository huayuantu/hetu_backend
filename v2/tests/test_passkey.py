from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.existing import SysUser
from app.models.v2_tables import AuthPasskeyCredential


@pytest.mark.asyncio
async def test_passkey_login_options_stores_challenge_with_ttl(
    api_client: AsyncClient,
    fake_redis: Any,
    seed_user: SysUser,
) -> None:
    resp = await api_client.post(
        "/api/v2/auth/passkey/login/options",
        json={"identifier": seed_user.username},
    )
    assert resp.status_code == 200
    body = resp.json()
    challenge_id = body["challenge_id"]
    assert body["options"]["rpId"] == "localhost"
    assert body["options"]["challenge"]

    ttl = await fake_redis.ttl(f"auth:webauthn:login:{challenge_id}")
    assert 0 < ttl <= 120


@pytest.mark.asyncio
async def test_passkey_verify_rejects_expired_or_unknown_challenge(
    api_client: AsyncClient,
) -> None:
    resp = await api_client.post(
        "/api/v2/auth/passkey/login/verify",
        json={"challenge_id": "non-existent", "credential": {"id": "abc"}},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_passkey_register_options_and_device_management(
    api_client: AsyncClient,
    test_db: AsyncSession,
    seed_user: SysUser,
) -> None:
    login_resp = await api_client.post(
        "/api/v2/auth/login",
        json={"identifier": seed_user.username, "password": "HetuPass#2026"},
    )
    headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

    opt_resp = await api_client.post("/api/v2/auth/passkey/register/options", headers=headers)
    assert opt_resp.status_code == 200
    opt_body = opt_resp.json()
    assert opt_body["challenge_id"]
    assert opt_body["options"]["rp"]["id"] == "localhost"
    assert opt_body["options"]["user"]["name"] == seed_user.username

    # Seed a passkey record to verify list & delete endpoints
    cred = AuthPasskeyCredential(
        user_id=seed_user.id,
        credential_id=b"cred-123",
        public_key=b"pubkey-123",
        sign_count=1,
        device_name="ControlRoom-Mac",
    )
    test_db.add(cred)
    await test_db.commit()
    await test_db.refresh(cred)

    list_resp = await api_client.get("/api/v2/auth/passkeys", headers=headers)
    assert list_resp.status_code == 200
    items = list_resp.json()
    assert len(items) == 1
    assert items[0]["device_name"] == "ControlRoom-Mac"

    del_resp = await api_client.delete(f"/api/v2/auth/passkeys/{cred.id}", headers=headers)
    assert del_resp.status_code == 200

    list_after = await api_client.get("/api/v2/auth/passkeys", headers=headers)
    assert list_after.json() == []
