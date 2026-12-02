import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.models.existing import ScadaModule, ScadaRule, ScadaSite, ScadaVariable, SysUser


@pytest.mark.integration
@pytest.mark.asyncio
async def test_alert_lifecycle_dedup_ack_and_resolve(
    api_client: AsyncClient,
    test_db: AsyncSession,
    seed_user: SysUser,
) -> None:
    site = ScadaSite(id=1, name="1号站", status=1)
    mod = ScadaModule(
        id=10, name="PLC", module_number="M10", module_secret="s", module_url="http://x", site_id=1
    )
    var = ScadaVariable(id=101, name="DO1", type="FLOAT", rw=False, module_id=10)
    rule = ScadaRule(
        id=1,
        variable_id=101,
        name="好氧DO偏低",
        description="DO < 1.5",
        alert_type="lt",
        alert_level="warning",
        threshold=1.5,
        state=1,
        duration="60s",
    )
    test_db.add_all([site, mod, var, rule])
    await test_db.commit()

    token = create_access_token(
        user_id=seed_user.id, username=seed_user.username, roles=["operator"]
    )
    headers = {"Authorization": f"Bearer {token}"}

    # 401 guard
    assert (await api_client.get("/api/v2/sites/1/alerts/active")).status_code == 401

    # 1. Firing webhook arrives twice -> deduplicated into 1 record
    webhook_body = {
        "alerts": [
            {
                "fingerprint": "fp-do1-low",
                "status": "firing",
                "labels": {"site_id": "1", "severity": "warning", "alertname": "好氧DO偏低"},
                "annotations": {"summary": "好氧池 DO1 低于 1.5", "description": "当前 1.18 mg/L"},
            }
        ]
    }
    w1 = await api_client.post("/api/v2/alerts/webhook", json=webhook_body)
    assert w1.status_code == 200
    assert w1.json() == {"created": 1, "updated": 0}

    w2 = await api_client.post("/api/v2/alerts/webhook", json=webhook_body)
    assert w2.status_code == 200
    assert w2.json() == {"created": 0, "updated": 1}

    # 2. Active list has 1 unacked alert
    cnt1 = (await api_client.get("/api/v2/sites/1/alerts/count", headers=headers)).json()
    assert cnt1 == {"activated": 1, "unacked": 1}

    active_list = (await api_client.get("/api/v2/sites/1/alerts/active", headers=headers)).json()
    assert len(active_list) == 1
    notify_id = active_list[0]["id"]

    # 3. Ack keeps alert in active list until resolved, but unacked becomes 0
    ack_resp = await api_client.post(f"/api/v2/sites/1/alerts/{notify_id}/ack", headers=headers)
    assert ack_resp.status_code == 200
    assert ack_resp.json()["ack"] is True

    cnt2 = (await api_client.get("/api/v2/sites/1/alerts/count", headers=headers)).json()
    assert cnt2 == {"activated": 1, "unacked": 0}

    # 404 for wrong site
    assert (
        await api_client.post(f"/api/v2/sites/2/alerts/{notify_id}/ack", headers=headers)
    ).status_code == 404

    # 4. Resolved webhook removes alert from active list
    resolved_body = {
        "alerts": [
            {
                "fingerprint": "fp-do1-low",
                "status": "resolved",
                "labels": {"site_id": "1", "severity": "warning"},
                "annotations": {"summary": "好氧池 DO1 恢复"},
            }
        ]
    }
    await api_client.post("/api/v2/alerts/webhook", json=resolved_body)
    cnt3 = (await api_client.get("/api/v2/sites/1/alerts/count", headers=headers)).json()
    assert cnt3 == {"activated": 0, "unacked": 0}

    # 5. Rules list
    rules_resp = await api_client.get("/api/v2/sites/1/alerts/rules", headers=headers)
    assert rules_resp.status_code == 200
    assert rules_resp.json()[0]["name"] == "好氧DO偏低"
