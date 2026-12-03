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


@pytest.mark.integration
@pytest.mark.asyncio
async def test_analytics_promql_escape_manual_tz_and_readonly_presets(
    api_client: AsyncClient,
    test_db: AsyncSession,
    seed_user: SysUser,
) -> None:
    from datetime import date, datetime

    from app.domains.analytics.router import LOCAL_TZ
    from app.models.v2_tables import ScadaManualEntry

    site = ScadaSite(id=2, name="2号站", status=1)
    mod = ScadaModule(
        id=20, name="PLC", module_number="M020", module_secret="s", module_url="http://x", site_id=2
    )
    v_special = ScadaVariable(
        id=201,
        name="COD(出水)+1.0",
        type="FLOAT",
        rw=False,
        module_id=20,
        meta={"unit": "mg/L"},
    )
    v_manual = ScadaVariable(
        id=202,
        name="LEDGER_COD_OUT",
        details="出水 COD",
        type="F",
        rw=False,
        local=True,
        module_id=20,
        meta={"unit": "mg/L"},
    )
    entry = ScadaManualEntry(
        site_id=2,
        variable_id=202,
        entry_date=date(2026, 12, 2),
        shift="daily",
        value=42.5,
        text_value="",
    )
    test_db.add_all([site, mod, v_special, v_manual, entry])
    await test_db.commit()

    captured_queries: list[str] = []

    class CapturingPromClient:
        async def query_range(
            self, query: str, start: int, end: int, step: int
        ) -> list[dict[str, Any]]:
            captured_queries.append(query)
            return [
                {
                    "metric": {"name": "COD(出水)+1.0"},
                    "values": [[start, "38.5"]],
                }
            ]

    app.dependency_overrides[get_prom_client] = lambda: CapturingPromClient()

    # 普通只读用户也可保存/删除个人查询模板
    readonly_token = create_access_token(
        user_id=seed_user.id, username=seed_user.username, roles=["readonly"]
    )
    headers = {"Authorization": f"Bearer {readonly_token}"}

    # 北京时间 2026-12-02 00:00 ~ 23:59
    start_ts = int(datetime(2026, 12, 2, 0, 0, tzinfo=LOCAL_TZ).timestamp())
    end_ts = int(datetime(2026, 12, 2, 23, 59, tzinfo=LOCAL_TZ).timestamp())

    resp = await api_client.post(
        "/api/v2/sites/2/analytics/query",
        headers=headers,
        json={"variable_ids": [201, 202], "start_time": start_ts, "end_time": end_ts, "step": 300},
    )
    assert resp.status_code == 200
    assert len(captured_queries) == 1
    assert captured_queries[0] == 'grm_M020_gauge{name=~"COD\\\\(出水\\\\)\\\\+1\\\\.0"}'

    by_id = {item["variable_id"]: item for item in resp.json()}
    assert by_id[201]["unit"] == "mg/L"
    assert by_id[201]["is_manual"] is False
    assert by_id[202]["variable_name"] == "出水 COD"
    assert by_id[202]["unit"] == "mg/L"
    assert by_id[202]["is_manual"] is True
    expected_manual_ts = int(datetime(2026, 12, 2, 12, 0, tzinfo=LOCAL_TZ).timestamp())
    assert by_id[202]["points"] == [{"timestamp": expected_manual_ts, "value": 42.5}]

    # 精确到秒的闭区间，区间外的班次也不能参与摘要。
    for start_offset, end_offset, included in [
        (-3600, -1, False),
        (1, 3600, False),
        (0, 1, True),
        (-1, 0, True),
    ]:
        response = await api_client.post(
            "/api/v2/sites/2/analytics/query",
            headers=headers,
            json={
                "variable_ids": [202],
                "start_time": expected_manual_ts + start_offset,
                "end_time": expected_manual_ts + end_offset,
            },
        )
        assert response.status_code == 200
        series = response.json()[0]
        assert series["points"] == (by_id[202]["points"] if included else [])
        assert series["summary"]["sample_count"] == int(included)
        assert series["summary"]["avg"] == (42.5 if included else None)

    # 只读用户 CRUD 个人模板
    custom_range = f"custom:{start_ts}:{end_ts}"
    create_resp = await api_client.post(
        "/api/v2/sites/2/analytics/presets",
        headers=headers,
        json={
            "name": "我的模板",
            "variable_ids": [201],
            "time_range": custom_range,
            "step": "900s",
        },
    )
    assert create_resp.status_code == 201
    saved = await api_client.get("/api/v2/sites/2/analytics/presets", headers=headers)
    assert saved.json()[0]["time_range"] == custom_range
    pid = create_resp.json()["id"]
    del_resp = await api_client.delete(f"/api/v2/sites/2/analytics/presets/{pid}", headers=headers)
    assert del_resp.status_code == 200
