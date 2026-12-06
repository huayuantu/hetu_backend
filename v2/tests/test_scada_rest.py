import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.collector.health import module_configuration_version, record_module_health
from app.core.security import create_access_token
from app.models.existing import (
    ScadaGraph,
    ScadaModule,
    ScadaSite,
    ScadaSiteVideoSource,
    ScadaVariable,
    SysUser,
)


async def _seed_scada_data(db: AsyncSession) -> None:
    site = ScadaSite(id=1, name="1号养殖污水站", contact="张工", mobile="13900000000", status=1)
    mod = ScadaModule(
        id=10,
        name="主PLC",
        module_number="M010",
        module_secret="sec",
        module_url="http://yunplc.com",
        site_id=1,
    )
    vars_list = [
        ScadaVariable(
            id=101, name="出水COD", type="FLOAT", group="水质", rw=False, pulse=False, module_id=10
        ),
        ScadaVariable(
            id=102,
            name="1#鼓风机启动",
            type="BOOL",
            group="设备",
            rw=True,
            pulse=True,
            module_id=10,
        ),
    ]
    graph = ScadaGraph(
        id=26, name="A/O工艺总图", status=1, data='{"objects":[]}', order=1, site_id=1
    )
    video = ScadaSiteVideoSource(
        id=5,
        site_id=1,
        device_id="CAM-01",
        device_type="IPC",
        channel="1",
        status=1,
        source_type="YS",
    )
    db.add_all([site, mod, *vars_list, graph, video])
    await db.commit()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_scada_endpoints_require_auth(api_client: AsyncClient) -> None:
    for path in [
        "/api/v2/sites",
        "/api/v2/sites/1/variables",
        "/api/v2/sites/1/graphs",
        "/api/v2/sites/1/collection-health",
    ]:
        resp = await api_client.get(path)
        assert resp.status_code == 401


