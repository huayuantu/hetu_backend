from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.models.existing import ScadaModule, ScadaRule, ScadaSite, ScadaVariable, SysUser


@pytest.mark.integration
async def test_ai_config_and_inventory_and_compose_filters_hallucinations(
    api_client: AsyncClient,
    test_db: AsyncSession,
    seed_user: SysUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 将 seed_user 标记为管理员（superuser）
    seed_user.is_superuser = True
    site = ScadaSite(id=10, name="丰化一期尾水站", status=1)
    module = ScadaModule(
        id=20,
        site_id=10,
        name="1# PLC 网关",
        protocol="grm",
        module_number="GRM001",
        module_secret="sec",
        module_url="http://plc.local",
        enabled=True,
    )
    var_cod = ScadaVariable(
        id=101,
        module_id=20,
        name="COD_OUTLET",
        details="总排口出水 COD",
        type="F",
        group="水质监测",
    )
    var_do = ScadaVariable(
        id=102,
        module_id=20,
        name="DO_TANK_01",
        details="1# 好氧池溶解氧",
        type="F",
        group="工艺监测",
    )
    rule_cod = ScadaRule(
        id=301,
        variable_id=101,
        name="出水 COD 超标",
        alert_type="gt",
        alert_level="critical",
        threshold=50.0,
        state=1,
    )
    test_db.add_all([site, module, var_cod, var_do, rule_cod])
    await test_db.commit()

    token = create_access_token(seed_user.id, seed_user.username, ["admin"])
    headers = {"Authorization": f"Bearer {token}"}

    # 1. 保存 AI 配置并验证 API Key 脱敏返回
    put_resp = await api_client.put(
        "/api/v2/admin/ai/config",
        headers=headers,
        json={
            "base_url": "https://api.deepseek.com/v1/",
            "model": "deepseek-chat",
            "api_key": "sk-test-secret-key-9999",
        },
    )
    assert put_resp.status_code == 200
    cfg = put_resp.json()
    assert cfg["configured"] is True
    assert cfg["has_api_key"] is True
    assert cfg["api_key_masked"] == "sk-tes...9999"
    assert "secret-key" not in cfg["api_key_masked"]

    # 2. 白盒盘点接口返回真实点位与告警规则
    inv_resp = await api_client.get(
        "/api/v2/sites/10/dashboard/ai-inventory",
        headers=headers,
    )
    assert inv_resp.status_code == 200
    inv = inv_resp.json()
    assert inv["total_variables"] == 2
    assert inv["alert_rule_count"] == 1
    assert inv["alert_points"][0]["variable_id"] == 101
    assert inv["llm_configured"] is True

    # 3. Mock LLM 返回（含 1 个真实点位 + 1 个幻觉 ID 9999），验证幻觉自动过滤与量程校验
    class _FakeResp:
        status_code = 200
        text = "ok"

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"reply":"已按环保达标视角生成核心水质卡片","cards":['
                                '{"variable_id":101,"title":"出水 COD","card_type":"number",'
                                '"reason":"关联 50 mg/L 严重告警","config":{"unit":"mg/L","precision":1,"min":0,"max":60,"safeMin":10,"safeMax":35}},'
                                '{"variable_id":9999,"title":"幻觉点位","card_type":"number","reason":"不存在","config":{}}'
                                "]}"
                            )
                        }
                    }
                ]
            }

    real_post = httpx.AsyncClient.post

    async def _fake_post(self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        if "chat/completions" in str(url):
            return _FakeResp()
        return await real_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)

    comp_resp = await api_client.post(
        "/api/v2/sites/10/dashboard/ai-compose",
        headers=headers,
        json={"preset": "compliance", "prompt": "", "current_cards": [], "history": []},
    )
    assert comp_resp.status_code == 200
    comp = comp_resp.json()
    assert len(comp["cards"]) == 1
    assert comp["cards"][0]["variable_id"] == 101
    assert comp["cards"][0]["variable_name"] == "COD_OUTLET"
    assert comp["cards"][0]["reason"] == "关联 50 mg/L 严重告警"
    assert len(comp["warnings"]) == 1
    assert "9999" in comp["warnings"][0]
