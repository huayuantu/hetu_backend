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

    # 1. 保存个人 AI 配置并验证 API Key 脱敏返回
    put_resp = await api_client.put(
        "/api/v2/me/ai/config",
        headers=headers,
        json={
            "base_url": "https://api.deepseek.com/v1/",
            "model": "deepseek-chat",
            "api_mode": "chat_completions",
            "api_key": "sk-test-secret-key-9999",
        },
    )
    assert put_resp.status_code == 200
    cfg = put_resp.json()
    assert cfg["configured"] is True
    assert cfg["source"] == "personal"
    assert cfg["api_mode"] == "chat_completions"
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

    # 3. Mock 上游 /models 与 /chat/completions
    class _FakeModelsResp:
        status_code = 200
        text = "ok"

        def json(self) -> dict[str, Any]:
            return {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}

    class _FakeChatResp:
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
                ],
                "usage": {
                    "prompt_tokens": 1200,
                    "completion_tokens": 300,
                    "total_tokens": 1500,
                },
            }

    class _FakeResponsesResp:
        status_code = 200
        text = "ok"

        def json(self) -> dict[str, Any]:
            return {
                "output_text": '{"variable_ids":[101],"time_range":"24h","step":300,"view_mode":"dual","summary":"匹配总排口出水 COD"}',
                "usage": {
                    "input_tokens": 800,
                    "output_tokens": 120,
                    "total_tokens": 920,
                },
            }

    real_get = httpx.AsyncClient.get
    real_post = httpx.AsyncClient.post

    async def _fake_get(self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        if str(url).endswith("/models"):
            return _FakeModelsResp()
        return await real_get(self, url, *args, **kwargs)

    async def _fake_post(self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        if "chat/completions" in str(url):
            return _FakeChatResp()
        if str(url).endswith("/responses"):
            return _FakeResponsesResp()
        return await real_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)

    # 3a. 上游模型拉取
    models_resp = await api_client.post("/api/v2/me/ai/models", headers=headers, json={})
    assert models_resp.status_code == 200
    assert models_resp.json()["ok"] is True
    assert models_resp.json()["models"] == ["deepseek-chat", "deepseek-reasoner"]

    # 3b. Chat Completions 编排并过滤幻觉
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
    assert len(comp["warnings"]) == 1
    assert "9999" in comp["warnings"][0]

    # 4. 切换为 Responses 模式调用自然语言查数
    switch_resp = await api_client.put(
        "/api/v2/me/ai/config",
        headers=headers,
        json={
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4.1-mini",
            "api_mode": "responses",
        },
    )
    assert switch_resp.status_code == 200
    assert switch_resp.json()["api_mode"] == "responses"
    assert switch_resp.json()["has_api_key"] is True  # 未传 api_key 时保留旧 Key

    q_resp = await api_client.post(
        "/api/v2/sites/10/analytics/ai-query",
        headers=headers,
        json={"prompt": "看下出水 COD"},
    )
    assert q_resp.status_code == 200
    assert q_resp.json()["variable_ids"] == [101]

    # 5. 验证个人用量与管理员全员用量汇总
    usage_resp = await api_client.get("/api/v2/me/ai/usage", headers=headers)
    assert usage_resp.status_code == 200
    usage = usage_resp.json()
    assert usage["calls"] == 2
    assert usage["prompt_tokens"] == 2000
    assert usage["completion_tokens"] == 420
    assert usage["total_tokens"] == 2420
    assert len(usage["recent_logs"]) == 2

    admin_usage = await api_client.get("/api/v2/admin/ai/users-usage", headers=headers)
    assert admin_usage.status_code == 200
    au = admin_usage.json()
    assert au["total_calls"] == 2
    assert au["total_tokens"] == 2420
    assert au["configured_users"] == 1


@pytest.mark.integration
async def test_knowledge_base_seed_crud_and_tool_calling(
    api_client: AsyncClient,
    test_db: AsyncSession,
    seed_user: SysUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = ScadaSite(id=11, name="养殖示范站", status=1)
    module = ScadaModule(
        id=21,
        site_id=11,
        name="PLC-1",
        protocol="grm",
        module_number="GRM011",
        module_secret="sec",
        module_url="http://plc.local",
        enabled=True,
    )
    var_do = ScadaVariable(
        id=201,
        module_id=21,
        name="DO_01",
        details="一级好氧池溶解氧",
        type="F",
        group="生化池",
    )
    test_db.add_all([site, module, var_do])
    await test_db.commit()

    token = create_access_token(seed_user.id, seed_user.username, ["admin"])
    headers = {"Authorization": f"Bearer {token}"}

    # 1. 首次拉取自动初始化 6 篇养殖污水处理行业参考文档
    list_resp = await api_client.get("/api/v2/ai/kb/docs", headers=headers)
    assert list_resp.status_code == 200
    kb_list = list_resp.json()
    assert kb_list["total"] == 6
    assert kb_list["pinned_count"] == 1

    # 2. 创建站点专属池体参数表
    create_resp = await api_client.post(
        "/api/v2/ai/kb/docs",
        headers=headers,
        json={
            "title": "养殖示范站池体尺寸表",
            "category": "工艺与量程",
            "site_ids": [11],
            "mode": "tool",
            "content": "调节池有效水深 4.8m，目标液位 1.5~3.6m，高液位报警 4.2m。",
        },
    )
    assert create_resp.status_code == 200
    created_id = create_resp.json()["id"]

    # 3. 测试查库接口命中新文档 + 行业标准
    tq = await api_client.post(
        "/api/v2/ai/kb/test-query",
        headers=headers,
        json={"query": "调节池 4.8m 液位", "site_id": 11},
    )
    assert tq.status_code == 200
    assert any(h["doc_id"] == created_id for h in tq.json()["hits"])

    # 4. 配置个人 Key 并模拟 Chat Completions 工具调用两轮（Round 1 调 kb_read -> Round 2 输出 JSON）
    await api_client.put(
        "/api/v2/me/ai/config",
        headers=headers,
        json={
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "api_mode": "chat_completions",
            "api_key": "sk-kb-test-123456",
        },
    )

    call_count = {"n": 0}
    real_post = httpx.AsyncClient.post

    class _ToolCallResp:
        status_code = 200
        text = "ok"

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_kb_1",
                                    "type": "function",
                                    "function": {
                                        "name": "kb_read",
                                        "arguments": f'{{"doc_id":"{created_id}"}}',
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 500, "completion_tokens": 30, "total_tokens": 530},
            }

    class _FinalResp:
        status_code = 200
        text = "ok"

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '{"variable_ids":[201],"time_range":"24h","step":300,"view_mode":"dual","summary":"已结合知识库匹配溶解氧"}',
                        }
                    }
                ],
                "usage": {"prompt_tokens": 700, "completion_tokens": 50, "total_tokens": 750},
            }

    async def _fake_post(self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        if "chat/completions" in str(url):
            call_count["n"] += 1
            return _ToolCallResp() if call_count["n"] == 1 else _FinalResp()
        return await real_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)

    q_resp = await api_client.post(
        "/api/v2/sites/11/analytics/ai-query",
        headers=headers,
        json={"prompt": "看下好氧池溶解氧"},
    )
    assert q_resp.status_code == 200
    assert call_count["n"] == 2  # 确认完整走了 kb_read 工具回路！

    doc_after = await api_client.get(f"/api/v2/ai/kb/docs/{created_id}", headers=headers)
    assert doc_after.status_code == 200
    assert doc_after.json()["hits"] >= 1