@pytest.mark.integration
@pytest.mark.asyncio
async def test_scada_sites_variables_graphs_videos_and_cards(
    api_client: AsyncClient,
    test_db: AsyncSession,
    seed_user: SysUser,
) -> None:
    await _seed_scada_data(test_db)
    token = create_access_token(
        user_id=seed_user.id, username=seed_user.username, roles=["operator"]
    )
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Sites list with variable_count
    sites_resp = await api_client.get("/api/v2/sites", headers=headers)
    assert sites_resp.status_code == 200
    sites = sites_resp.json()
    assert len(sites) == 1
    assert sites[0]["name"] == "1号养殖污水站"
    assert sites[0]["variable_count"] == 2

    # 2. Variables with group & keyword filter
    vars_resp = await api_client.get(
        "/api/v2/sites/1/variables", params={"group": "设备", "keywords": "风机"}, headers=headers
    )
    assert vars_resp.status_code == 200
    v_items = vars_resp.json()
    assert len(v_items) == 1
    assert v_items[0]["pulse"] is True
    assert v_items[0]["rw"] is True

    # 3. Graphs list, get & update
    graphs_resp = await api_client.get("/api/v2/sites/1/graphs", headers=headers)
    assert graphs_resp.status_code == 200
    assert graphs_resp.json()[0]["id"] == 26

    put_resp = await api_client.put(
        "/api/v2/sites/1/graphs/26",
        headers=headers,
        json={"data": '{"objects":[{"type":"NumberWidget"}]}'},
    )
    assert put_resp.status_code == 200
    assert "NumberWidget" in put_resp.json()["data"]

    # 404 for unknown graph
    not_found = await api_client.get("/api/v2/sites/1/graphs/999", headers=headers)
    assert not_found.status_code == 404

    # 4. Videos
    vid_resp = await api_client.get("/api/v2/sites/1/videos", headers=headers)
    assert vid_resp.status_code == 200
    assert vid_resp.json()[0]["device_id"] == "CAM-01"

    # 5. Dashboard cards save & read
    save_cards = await api_client.put(
        "/api/v2/sites/1/dashboard/cards",
        headers=headers,
        json={
            "cards": [
                {
                    "variable_id": 101,
                    "variable_name": "出水COD",
                    "title": "出水 COD 在线",
                    "card_type": "number",
                    "config": {"unit": "mg/L", "precision": 2},
                    "position": 0,
                }
            ]
        },
    )
    assert save_cards.status_code == 200
    list_cards = await api_client.get("/api/v2/sites/1/dashboard/cards", headers=headers)
    assert list_cards.status_code == 200
    assert len(list_cards.json()) == 1
    assert list_cards.json()[0]["title"] == "出水 COD 在线"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_collection_health_reports_module_status_and_last_success(
    api_client: AsyncClient,
    test_db: AsyncSession,
    fake_redis: Any,
    seed_user: SysUser,
) -> None:
    site = ScadaSite(id=1, name="丰化测试站", status=1)
    empty_site = ScadaSite(id=2, name="未配置站点", status=1)
    test_db.add_all([site, empty_site])
    updated_at = datetime.now(UTC) - timedelta(minutes=5)
    version = module_configuration_version(updated_at)
    for module_id, name, protocol, enabled in [
        (10, "主 PLC", "grm", True),
        (11, "出水 HTTP", "http", True),
        (12, "推送仪表", "mqtt", True),
        (13, "备用模块", "grm", False),
        (14, "台账模块", "grm", True),
    ]:
        test_db.add(
            ScadaModule(
                id=module_id,
                name=name,
                site_id=1,
                module_number=f"M{module_id}",
                module_secret="sec",
                module_url="http://example.test",
                protocol=protocol,
                enabled=enabled,
                poll_interval_seconds=5,
                updated_at=updated_at,
            )
        )
        test_db.add(
            ScadaVariable(
                id=module_id + 100,
                module_id=module_id,
                name="DO",
                type="FLOAT",
                local=module_id == 14,
            )
        )
    await test_db.commit()

    now = int(time.time())
    # A failed read changes the status while retaining the last successful read.
    await record_module_health(fake_redis, 1, 10, now - 2, 1, version)
    await record_module_health(fake_redis, 1, 11, now - 4, 1, version)
    await record_module_health(fake_redis, 1, 11, now - 1, 0, version)
    await record_module_health(fake_redis, 1, 12, now - 90, 1, version)
    await record_module_health(fake_redis, 1, 13, now - 1, 1, version)

    token = create_access_token(seed_user.id, seed_user.username, roles=["readonly"])
    headers = {"Authorization": f"Bearer {token}"}
    path = "/api/v2/sites/1/collection-health"
    resp = await api_client.get(path, headers=headers)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "degraded"
    assert payload["healthy_modules"] == 1
    assert payload["monitored_modules"] == 3
    by_id = {m["id"]: m for m in payload["modules"]}
    assert {mid: m["status"] for mid, m in by_id.items()} == {
        10: "healthy",
        11: "failed",
        12: "waiting",
        13: "disabled",
        14: "unconfigured",
    }
    assert by_id[11]["last_report_at"] == now - 1
    assert by_id[11]["last_success_at"] == now - 4
    assert by_id[12]["last_success_at"] == now - 90
    assert by_id[14]["point_count"] == 0

    await record_module_health(fake_redis, 1, 10, now - 90, 1, version)
    stale = (await api_client.get(path, headers=headers)).json()
    assert stale["status"] == "failed"
    assert stale["modules"][0]["status"] == "stale"
    assert stale["modules"][0]["last_success_at"] == now - 90

    empty = await api_client.get("/api/v2/sites/2/collection-health", headers=headers)
    assert empty.json() == {
        "status": "unconfigured",
        "healthy_modules": 0,
        "monitored_modules": 0,
        "modules": [],
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_toggle_module_keeps_configuration_and_waits_for_new_report(
    api_client: AsyncClient,
    test_db: AsyncSession,
    fake_redis: Any,
    seed_user: SysUser,
) -> None:
    await _seed_scada_data(test_db)
    mod = await test_db.get(ScadaModule, 10)
    assert mod is not None
    mod.config = {"example_setting": True}
    original_version = module_configuration_version(mod.updated_at)
    last_success = int(time.time())
    await test_db.execute(text("CREATE TABLE sys_role (id INTEGER, code TEXT, status INTEGER)"))
    await test_db.execute(text("CREATE TABLE sys_user_roles (user_id INTEGER, role_id INTEGER)"))
    await test_db.commit()
    await record_module_health(fake_redis, 1, 10, last_success, 2, original_version)

    headers = {
        "Authorization": f"Bearer {create_access_token(seed_user.id, seed_user.username, [])}"
    }
    toggle_path = "/api/v2/sites/1/modules/10/enabled"
    health_path = "/api/v2/sites/1/collection-health"
    denied = await api_client.patch(toggle_path, headers=headers, json={"enabled": False})
    assert denied.status_code == 403
    seed_user.username = "admin"
    await test_db.commit()

    absent = await api_client.patch(
        "/api/v2/sites/2/modules/10/enabled", headers=headers, json={"enabled": False}
    )
    assert absent.status_code == 404
    stopped = await api_client.patch(toggle_path, headers=headers, json={"enabled": False})
    assert stopped.json() == {"enabled": False}
    health = (await api_client.get(health_path, headers=headers)).json()
    assert health["monitored_modules"] == 0
    assert health["modules"][0]["status"] == "disabled"

    started = await api_client.patch(toggle_path, headers=headers, json={"enabled": True})
    assert started.json() == {"enabled": True}
    await test_db.refresh(mod)
    assert mod.config == {"example_setting": True}
    assert mod.module_secret == "sec"
    version = module_configuration_version(mod.updated_at)
    assert version != original_version

    health = (await api_client.get(health_path, headers=headers)).json()
    assert health["modules"][0]["status"] == "waiting"
    assert health["modules"][0]["last_success_at"] == last_success

    await record_module_health(fake_redis, 1, 10, int(time.time()), 2, version)
    health = (await api_client.get(health_path, headers=headers)).json()
    assert health["healthy_modules"] == 1
    await api_client.patch(toggle_path, headers=headers, json={"enabled": True})
    await test_db.refresh(mod)
    assert module_configuration_version(mod.updated_at) == version
