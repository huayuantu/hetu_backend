import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest.mark.asyncio
async def test_capabilities_endpoint_returns_modern_auth_and_ws() -> None:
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
    assert isinstance(body["serverTime"], int)
