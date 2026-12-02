import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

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
    for path in ["/api/v2/sites", "/api/v2/sites/1/variables", "/api/v2/sites/1/graphs"]:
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
