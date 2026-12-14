"""AI Provider 平台共享配置与个人继承回退单元测试。"""

import pytest

from app.domains.ai.service import (
    AiPolicyUpdateIn,
    LlmConfigUpdateIn,
    delete_user_llm_config,
    get_user_ai_config_out,
    resolve_user_llm_config,
    save_ai_policy,
    save_llm_config,
    save_user_llm_config,
)


class FakeKVRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str) -> bool:
        self.kv[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0


@pytest.mark.unit
async def test_shared_ai_config_inheritance_and_personal_override() -> None:
    redis = FakeKVRedis()

    # 1. 管理员保存共享 AI 配置，默认允许继承
    await save_llm_config(
        redis,
        LlmConfigUpdateIn(
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_mode="chat_completions",
            api_key="sk-shared-platform-secret",
        ),
    )

    cfg, source, policy = await resolve_user_llm_config(redis, user_id=42)
    assert source == "platform"
    assert cfg.model == "deepseek-chat"
    assert policy.platform_configured is True
    assert policy.allow_fallback is True

    # 个人接口返回：已配置且继承平台，但不暴露平台 API Key
    out = await get_user_ai_config_out(redis, user_id=42)
    assert out.configured is True
    assert out.source == "platform"
    assert out.api_key_masked == ""
    assert out.platform_model == "deepseek-chat"

    # 2. 用户配置个人专属 Key -> 优先走 personal
    await save_user_llm_config(
        redis,
        42,
        LlmConfigUpdateIn(
            base_url="https://api.openai.com/v1",
            model="gpt-4.1-mini",
            api_mode="responses",
            api_key="sk-user-personal-key",
        ),
    )
    cfg2, source2, _ = await resolve_user_llm_config(redis, user_id=42)
    assert source2 == "personal"
    assert cfg2.model == "gpt-4.1-mini"

    # 3. 用户清除个人配置 -> 自动回退继承平台共享配置
    await delete_user_llm_config(redis, 42)
    cfg3, source3, _ = await resolve_user_llm_config(redis, user_id=42)
    assert source3 == "platform"
    assert cfg3.model == "deepseek-chat"

    # 4. 管理员关闭共享继承 -> 未配个人 Key 的用户变为 unconfigured
    await save_ai_policy(redis, AiPolicyUpdateIn(allow_fallback=False, daily_limit=50))
    _, source4, policy4 = await resolve_user_llm_config(redis, user_id=42)
    assert policy4.allow_fallback is False
    assert source4 == "unconfigured"
