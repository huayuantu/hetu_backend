import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.portal.router import LEAD_RATE_LIMIT
from app.models.v2_tables import PortalDemoLead


@pytest.mark.asyncio
async def test_create_portal_lead_persists_to_db(
    api_client: AsyncClient,
    test_db: AsyncSession,
) -> None:
    resp = await api_client.post(
        "/api/v2/portal/leads",
        json={
            "org_name": "  生态农牧环保站  ",
            "contact": "  张工 13800138000 ",
            "note": " 汇川 H5U + 2 座猪场污水站 ",
        },
        headers={"X-Forwarded-For": "203.0.113.10", "User-Agent": "pytest-agent"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["org_name"] == "生态农牧环保站"
    assert data["contact"] == "张工 13800138000"
    assert data["note"] == "汇川 H5U + 2 座猪场污水站"
    assert data["status"] == "new"
    assert data["source_host"] == "hetu.xinhong.tech"

    row = (
        await test_db.execute(select(PortalDemoLead).where(PortalDemoLead.id == data["id"]))
    ).scalar_one()
    assert row.client_ip == "203.0.113.10"
    assert row.user_agent == "pytest-agent"


@pytest.mark.asyncio
async def test_create_portal_lead_validation_error(api_client: AsyncClient) -> None:
    resp = await api_client.post(
        "/api/v2/portal/leads",
        json={"org_name": " ", "contact": "12"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_portal_lead_rate_limited(api_client: AsyncClient) -> None:
    headers = {"X-Forwarded-For": "198.51.100.77"}
    for i in range(LEAD_RATE_LIMIT):
        resp = await api_client.post(
            "/api/v2/portal/leads",
            json={"org_name": f"猪场站点{i}", "contact": f"1390000000{i}"},
            headers=headers,
        )
        assert resp.status_code == 201

    blocked = await api_client.post(
        "/api/v2/portal/leads",
        json={"org_name": "超限站点", "contact": "13900000099"},
        headers=headers,
    )
    assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_list_portal_leads_requires_admin(api_client: AsyncClient) -> None:
    resp = await api_client.get("/api/v2/portal/leads")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_portal_static_index_served(api_client: AsyncClient) -> None:
    resp = await api_client.get("/portal/")
    assert resp.status_code == 200
    assert "河图" in resp.text
    assert "text/html" in resp.headers.get("content-type", "")
