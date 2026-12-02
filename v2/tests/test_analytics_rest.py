from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.domains.analytics.router import get_prom_client
from app.main import app
from app.models.existing import ScadaModule, ScadaSite, ScadaVariable, SysUser


class FakePromClient:
    async def query_range(
        self, query: str, start: int, end: int, step: int
    ) -> list[dict[str, Any]]:
        return [
            {
                "metric": {"name": "COD"},
                "values": [[start, "30.0"], [start + step, "40.0"], [end, "35.0"]],
            },
            {
                "metric": {"name": "DO1"},
                "values": [[start, "2.0"], [start + step, "1.2"], [end, "1.6"]],
            },
        ]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_analytics_query_summary_and_presets_crud(
    api_client: AsyncClient,
    test_db: AsyncSession,
    seed_user: SysUser,
) -> None:
    site = ScadaSite(id=1, name="1号站", status=1)
    mod = ScadaModule(
        id=10, name="PLC", module_number="M010", module_secret="s", module_url="http://x", site_id=1
    )
    v1 = ScadaVariable(id=101, name="COD", type="FLOAT", rw=False, module_id=10)
    v2 = ScadaVariable(id=102, name="DO1", type="FLOAT", rw=False, module_id=10)
    test_db.add_all([site, mod, v1, v2])
    await test_db.commit()

    app.dependency_overrides[get_prom_client] = lambda: FakePromClient()
    token = create_access_token(
        user_id=seed_user.id, username=seed_user.username, roles=["operator"]
    )
    headers = {"Authorization": f"Bearer {token}"}

    # 401 guard
    assert (
        await api_client.post(
            "/api/v2/sites/1/analytics/query",
            json={"variable_ids": [101], "start_time": 1000, "end_time": 2000, "step": 60},
        )
    ).status_code == 401

    # 400 when start >= end
    bad_range = await api_client.post(
        "/api/v2/sites/1/analytics/query",
        headers=headers,
        json={"variable_ids": [101], "start_time": 2000, "end_time": 1000, "step": 60},
    )
    assert bad_range.status_code == 400

    # 404 when variable does not belong to site
    bad_var = await api_client.post(
        "/api/v2/sites/1/analytics/query",
        headers=headers,
        json={"variable_ids": [999], "start_time": 1000, "end_time": 2000, "step": 60},
    )
    assert bad_var.status_code == 404

    # Happy path with summary stats
    q_resp = await api_client.post(
        "/api/v2/sites/1/analytics/query",
        headers=headers,
        json={"variable_ids": [101, 102], "start_time": 1000, "end_time": 1120, "step": 60},
    )
    assert q_resp.status_code == 200
    series = {s["variable_name"]: s for s in q_resp.json()}
    assert series["COD"]["summary"] == {
        "avg": 35.0,
        "min": 30.0,
        "max": 40.0,
        "latest": 35.0,
        "sample_count": 3,
    }
    assert series["DO1"]["summary"]["min"] == 1.2

    # Presets CRUD
    create_resp = await api_client.post(
        "/api/v2/sites/1/analytics/presets",
        headers=headers,
        json={"name": "出水三项", "variable_ids": [101, 102], "time_range": "24h", "step": "5m"},
    )
    assert create_resp.status_code == 201
    preset_id = create_resp.json()["id"]

    list_resp = await api_client.get("/api/v2/sites/1/analytics/presets", headers=headers)
    assert len(list_resp.json()) == 1
    assert list_resp.json()[0]["name"] == "出水三项"

    del_resp = await api_client.delete(
        f"/api/v2/sites/1/analytics/presets/{preset_id}", headers=headers
    )
    assert del_resp.status_code == 200
    assert (await api_client.get("/api/v2/sites/1/analytics/presets", headers=headers)).json() == []
