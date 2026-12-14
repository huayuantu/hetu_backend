"""AI 总览构建服务：LLM 配置管理、站点白盒盘点与受控结构化总览生成。"""

import json
import re
import time
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domains.ai.kb import (
    build_kb_system_block,
    execute_kb_tool,
    get_kb_tool_schemas,
)
from app.domains.realtime.hub import read_snapshot
from app.models.existing import ScadaModule, ScadaRule, ScadaSite, ScadaVariable, SysUser

AI_CONFIG_REDIS_KEY = "hetu:v2:ai:config"
AI_POLICY_REDIS_KEY = "hetu:v2:ai:policy"
AI_USER_CONFIG_PREFIX = "hetu:v2:ai:user"
AI_USAGE_PREFIX = "hetu:v2:ai:usage"
AI_USAGE_MAX_LOGS = 300

ApiMode = Literal["chat_completions", "responses"]
ConfigSource = Literal["personal", "platform", "unconfigured"]

SCENE_LABELS: dict[str, str] = {
    "dashboard_compose": "运营总览编排",
    "analytics_query": "自然语言查数",
    "analytics_diagnose": "曲线工艺解读",
    "analytics_report": "巡检 Summary",
    "alert_rule_recommend": "告警阈值推荐",
    "scada_studio": "工艺组态助手",
    "agent_chat": "智能体对话",
}

PRESET_INSTRUCTIONS: dict[str, str] = {
    "compliance": (
        "请采用【环保达标监控视角】：优先挑选总排口出水 COD、氨氮、pH、总磷、总氮、瞬时流量以及已配置告警规则的受控点位，"
        "生成 4~6 张核心 ISA-101 模拟量标尺卡（number）+ 1~2 张最关键水质指标的 24h 趋势折线卡（line）。"
    ),
    "energy": (
        "请采用【工艺与能耗运营视角】：优先挑选好氧池溶解氧（DO）、风机频率/电流、液位、加药/流量及电表水表类指标，"
        "生成 4~6 张标尺卡（number）+ 1~2 张核心工艺波动趋势卡（line）。"
    ),
    "executive": (
        "请采用【站长极简巡检视角】：严格精简为 4 张最核心的代表性指标标尺卡（number）+ 1 张核心出水指标趋势卡（line），"
        "避免信息过载，让站长 5 秒扫完站点健康状态。"
    ),
}


class LlmRuntimeConfig(BaseModel):
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    model: str = "deepseek-chat"
    api_mode: ApiMode = "chat_completions"


class LlmConfigOut(BaseModel):
    base_url: str
    model: str
    api_mode: ApiMode = "chat_completions"
    has_api_key: bool
    api_key_masked: str
    configured: bool


class UserAiConfigOut(LlmConfigOut):
    source: ConfigSource = "unconfigured"
    allow_fallback: bool = False
    daily_limit: int = 100
    platform_configured: bool = False
    platform_model: str = ""


class LlmConfigUpdateIn(BaseModel):
    base_url: str = Field(..., min_length=1, max_length=255)
    model: str = Field(..., min_length=1, max_length=128)
    api_mode: ApiMode = "chat_completions"
    api_key: str | None = Field(default=None, max_length=512)


class LlmTestIn(BaseModel):
    base_url: str | None = None
    model: str | None = None
    api_mode: ApiMode | None = None
    api_key: str | None = None


class LlmTestOut(BaseModel):
    ok: bool
    latency_ms: int | None = None
    model: str = ""
    api_mode: ApiMode = "chat_completions"
    reply: str = ""
    error: str = ""


class LlmModelsIn(BaseModel):
    base_url: str | None = None
    api_key: str | None = None


class LlmModelsOut(BaseModel):
    ok: bool
    models: list[str] = Field(default_factory=list)
    error: str = ""


class AiPolicyOut(BaseModel):
    allow_fallback: bool = False
    daily_limit: int = 100
    platform_configured: bool = False
    platform_model: str = ""


class AiPolicyUpdateIn(BaseModel):
    allow_fallback: bool = False
    daily_limit: int = Field(default=100, ge=0, le=10000)


class AiUsageLogItem(BaseModel):
    ts: str
    month: str
    site_id: int | None = None
    site_name: str = ""
    scene: str
    scene_label: str = ""
    model: str = ""
    api_mode: ApiMode = "chat_completions"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0
    ok: bool = True
    error: str = ""


class AiSceneUsageOut(BaseModel):
    scene: str
    label: str
    calls: int = 0
    total_tokens: int = 0


class UserAiUsageOut(BaseModel):
    month: str
    calls: int = 0
    success_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    today_calls: int = 0
    daily_limit: int = 100
    by_scene: list[AiSceneUsageOut] = Field(default_factory=list)
    recent_logs: list[AiUsageLogItem] = Field(default_factory=list)


class AdminUserAiRowOut(BaseModel):
    user_id: int
    username: str
    nickname: str
    status: int
    source: ConfigSource
    base_url: str = ""
    model: str = ""
    api_mode: ApiMode = "chat_completions"
    api_key_masked: str = ""
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    today_calls: int = 0
    last_used_at: str = ""


class AdminUsersAiUsageOut(BaseModel):
    month: str
    policy: AiPolicyOut
    total_users: int
    configured_users: int
    total_calls: int
    total_tokens: int
    users: list[AdminUserAiRowOut] = Field(default_factory=list)


class LlmCallResult(BaseModel):
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0


class InventoryAlertPoint(BaseModel):
    variable_id: int
    variable_name: str
    details: str
    rule_name: str
    alert_type: str
    alert_level: str
    threshold: float


class SiteInventoryOut(BaseModel):
    site_id: int
    site_name: str
    total_variables: int
    analog_count: int
    switch_count: int
    ledger_column_count: int
    live_point_count: int
    alert_rule_count: int
    alert_points: list[InventoryAlertPoint]
    llm_configured: bool
    llm_model: str


class ChatMessageIn(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=4000)


class CurrentCardIn(BaseModel):
    variable_id: int
    variable_name: str = ""
    title: str = ""
    card_type: str = "number"
    config: dict[str, Any] = Field(default_factory=dict)
    position: int = 0


class AiComposeIn(BaseModel):
    preset: str | None = None
    prompt: str = Field(default="", max_length=2000)
    current_cards: list[CurrentCardIn] = Field(default_factory=list)
    history: list[ChatMessageIn] = Field(default_factory=list)


class ProposedCardOut(BaseModel):
    variable_id: int
    variable_name: str
    title: str
    card_type: str
    config: dict[str, Any] = Field(default_factory=dict)
    position: int = 0
    reason: str = ""


class AiComposeOut(BaseModel):
    reply: str
    cards: list[ProposedCardOut]
    warnings: list[str] = Field(default_factory=list)


def mask_api_key(key: str) -> str:
    clean = key.strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "*" * len(clean)
    return f"{clean[:6]}...{clean[-4:]}"


def normalize_base_url(url: str) -> str:
    return url.strip().rstrip("/")


def _normalize_api_mode(raw: Any) -> ApiMode:
    return "responses" if str(raw or "").strip().lower() == "responses" else "chat_completions"


def _user_config_key(user_id: int) -> str:
    return f"{AI_USER_CONFIG_PREFIX}:{user_id}:config"


def _user_logs_key(user_id: int) -> str:
    return f"{AI_USAGE_PREFIX}:{user_id}:logs"


def _user_daily_key(user_id: int, day: str) -> str:
    return f"{AI_USAGE_PREFIX}:{user_id}:daily:{day}"


def _today_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _month_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


async def get_llm_config(redis: Any) -> LlmRuntimeConfig:
    """获取平台级兜底 LLM 配置（仅在管理员开启 allow_fallback 时作为兜底）。"""
    raw = await redis.get(AI_CONFIG_REDIS_KEY)
    if raw:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            data = json.loads(text)
            return LlmRuntimeConfig(
                base_url=normalize_base_url(str(data.get("base_url") or settings.llm_base_url)),
                api_key=str(data.get("api_key") or settings.llm_api_key),
                model=str(data.get("model") or settings.llm_model),
                api_mode=_normalize_api_mode(data.get("api_mode")),
            )
        except (ValueError, TypeError):
            pass
    return LlmRuntimeConfig(
        base_url=normalize_base_url(settings.llm_base_url),
        api_key=settings.llm_api_key.strip(),
        model=settings.llm_model.strip() or "deepseek-chat",
        api_mode="chat_completions",
    )


async def save_llm_config(redis: Any, payload: LlmConfigUpdateIn) -> LlmRuntimeConfig:
    existing = await get_llm_config(redis)
    next_key = existing.api_key
    if payload.api_key is not None and payload.api_key.strip():
        next_key = payload.api_key.strip()
    updated = LlmRuntimeConfig(
        base_url=normalize_base_url(payload.base_url),
        api_key=next_key,
        model=payload.model.strip(),
        api_mode=_normalize_api_mode(payload.api_mode),
    )
    await redis.set(AI_CONFIG_REDIS_KEY, updated.model_dump_json())
    return updated


async def get_ai_policy(redis: Any) -> AiPolicyOut:
    platform_cfg = await get_llm_config(redis)
    platform_configured = bool(
        platform_cfg.base_url and platform_cfg.model and platform_cfg.api_key.strip()
    )
    daily_limit = 0
    allow_fallback = platform_configured
    raw = await redis.get(AI_POLICY_REDIS_KEY)
    if raw:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            data = json.loads(text)
            if isinstance(data.get("allow_fallback"), bool):
                allow_fallback = bool(data["allow_fallback"])
            raw_limit = data.get("daily_limit", 0)
            if isinstance(raw_limit, int) and 0 <= raw_limit <= 10000:
                daily_limit = raw_limit
        except (ValueError, TypeError):
            pass
    return AiPolicyOut(
        allow_fallback=allow_fallback,
        daily_limit=daily_limit,
        platform_configured=platform_configured,
        platform_model=platform_cfg.model if platform_configured else "",
    )


async def save_ai_policy(redis: Any, payload: AiPolicyUpdateIn) -> AiPolicyOut:
    await redis.set(
        AI_POLICY_REDIS_KEY,
        json.dumps(
            {
                "allow_fallback": bool(payload.allow_fallback),
                "daily_limit": int(payload.daily_limit),
            }
        ),
    )
    return await get_ai_policy(redis)


async def get_user_personal_llm_config(redis: Any, user_id: int) -> LlmRuntimeConfig | None:
    raw = await redis.get(_user_config_key(user_id))
    if not raw:
        return None
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        data = json.loads(text)
        return LlmRuntimeConfig(
            base_url=normalize_base_url(str(data.get("base_url") or "")),
            api_key=str(data.get("api_key") or "").strip(),
            model=str(data.get("model") or "").strip(),
            api_mode=_normalize_api_mode(data.get("api_mode")),
        )
    except (ValueError, TypeError):
        return None


async def save_user_llm_config(
    redis: Any,
    user_id: int,
    payload: LlmConfigUpdateIn,
) -> LlmRuntimeConfig:
    existing = await get_user_personal_llm_config(redis, user_id)
    next_key = existing.api_key if existing else ""
    if payload.api_key is not None and payload.api_key.strip():
        next_key = payload.api_key.strip()
    updated = LlmRuntimeConfig(
        base_url=normalize_base_url(payload.base_url),
        api_key=next_key,
        model=payload.model.strip(),
        api_mode=_normalize_api_mode(payload.api_mode),
    )
    await redis.set(_user_config_key(user_id), updated.model_dump_json())
    return updated


async def delete_user_llm_config(redis: Any, user_id: int) -> None:
    await redis.delete(_user_config_key(user_id))


async def resolve_user_llm_config(
    redis: Any,
    user_id: int,
) -> tuple[LlmRuntimeConfig, ConfigSource, AiPolicyOut]:
    policy = await get_ai_policy(redis)
    personal = await get_user_personal_llm_config(redis, user_id)
    if personal and personal.base_url and personal.model and personal.api_key:
        return personal, "personal", policy
    if policy.allow_fallback and policy.platform_configured:
        platform_cfg = await get_llm_config(redis)
        if platform_cfg.base_url and platform_cfg.model and platform_cfg.api_key.strip():
            return platform_cfg, "platform", policy
    if personal:
        return personal, "unconfigured", policy
    return (
        LlmRuntimeConfig(
            base_url="https://api.deepseek.com/v1",
            api_key="",
            model="deepseek-chat",
            api_mode="chat_completions",
        ),
        "unconfigured",
        policy,
    )


def to_config_out(cfg: LlmRuntimeConfig) -> LlmConfigOut:
    has_key = bool(cfg.api_key.strip())
    return LlmConfigOut(
        base_url=cfg.base_url,
        model=cfg.model,
        api_mode=cfg.api_mode,
        has_api_key=has_key,
        api_key_masked=mask_api_key(cfg.api_key),
        configured=bool(cfg.base_url and cfg.model and has_key),
    )


async def get_user_ai_config_out(redis: Any, user_id: int) -> UserAiConfigOut:
    cfg, source, policy = await resolve_user_llm_config(redis, user_id)
    personal = await get_user_personal_llm_config(redis, user_id)
    display_cfg = personal if personal is not None else cfg
    has_key = bool(display_cfg.api_key.strip()) if personal is not None else (source == "platform")
    return UserAiConfigOut(
        base_url=display_cfg.base_url,
        model=display_cfg.model,
        api_mode=display_cfg.api_mode,
        has_api_key=has_key,
        api_key_masked=mask_api_key(personal.api_key) if personal and personal.api_key else "",
        configured=source in {"personal", "platform"},
        source=source,
        allow_fallback=policy.allow_fallback,
        daily_limit=policy.daily_limit,
        platform_configured=policy.platform_configured,
        platform_model=policy.platform_model,
    )


def _extract_responses_text(body: dict[str, Any]) -> str:
    direct = body.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    parts: list[str] = []
    output = body.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, list):
                for seg in content:
                    if isinstance(seg, dict):
                        txt = seg.get("text")
                        if isinstance(txt, str) and txt:
                            parts.append(txt)
            elif isinstance(content, str) and content:
                parts.append(content)
    return "\n".join(parts).strip()


def _extract_usage_tokens(body: dict[str, Any]) -> tuple[int, int, int]:
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0
    prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    return max(0, prompt_tokens), max(0, completion_tokens), max(0, total_tokens)


async def _invoke_llm(
    cfg: LlmRuntimeConfig,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.2,
    json_mode: bool = True,
    max_tokens: int | None = None,
    timeout: float = 45.0,
) -> LlmCallResult:
    base = normalize_base_url(cfg.base_url)
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    start = time.perf_counter()

    if cfg.api_mode == "responses":
        endpoint = f"{base}/responses"
        system_parts = [m["content"] for m in messages if m.get("role") == "system" and m.get("content")]
        input_items = [
            {"role": m["role"], "content": m["content"]}
            for m in messages
            if m.get("role") != "system"
        ]
        req_body: dict[str, Any] = {
            "model": cfg.model,
            "input": input_items,
            "temperature": temperature,
        }
        if system_parts:
            req_body["instructions"] = "\n\n".join(system_parts)
        if max_tokens is not None:
            req_body["max_output_tokens"] = max_tokens
        if json_mode:
            req_body["text"] = {"format": {"type": "json_object"}}
    else:
        endpoint = f"{base}/chat/completions"
        req_body = {
            "model": cfg.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            req_body["max_tokens"] = max_tokens
        if json_mode:
            req_body["response_format"] = {"type": "json_object"}

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(endpoint, headers=headers, json=req_body)

    latency_ms = max(1, int((time.perf_counter() - start) * 1000))
    if resp.status_code >= 400:
        raise RuntimeError(f"LLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}")

    body = resp.json()
    if cfg.api_mode == "responses":
        content = _extract_responses_text(body)
    else:
        content = str(body.get("choices", [{}])[0].get("message", {}).get("content", "")).strip()
    in_tok, out_tok, tot_tok = _extract_usage_tokens(body)
    return LlmCallResult(
        content=content,
        prompt_tokens=in_tok,
        completion_tokens=out_tok,
        total_tokens=tot_tok,
        latency_ms=latency_ms,
    )


async def fetch_upstream_models(cfg: LlmRuntimeConfig) -> LlmModelsOut:
    base = normalize_base_url(cfg.base_url)
    if not base:
        return LlmModelsOut(ok=False, error="请先填写 API Base URL")
    endpoint = f"{base}/models"
    headers: dict[str, str] = {"Accept": "application/json"}
    if cfg.api_key.strip():
        headers["Authorization"] = f"Bearer {cfg.api_key.strip()}"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(endpoint, headers=headers)
        if resp.status_code >= 400:
            return LlmModelsOut(
                ok=False,
                error=f"上游 /models 返回 HTTP {resp.status_code}: {resp.text[:200]}",
            )
        body = resp.json()
        raw_items = body.get("data") if isinstance(body, dict) else body
        models: list[str] = []
        if isinstance(raw_items, list):
            seen: set[str] = set()
            for item in raw_items:
                mid = item.get("id") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                if isinstance(mid, str) and mid.strip() and mid.strip() not in seen:
                    seen.add(mid.strip())
                    models.append(mid.strip())
        models.sort()
        if not models:
            return LlmModelsOut(ok=False, error="上游接口未返回可用模型列表，请手动填写模型名称")
        return LlmModelsOut(ok=True, models=models)
    except Exception as exc:  # noqa: BLE001
        return LlmModelsOut(ok=False, error=str(exc))


async def test_llm_connection(cfg: LlmRuntimeConfig) -> LlmTestOut:
    if not cfg.base_url or not cfg.model or not cfg.api_key:
        return LlmTestOut(
            ok=False,
            model=cfg.model,
            api_mode=cfg.api_mode,
            error="请先配置完整的 Base URL、Model 与 API Key",
        )
    try:
        res = await _invoke_llm(
            cfg,
            [{"role": "user", "content": "请只回复 OK"}],
            temperature=0,
            json_mode=False,
            max_tokens=16,
            timeout=20.0,
        )
        return LlmTestOut(
            ok=True,
            latency_ms=res.latency_ms,
            model=cfg.model,
            api_mode=cfg.api_mode,
            reply=res.content or "OK",
        )
    except Exception as exc:  # noqa: BLE001
        return LlmTestOut(
            ok=False,
            model=cfg.model,
            api_mode=cfg.api_mode,
            error=str(exc),
        )


async def _get_today_calls(redis: Any, user_id: int) -> int:
    raw = await redis.get(_user_daily_key(user_id, _today_str()))
    if not raw:
        return 0
    try:
        return int(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (ValueError, TypeError):
        return 0


async def _require_user_llm_ready(
    redis: Any,
    user_id: int,
) -> LlmRuntimeConfig:
    cfg, source, _policy = await resolve_user_llm_config(redis, user_id)
    if source == "unconfigured" or not cfg.api_key or not cfg.base_url or not cfg.model:
        raise ValueError(
            "你尚未配置个人 AI 接口，请前往「系统设置 → 我的 AI 配置与用量」填写个人 OpenAI 兼容 API Key"
        )
    return cfg


async def _record_ai_usage(
    redis: Any,
    *,
    user_id: int,
    site_id: int | None,
    site_name: str,
    scene: str,
    cfg: LlmRuntimeConfig,
    result: LlmCallResult | None,
    ok: bool,
    error: str = "",
) -> None:
    now = datetime.now(UTC)
    item = AiUsageLogItem(
        ts=now.isoformat(),
        month=now.strftime("%Y-%m"),
        site_id=site_id,
        site_name=site_name,
        scene=scene,
        scene_label=SCENE_LABELS.get(scene, scene),
        model=cfg.model,
        api_mode=cfg.api_mode,
        prompt_tokens=result.prompt_tokens if result else 0,
        completion_tokens=result.completion_tokens if result else 0,
        total_tokens=result.total_tokens if result else 0,
        latency_ms=result.latency_ms if result else 0,
        ok=ok,
        error=error[:160] if error else "",
    )
    logs_key = _user_logs_key(user_id)
    await redis.lpush(logs_key, item.model_dump_json())
    await redis.ltrim(logs_key, 0, AI_USAGE_MAX_LOGS - 1)
    daily_key = _user_daily_key(user_id, now.strftime("%Y-%m-%d"))
    await redis.incr(daily_key)
    await redis.expire(daily_key, 86400 * 3)


async def _read_user_usage_logs(redis: Any, user_id: int) -> list[AiUsageLogItem]:
    raw_items = await redis.lrange(_user_logs_key(user_id), 0, AI_USAGE_MAX_LOGS - 1)
    logs: list[AiUsageLogItem] = []
    for raw in raw_items or []:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            logs.append(AiUsageLogItem.model_validate_json(text))
        except Exception:  # noqa: BLE001
            continue
    return logs


async def get_user_ai_usage(
    redis: Any,
    user_id: int,
    month: str | None = None,
) -> UserAiUsageOut:
    target_month = (month or _month_str()).strip()
    policy = await get_ai_policy(redis)
    today_calls = await _get_today_calls(redis, user_id)
    logs = await _read_user_usage_logs(redis, user_id)
    month_logs = [log for log in logs if log.month == target_month]

    scene_map: dict[str, AiSceneUsageOut] = {}
    calls = len(month_logs)
    success_calls = 0
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0

    for log in month_logs:
        if log.ok:
            success_calls += 1
        prompt_tokens += log.prompt_tokens
        completion_tokens += log.completion_tokens
        total_tokens += log.total_tokens
        bucket = scene_map.get(log.scene)
        if bucket is None:
            bucket = AiSceneUsageOut(
                scene=log.scene,
                label=SCENE_LABELS.get(log.scene, log.scene),
            )
            scene_map[log.scene] = bucket
        bucket.calls += 1
        bucket.total_tokens += log.total_tokens

    by_scene = sorted(scene_map.values(), key=lambda x: (-x.calls, -x.total_tokens))
    return UserAiUsageOut(
        month=target_month,
        calls=calls,
        success_calls=success_calls,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        today_calls=today_calls,
        daily_limit=policy.daily_limit,
        by_scene=by_scene,
        recent_logs=month_logs[:30],
    )


async def get_admin_users_ai_usage(
    db: AsyncSession,
    redis: Any,
    month: str | None = None,
) -> AdminUsersAiUsageOut:
    target_month = (month or _month_str()).strip()
    policy = await get_ai_policy(redis)
    users = list((await db.execute(select(SysUser).order_by(SysUser.id))).scalars().all())

    rows: list[AdminUserAiRowOut] = []
    configured_users = 0
    total_calls = 0
    total_tokens = 0

    for u in users:
        cfg, source, _ = await resolve_user_llm_config(redis, u.id)
        personal = await get_user_personal_llm_config(redis, u.id)
        if source == "personal":
            configured_users += 1
        logs = await _read_user_usage_logs(redis, u.id)
        month_logs = [log for log in logs if log.month == target_month]
        u_calls = len(month_logs)
        u_in = sum(log.prompt_tokens for log in month_logs)
        u_out = sum(log.completion_tokens for log in month_logs)
        u_tot = sum(log.total_tokens for log in month_logs)
        today_calls = await _get_today_calls(redis, u.id)
        last_used = logs[0].ts if logs else ""
        total_calls += u_calls
        total_tokens += u_tot

        rows.append(
            AdminUserAiRowOut(
                user_id=u.id,
                username=u.username,
                nickname=u.nickname or u.username,
                status=u.status,
                source=source,
                base_url=personal.base_url if personal else (cfg.base_url if source == "platform" else ""),
                model=personal.model if personal else (cfg.model if source == "platform" else ""),
                api_mode=personal.api_mode if personal else cfg.api_mode,
                api_key_masked=mask_api_key(personal.api_key) if personal and personal.api_key else "",
                calls=u_calls,
                prompt_tokens=u_in,
                completion_tokens=u_out,
                total_tokens=u_tot,
                today_calls=today_calls,
                last_used_at=last_used,
            )
        )

    return AdminUsersAiUsageOut(
        month=target_month,
        policy=policy,
        total_users=len(rows),
        configured_users=configured_users,
        total_calls=total_calls,
        total_tokens=total_tokens,
        users=rows,
    )


async def _load_site_context(
    db: AsyncSession,
    redis: Any,
    site_id: int,
) -> tuple[ScadaSite | None, list[ScadaVariable], list[ScadaRule], dict[int, float]]:
    site = await db.get(ScadaSite, site_id)
    if site is None:
        return None, [], [], {}

    variables = list(
        (
            await db.execute(
                select(ScadaVariable)
                .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
                .where(ScadaModule.site_id == site_id)
                .order_by(ScadaVariable.id)
            )
        )
        .scalars()
        .all()
    )
    var_ids = [v.id for v in variables]
    rules: list[ScadaRule] = []
    if var_ids:
        rules = list(
            (
                await db.execute(
                    select(ScadaRule)
                    .where(ScadaRule.variable_id.in_(var_ids), ScadaRule.state == 1)
                    .order_by(ScadaRule.id)
                )
            )
            .scalars()
            .all()
        )

    snapshot = await read_snapshot(redis, site_id, var_ids)
    live_values: dict[int, float] = {}
    for pt in snapshot:
        vid = pt.get("id")
        val = pt.get("v")
        if isinstance(vid, int) and isinstance(val, (int, float)):
            live_values[vid] = float(val)
    return site, variables, rules, live_values


async def build_site_inventory(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    user_id: int,
) -> SiteInventoryOut | None:
    site, variables, rules, live_values = await _load_site_context(db, redis, site_id)
    if site is None:
        return None

    var_by_id = {v.id: v for v in variables}
    ledger_cols = [v for v in variables if v.local]
    scada_vars = [v for v in variables if not v.local]
    switch_vars = [v for v in scada_vars if v.type.upper() in {"B", "BOOL", "BOOLEAN"}]
    analog_vars = [v for v in scada_vars if v not in switch_vars]

    alert_points: list[InventoryAlertPoint] = []
    for r in rules:
        var = var_by_id.get(r.variable_id)
        if var is None:
            continue
        alert_points.append(
            InventoryAlertPoint(
                variable_id=var.id,
                variable_name=var.name,
                details=var.details or var.name,
                rule_name=r.name,
                alert_type=r.alert_type,
                alert_level=r.alert_level,
                threshold=r.threshold,
            )
        )

    cfg, source, _ = await resolve_user_llm_config(redis, user_id)
    return SiteInventoryOut(
        site_id=site.id,
        site_name=site.name,
        total_variables=len(scada_vars),
        analog_count=len(analog_vars),
        switch_count=len(switch_vars),
        ledger_column_count=len(ledger_cols),
        live_point_count=len(live_values),
        alert_rule_count=len(alert_points),
        alert_points=alert_points[:20],
        llm_configured=source in {"personal", "platform"},
        llm_model=cfg.model if source in {"personal", "platform"} else "",
    )


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("LLM 返回内容不是 JSON 对象")
    return parsed


def _sanitize_card_config(
    raw_cfg: Any,
    card_type: str,
    live_val: float | None,
) -> dict[str, Any]:
    cfg: dict[str, Any] = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
    out: dict[str, Any] = {}
    if isinstance(cfg.get("unit"), str) and cfg["unit"].strip():
        out["unit"] = cfg["unit"].strip()[:16]
    precision = cfg.get("precision")
    if isinstance(precision, (int, float)):
        out["precision"] = max(0, min(4, int(precision)))
    else:
        out["precision"] = 0 if card_type == "counter" else 2

    if card_type == "number":
        raw_min = cfg.get("min")
        raw_max = cfg.get("max")
        min_v = float(raw_min) if isinstance(raw_min, (int, float)) else 0.0
        max_v = float(raw_max) if isinstance(raw_max, (int, float)) else 100.0
        if max_v <= min_v:
            base = abs(live_val) if live_val is not None and live_val != 0 else 100.0
            min_v = 0.0
            max_v = round(max(base * 1.5, 10.0), 2)
        raw_smin = cfg.get("safeMin")
        raw_smax = cfg.get("safeMax")
        smin = float(raw_smin) if isinstance(raw_smin, (int, float)) else min_v + (max_v - min_v) * 0.15
        smax = float(raw_smax) if isinstance(raw_smax, (int, float)) else min_v + (max_v - min_v) * 0.75
        smin = max(min_v, min(smin, max_v))
        smax = max(smin, min(smax, max_v))
        out["min"] = round(min_v, 3)
        out["max"] = round(max_v, 3)
        out["safeMin"] = round(smin, 3)
        out["safeMax"] = round(smax, 3)
    elif card_type == "counter":
        raw_daily = cfg.get("dailyTarget")
        if isinstance(raw_daily, (int, float)) and float(raw_daily) > 0:
            out["dailyTarget"] = round(float(raw_daily), 3)
    elif card_type in {"line", "bar"}:
        ti = str(cfg.get("timeInterval") or "15min")
        out["timeInterval"] = ti if ti in {"5min", "15min", "1hour"} else "15min"
    return out


async def compose_dashboard(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    user_id: int,
    payload: AiComposeIn,
) -> AiComposeOut:
    cfg = await _require_user_llm_ready(redis, user_id)

    site, variables, rules, live_values = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")

    var_by_id = {v.id: v for v in variables}
    candidate_vars = [v for v in variables if not v.local][:120]
    if not candidate_vars:
        candidate_vars = variables[:120]

    rules_by_var: dict[int, list[dict[str, Any]]] = {}
    for r in rules:
        rules_by_var.setdefault(r.variable_id, []).append(
            {
                "name": r.name,
                "type": r.alert_type,
                "level": r.alert_level,
                "threshold": r.threshold,
            }
        )

    catalog = [
        {
            "id": v.id,
            "name": v.name,
            "details": v.details or "",
            "group": v.group or "",
            "type": v.type,
            "live": round(live_values[v.id], 3) if v.id in live_values else None,
            "alerts": rules_by_var.get(v.id, []),
        }
        for v in candidate_vars
    ]

    system_prompt = (
        "你是河图工业水务 SCADA 系统的 ISA-101 运营总览设计专家。\n"
        "你的职责是根据真实站点点位清单、实时读数、告警规则和用户意图，生成或优化【只读运营总览卡片方案】。\n"
        "严格遵守以下规则：\n"
        "1. 只能从提供的站点点位清单中选择真实存在的 variable_id，绝对禁止编造不存在的 ID。\n"
        "2. 卡片总数建议 4~8 张（最多 10 张），瞬时模拟量用标尺卡（card_type='number'），累计流量/累计电量/累计运行时间等单调递增点位必须用累计计量卡（card_type='counter'），配合 1~2 张核心趋势折线卡（card_type='line'），尽量少放零散开关卡。\n"
        "3. 对于 card_type='number'，config 必须包含 unit, precision, min, max, safeMin, safeMax（量程 min~max 合理覆盖当前 live 值及告警 threshold）；对于 card_type='counter'，config 仅包含 unit、precision（通常 0 或 1）及可选 dailyTarget（日参考目标），不要编造 min/max/safeMin/safeMax。\n"
        "4. 每张卡片必须提供简明中文 title 和 1 句 reason（解释为什么选它以及量程/目标区间设定依据，不超过 40 字）。\n"
        "5. 必须且只能输出合法 JSON 对象，格式如下：\n"
        '{"reply": "一句中文总结本次方案思路", "cards": [{"variable_id": 1, "title": "总排口出水 COD", "card_type": "number", "reason": "已关联 50 mg/L 告警，量程设为 0~60", "config": {"unit": "mg/L", "precision": 1, "min": 0, "max": 60, "safeMin": 10, "safeMax": 35}}]}'
    )

    preset_text = PRESET_INSTRUCTIONS.get(payload.preset or "", "")
    user_intent = payload.prompt.strip() or preset_text or "请根据本站真实点位和告警规则，构建一套专业、精炼的 ISA-101 运营总览方案。"
    if preset_text and payload.prompt.strip():
        user_intent = f"{preset_text}\n用户补充要求：{payload.prompt.strip()}"

    context_block = json.dumps(
        {
            "site": {"id": site.id, "name": site.name},
            "current_cards": [c.model_dump() for c in payload.current_cards],
            "variables": catalog,
        },
        ensure_ascii=False,
    )

    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    messages.append({"role": "user", "content": f"以下是当前站点真实上下文（JSON）：\n{context_block}"})
    for msg in payload.history[-6:]:
        messages.append({"role": msg.role, "content": msg.content})
    messages.append({"role": "user", "content": user_intent})

    parsed = await _call_llm_json(
        redis=redis,
        user_id=user_id,
        site_id=site.id,
        site_name=site.name,
        scene="dashboard_compose",
        cfg=cfg,
        messages=messages,
        timeout=45.0,
    )

    raw_cards = parsed.get("cards")
    if not isinstance(raw_cards, list):
        raise ValueError("LLM 未返回有效的 cards 数组")

    warnings: list[str] = []
    proposed: list[ProposedCardOut] = []
    for idx, item in enumerate(raw_cards[:12]):
        if not isinstance(item, dict):
            continue
        vid = item.get("variable_id")
        if not isinstance(vid, int) or vid not in var_by_id:
            warnings.append(f"已自动过滤无效点位 ID: {vid}")
            continue
        var = var_by_id[vid]
        ctype = str(item.get("card_type") or "number")
        if ctype not in {"number", "counter", "switch", "line", "bar"}:
            ctype = "number"
        title = str(item.get("title") or var.details or var.name).strip()[:60]
        reason = str(item.get("reason") or "").strip()[:120]
        safe_cfg = _sanitize_card_config(item.get("config"), ctype, live_values.get(vid))
        proposed.append(
            ProposedCardOut(
                variable_id=var.id,
                variable_name=var.name,
                title=title,
                card_type=ctype,
                config=safe_cfg,
                position=idx,
                reason=reason,
            )
        )

    if not proposed:
        raise ValueError("AI 未能匹配到当前站点的有效点位，请补充更具体的需求后重试")

    reply = str(parsed.get("reply") or f"已为你生成包含 {len(proposed)} 张卡片的 ISA-101 总览方案。").strip()
    return AiComposeOut(reply=reply, cards=proposed, warnings=warnings)


# ─────────────────────────────────────────────────────────────
# 数据分析页 AI 能力：自然语言查数配图 / 曲线归因诊断 / 巡检报告生成
# ─────────────────────────────────────────────────────────────


class AnalyticsAiQueryIn(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=1000)


class AnalyticsAiQueryOut(BaseModel):
    variable_ids: list[int]
    time_range: str = "24h"
    step: int = 300
    view_mode: str = "dual"
    summary: str = ""


class AnalyticsSeriesFactIn(BaseModel):
    variable_id: int
    variable_name: str
    unit: str = ""
    is_manual: bool = False
    avg: float | None = None
    min: float | None = None
    max: float | None = None
    latest: float | None = None
    sample_count: int = 0
    exceed_count: int = 0
    exceed_rate: float = 0.0
    min_time: str = ""
    max_time: str = ""


class AnalyticsAiDiagnoseIn(BaseModel):
    prompt: str = Field(default="", max_length=1000)
    window_label: str = Field(default="", max_length=120)
    range_label: str = Field(default="近 24h", max_length=120)
    series_facts: list[AnalyticsSeriesFactIn] = Field(default_factory=list)
    history: list[ChatMessageIn] = Field(default_factory=list)


class AnalyticsAiDiagnoseOut(BaseModel):
    summary: str
    findings: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class AnalyticsReportSectionsIn(BaseModel):
    kpi: bool = True
    anomaly: bool = True
    ledger: bool = True
    advice: bool = True


class AnalyticsAiReportIn(BaseModel):
    template: str = Field(default="shift", pattern="^(shift|weekly|incident)$")
    format: str = Field(default="wechat", pattern="^(wechat|markdown)$")
    sections: AnalyticsReportSectionsIn = Field(default_factory=AnalyticsReportSectionsIn)
    focus_prompt: str = Field(default="", max_length=600)
    range_label: str = Field(default="近 24h", max_length=120)
    step_label: str = Field(default="5m", max_length=32)
    series_facts: list[AnalyticsSeriesFactIn] = Field(default_factory=list)
    ledger_summary: dict[str, Any] = Field(default_factory=dict)


class AnalyticsAiReportOut(BaseModel):
    report: str


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            loaded = json.loads(raw_args)
            if isinstance(loaded, dict):
                return loaded
        except ValueError:
            return {}
    return {}


async def _invoke_llm_with_kb_tools(
    *,
    redis: Any,
    cfg: LlmRuntimeConfig,
    messages: list[dict[str, str]],
    site_id: int | None,
    scene_label: str,
    enable_tools: bool,
    timeout: float = 45.0,
) -> LlmCallResult:
    if not enable_tools:
        return await _invoke_llm(cfg, messages, temperature=0.2, json_mode=True, timeout=timeout)

    base = normalize_base_url(cfg.base_url)
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    tools = get_kb_tool_schemas(cfg.api_mode)
    total_in = 0
    total_out = 0
    total_tok = 0
    start_all = time.perf_counter()

    if cfg.api_mode == "responses":
        endpoint = f"{base}/responses"
        system_parts = [m["content"] for m in messages if m.get("role") == "system" and m.get("content")]
        instructions = "\n\n".join(system_parts)
        input_items: list[dict[str, Any]] = [
            {"role": m["role"], "content": m["content"]}
            for m in messages
            if m.get("role") != "system"
        ]
        async with httpx.AsyncClient(timeout=timeout) as client:
            for round_idx in range(4):
                req_body: dict[str, Any] = {
                    "model": cfg.model,
                    "input": input_items,
                    "temperature": 0.2,
                    "text": {"format": {"type": "json_object"}},
                }
                if instructions:
                    req_body["instructions"] = instructions
                if round_idx < 3:
                    req_body["tools"] = tools

                resp = await client.post(endpoint, headers=headers, json=req_body)
                if resp.status_code in {400, 422} and round_idx == 0 and "tools" in req_body:
                    return await _invoke_llm(cfg, messages, temperature=0.2, json_mode=True, timeout=timeout)
                if resp.status_code >= 400:
                    raise RuntimeError(f"LLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}")

                body = resp.json()
                in_t, out_t, tot_t = _extract_usage_tokens(body)
                total_in += in_t
                total_out += out_t
                total_tok += tot_t

                output_items = body.get("output") if isinstance(body.get("output"), list) else []
                fn_calls = [
                    it for it in output_items if isinstance(it, dict) and it.get("type") == "function_call"
                ]
                if not fn_calls or round_idx >= 3:
                    content = _extract_responses_text(body)
                    return LlmCallResult(
                        content=content,
                        prompt_tokens=total_in,
                        completion_tokens=total_out,
                        total_tokens=total_tok,
                        latency_ms=max(1, int((time.perf_counter() - start_all) * 1000)),
                    )

                for call in fn_calls:
                    input_items.append(call)
                    call_id = str(call.get("call_id") or call.get("id") or "")
                    fn_name = str(call.get("name") or "")
                    fn_args = _parse_tool_args(call.get("arguments"))
                    tool_out = await execute_kb_tool(
                        redis,
                        tool_name=fn_name,
                        arguments=fn_args,
                        site_id=site_id,
                        scene_label=scene_label,
                    )
                    input_items.append(
                        {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": tool_out,
                        }
                    )
    else:
        endpoint = f"{base}/chat/completions"
        conv: list[dict[str, Any]] = [dict(m) for m in messages]
        async with httpx.AsyncClient(timeout=timeout) as client:
            for round_idx in range(4):
                req_body = {
                    "model": cfg.model,
                    "messages": conv,
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                }
                if round_idx < 3:
                    req_body["tools"] = tools
                    req_body["tool_choice"] = "auto"

                resp = await client.post(endpoint, headers=headers, json=req_body)
                if resp.status_code in {400, 422} and round_idx == 0 and "tools" in req_body:
                    return await _invoke_llm(cfg, messages, temperature=0.2, json_mode=True, timeout=timeout)
                if resp.status_code >= 400:
                    raise RuntimeError(f"LLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}")

                body = resp.json()
                in_t, out_t, tot_t = _extract_usage_tokens(body)
                total_in += in_t
                total_out += out_t
                total_tok += tot_t

                msg = body.get("choices", [{}])[0].get("message", {})
                tool_calls = msg.get("tool_calls") if isinstance(msg, dict) else None
                if not isinstance(tool_calls, list) or not tool_calls or round_idx >= 3:
                    content = str(msg.get("content", "") if isinstance(msg, dict) else "").strip()
                    return LlmCallResult(
                        content=content,
                        prompt_tokens=total_in,
                        completion_tokens=total_out,
                        total_tokens=total_tok,
                        latency_ms=max(1, int((time.perf_counter() - start_all) * 1000)),
                    )

                conv.append(msg)
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tc_id = str(tc.get("id") or "")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    fn_name = str(fn.get("name") or "")
                    fn_args = _parse_tool_args(fn.get("arguments"))
                    tool_out = await execute_kb_tool(
                        redis,
                        tool_name=fn_name,
                        arguments=fn_args,
                        site_id=site_id,
                        scene_label=scene_label,
                    )
                    conv.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": tool_out,
                        }
                    )

    return await _invoke_llm(cfg, messages, temperature=0.2, json_mode=True, timeout=timeout)


async def _call_llm_json(
    *,
    redis: Any,
    user_id: int,
    site_id: int | None,
    site_name: str,
    scene: str,
    cfg: LlmRuntimeConfig,
    messages: list[dict[str, str]],
    timeout: float = 45.0,
) -> dict[str, Any]:
    scene_label = SCENE_LABELS.get(scene, scene)
    kb_block, has_tool_docs = await build_kb_system_block(
        redis,
        site_id=site_id,
        scene_label=scene_label,
    )
    enriched_messages = [dict(m) for m in messages]
    if kb_block:
        if enriched_messages and enriched_messages[0].get("role") == "system":
            enriched_messages[0]["content"] = f"{enriched_messages[0]['content']}{kb_block}"
        else:
            enriched_messages.insert(0, {"role": "system", "content": kb_block.strip()})

    result: LlmCallResult | None = None
    try:
        result = await _invoke_llm_with_kb_tools(
            redis=redis,
            cfg=cfg,
            messages=enriched_messages,
            site_id=site_id,
            scene_label=scene_label,
            enable_tools=has_tool_docs,
            timeout=timeout,
        )
        parsed = _extract_json_object(result.content)
        await _record_ai_usage(
            redis,
            user_id=user_id,
            site_id=site_id,
            site_name=site_name,
            scene=scene,
            cfg=cfg,
            result=result,
            ok=True,
        )
        return parsed
    except Exception as exc:  # noqa: BLE001
        await _record_ai_usage(
            redis,
            user_id=user_id,
            site_id=site_id,
            site_name=site_name,
            scene=scene,
            cfg=cfg,
            result=result,
            ok=False,
            error=str(exc),
        )
        raise


def _extract_var_unit(var: ScadaVariable) -> str:
    meta = var.meta if isinstance(var.meta, dict) else {}
    unit = meta.get("unit")
    return str(unit).strip() if isinstance(unit, str) else ""


async def ai_query_analytics(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    user_id: int,
    payload: AnalyticsAiQueryIn,
) -> AnalyticsAiQueryOut:
    cfg = await _require_user_llm_ready(redis, user_id)

    site, variables, rules, _ = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")

    var_by_id = {v.id: v for v in variables}
    catalog = [
        {
            "id": v.id,
            "name": v.name,
            "details": v.details or "",
            "group": v.group or "",
            "unit": _extract_var_unit(v),
            "manual": bool(v.local),
        }
        for v in variables[:150]
    ]
    alert_ids = [r.variable_id for r in rules]

    system_prompt = (
        "你是河图工业水务 SCADA 数据分析系统的自然语言查数助手。\n"
        "根据用户的中文查询需求与站点真实点位清单，挑选最匹配的 1~6 个点位 ID、合适的时间范围、步长和视图模式。\n"
        "严格规则：\n"
        "1. variable_ids 只能从清单中真实存在的 id 里选，绝对禁止编造。\n"
        "2. time_range 只能是 '1h'、'6h'、'24h'、'7d' 之一。\n"
        "3. step 只能是 15、60、300、900、3600 之一（24h 默认 300，7d 默认 3600，1h 默认 60）。\n"
        "4. view_mode 只能是 'dual'（1~2种量纲）、'stacked'（3种以上量纲分图堆叠）或 'normalized'（用户明确要求看相关性/归一化波动）。\n"
        "5. 必须仅输出合法 JSON："
        '{"variable_ids": [1, 2], "time_range": "24h", "step": 300, "view_mode": "dual", "summary": "一句中文说明匹配了哪些点位"}'
    )
    context_json = json.dumps(
        {"site_name": site.name, "alert_variable_ids": alert_ids, "variables": catalog},
        ensure_ascii=False,
    )
    parsed = await _call_llm_json(
        redis=redis,
        user_id=user_id,
        site_id=site.id,
        site_name=site.name,
        scene="analytics_query",
        cfg=cfg,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"站点点位清单：\n{context_json}\n\n用户需求：{payload.prompt.strip()}"},
        ],
    )

    raw_ids = parsed.get("variable_ids")
    valid_ids: list[int] = []
    if isinstance(raw_ids, list):
        for item in raw_ids:
            if isinstance(item, int) and item in var_by_id and item not in valid_ids:
                valid_ids.append(item)
            if len(valid_ids) >= 6:
                break
    if not valid_ids:
        raise ValueError("未能从当前站点匹配到相关监测点位，请尝试描述更具体的指标名称")

    time_range = str(parsed.get("time_range") or "24h")
    if time_range not in {"1h", "6h", "24h", "7d"}:
        time_range = "24h"

    raw_step = parsed.get("step")
    step = int(raw_step) if isinstance(raw_step, int) and raw_step in {15, 60, 300, 900, 3600} else (
        3600 if time_range == "7d" else 60 if time_range == "1h" else 300
    )

    distinct_units = {_extract_var_unit(var_by_id[vid]) or var_by_id[vid].name for vid in valid_ids}
    view_mode = str(parsed.get("view_mode") or ("stacked" if len(distinct_units) >= 3 else "dual"))
    if view_mode not in {"dual", "normalized", "stacked"}:
        view_mode = "stacked" if len(distinct_units) >= 3 else "dual"

    matched_names = "、".join((var_by_id[vid].details or var_by_id[vid].name) for vid in valid_ids[:4])
    summary = str(parsed.get("summary") or f"已为你匹配：{matched_names}（{time_range}）").strip()[:140]
    return AnalyticsAiQueryOut(
        variable_ids=valid_ids,
        time_range=time_range,
        step=step,
        view_mode=view_mode,
        summary=summary,
    )


async def ai_diagnose_analytics(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    user_id: int,
    payload: AnalyticsAiDiagnoseIn,
) -> AnalyticsAiDiagnoseOut:
    cfg = await _require_user_llm_ready(redis, user_id)

    site, _, rules, _ = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")
    if not payload.series_facts:
        raise ValueError("当前没有可供诊断的曲线数据，请先选择变量查询")

    var_ids = {f.variable_id for f in payload.series_facts}
    matched_rules = [
        {"variable_id": r.variable_id, "name": r.name, "type": r.alert_type, "threshold": r.threshold}
        for r in rules
        if r.variable_id in var_ids
    ]

    system_prompt = (
        "你是养殖尾水处理工艺与 SCADA 时序数据诊断专家。\n"
        "严格基于提供的实测统计数据（series_facts）与告警规则进行客观分析，所有数字必须直接引用输入数据，严禁编造未出现的数值或传感器。\n"
        "严禁输出学术统计学黑话（如 Pearson r），用运维人员一眼能懂的工艺语言表达。\n"
        "必须仅输出合法 JSON："
        '{"summary": "一句话核心诊断结论", "findings": ["发现1（引用真实数值与时刻）", "发现2"], "suggestions": ["现场排查建议1", "现场排查建议2"]}'
    )
    fact_json = json.dumps(
        {
            "site_name": site.name,
            "range_label": payload.range_label,
            "window_label": payload.window_label,
            "series_facts": [f.model_dump() for f in payload.series_facts],
            "alert_rules": matched_rules,
        },
        ensure_ascii=False,
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"以下是本次实测曲线统计数据：\n{fact_json}"},
    ]
    for msg in payload.history[-6:]:
        messages.append({"role": msg.role, "content": msg.content})
    user_q = payload.prompt.strip() or (
        f"请重点分析 {payload.window_label} 时段的指标波动原因并给出养殖尾水工艺排查建议。"
        if payload.window_label
        else "请综合解读当前各指标的运行趋势、异常超标情况，并给出实用的现场排查建议。"
    )
    messages.append({"role": "user", "content": user_q})

    parsed = await _call_llm_json(
        redis=redis,
        user_id=user_id,
        site_id=site.id,
        site_name=site.name,
        scene="analytics_diagnose",
        cfg=cfg,
        messages=messages,
    )
    summary = str(parsed.get("summary") or "已完成当前时段曲线诊断。").strip()
    findings = [str(x).strip() for x in parsed.get("findings", []) if str(x).strip()][:5] if isinstance(parsed.get("findings"), list) else []
    suggestions = [str(x).strip() for x in parsed.get("suggestions", []) if str(x).strip()][:5] if isinstance(parsed.get("suggestions"), list) else []
    return AnalyticsAiDiagnoseOut(summary=summary, findings=findings, suggestions=suggestions)


async def ai_generate_analytics_report(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    user_id: int,
    payload: AnalyticsAiReportIn,
) -> AnalyticsAiReportOut:
    cfg = await _require_user_llm_ready(redis, user_id)

    site, _, _, _ = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")
    if not payload.series_facts:
        raise ValueError("当前没有曲线统计数据，请先选择变量查询后再生成报告")

    tpl_labels = {"shift": "交接班运行简报", "weekly": "周度运营复盘报告", "incident": "异常波动专报"}
    fmt_instruction = (
        "输出适合直接发微信/钉钉工作群的精简纯文本（不要使用 Markdown 星号或井号，使用【】和分点符号）。"
        if payload.format == "wechat"
        else "输出排版清晰的正式 Markdown 文档。"
    )
    focus_clause = (
        f"\n4. 用户的固定总结关注口径：{payload.focus_prompt.strip()}，请紧扣该口径提炼重点结论。"
        if payload.focus_prompt.strip()
        else ""
    )
    system_prompt = (
        f"你是养殖尾水处理厂运行简报撰写助手。请根据提供的实测统计数据生成【{tpl_labels.get(payload.template, '运行简报')}】。\n"
        f"{fmt_instruction}\n"
        "严格规则：\n"
        "1. 报告中出现的所有数值必须 100% 原样取自输入的 series_facts 与 ledger_summary，绝对禁止估算或编造任何数值。\n"
        "2. 仅包含 sections 中为 true 的板块，为 false 的板块不要输出。\n"
        f'3. 必须仅输出合法 JSON：{{"report": "完整报告正文"}}{focus_clause}'
    )
    fact_json = json.dumps(
        {
            "site_name": site.name,
            "range_label": payload.range_label,
            "step_label": payload.step_label,
            "sections": payload.sections.model_dump(),
            "series_facts": [f.model_dump() for f in payload.series_facts],
            "ledger_summary": payload.ledger_summary,
        },
        ensure_ascii=False,
    )
    parsed = await _call_llm_json(
        redis=redis,
        user_id=user_id,
        site_id=site.id,
        site_name=site.name,
        scene="analytics_report",
        cfg=cfg,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"请依据以下实测数据生成报告：\n{fact_json}"},
        ],
    )
    report = str(parsed.get("report") or "").strip()
    if not report:
        raise ValueError("AI 未返回有效报告内容，请重试")
    return AnalyticsAiReportOut(report=report)


# ─────────────────────────────────────────────────────────────
# 告警规则阈值 AI 推荐（自动结合知识库红线、排放标准与当前实时读数）
# ─────────────────────────────────────────────────────────────


class AlertRuleAiRecommendIn(BaseModel):
    variable_id: int


class AlertRuleAiRecommendation(BaseModel):
    name: str
    alert_type: Literal["gt", "lt", "gte", "lte", "eq"] = "gt"
    threshold: float
    duration: str = "1m"
    alert_level: Literal["critical", "warning"] = "warning"
    description: str = ""
    reason: str = ""


class AlertRuleAiRecommendOut(BaseModel):
    variable_id: int
    variable_label: str
    live_value: float | None = None
    recommendations: list[AlertRuleAiRecommendation] = Field(default_factory=list)


async def ai_recommend_alert_rules(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    user_id: int,
    payload: AlertRuleAiRecommendIn,
) -> AlertRuleAiRecommendOut:
    cfg = await _require_user_llm_ready(redis, user_id)
    site, variables, rules, live_values = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")

    target_var = next((v for v in variables if v.id == payload.variable_id), None)
    if target_var is None:
        raise LookupError("目标监测点位不存在于当前站点")

    var_label = (target_var.details or "").strip() or target_var.name
    unit = _extract_var_unit(target_var)
    live_val = live_values.get(target_var.id)
    existing_rules = [
        {
            "name": r.name,
            "alert_type": r.alert_type,
            "threshold": r.threshold,
            "duration": r.duration,
            "alert_level": r.alert_level,
        }
        for r in rules
        if r.variable_id == target_var.id
    ]

    system_prompt = (
        "你是养殖污水处理 SCADA 系统的告警规则配置专家。\n"
        "请严格结合【企业运维知识库】中的池体量程红线、国家/地方排放标准与应急排查 SOP（必要时调用 kb_search/kb_read 查阅），"
        "为指定监测点位推荐 1~2 条最实用的 SCADA 告警规则（例如既有高限又有低限的指标如 DO、pH、液位可推荐 2 条；单向超标指标如 COD、氨氮推荐 1~2 级告警）。\n"
        "严格规则：\n"
        "1. 规则名称必须使用清晰易懂的中文点位名，不要用原始 PLC 英文编码。\n"
        "2. alert_type 只能是 'gt'、'lt'、'gte'、'lte'、'eq' 之一。\n"
        "3. duration 只能是 '0s'、'30s'、'1m'、'5m'、'15m' 之一（模拟量建议 1m 或 5m 防抖）。\n"
        "4. alert_level 只能是 'critical' 或 'warning'。\n"
        "5. description 必须给出 1~2 句具体的现场处置建议（结合知识库 SOP）。\n"
        "6. reason 必须明确说明阈值设定依据（优先注明引用的知识库文档标题或条款，如《KB-001 工艺红线总表》）。\n"
        "7. 必须仅输出合法 JSON："
        '{"recommendations": [{"name": "一级好氧池溶解氧偏低告警", "alert_type": "lt", "threshold": 1.5, "duration": "1m", "alert_level": "warning", "description": "检查罗茨风机频率与出口风压，排查曝气盘堵塞或进水冲击负荷", "reason": "依据《KB-001 工艺红线总表》好氧池 DO < 1.5 mg/L 硝化受阻"}]}'
    )
    context_json = json.dumps(
        {
            "site_name": site.name,
            "variable": {
                "id": target_var.id,
                "name": target_var.name,
                "details": target_var.details or "",
                "group": target_var.group or "",
                "type": target_var.type,
                "unit": unit,
                "live_value": round(live_val, 3) if live_val is not None else None,
            },
            "existing_rules_on_this_variable": existing_rules,
        },
        ensure_ascii=False,
    )
    parsed = await _call_llm_json(
        redis=redis,
        user_id=user_id,
        site_id=site.id,
        site_name=site.name,
        scene="alert_rule_recommend",
        cfg=cfg,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"请为以下监测点位推荐告警规则与阈值：\n{context_json}"},
        ],
    )

    raw_list = parsed.get("recommendations")
    valid_types = {"gt", "lt", "gte", "lte", "eq"}
    valid_durations = {"0s", "30s", "1m", "5m", "15m"}
    out_recs: list[AlertRuleAiRecommendation] = []
    if isinstance(raw_list, list):
        for item in raw_list[:3]:
            if not isinstance(item, dict):
                continue
            raw_th = item.get("threshold")
            if not isinstance(raw_th, (int, float)):
                continue
            atype_raw = str(item.get("alert_type") or "gt")
            atype: Literal["gt", "lt", "gte", "lte", "eq"] = (
                atype_raw if atype_raw in valid_types else "gt"  # type: ignore[assignment]
            )
            dur_raw = str(item.get("duration") or "1m")
            dur = dur_raw if dur_raw in valid_durations else "1m"
            lvl_raw = str(item.get("alert_level") or "warning")
            lvl: Literal["critical", "warning"] = "critical" if lvl_raw == "critical" else "warning"
            out_recs.append(
                AlertRuleAiRecommendation(
                    name=str(item.get("name") or f"{var_label}越限告警").strip()[:80],
                    alert_type=atype,
                    threshold=round(float(raw_th), 3),
                    duration=dur,
                    alert_level=lvl,
                    description=str(item.get("description") or "").strip()[:240],
                    reason=str(item.get("reason") or "").strip()[:200],
                )
            )

    if not out_recs:
        raise ValueError("AI 未能生成有效的阈值推荐，请重试")
    return AlertRuleAiRecommendOut(
        variable_id=target_var.id,
        variable_label=var_label,
        live_value=round(live_val, 3) if live_val is not None else None,
        recommendations=out_recs,
    )


# ─────────────────────────────────────────────────────────────
# 统一前端 Agent 对话代理（支持多模态 + Function Calling + 复用用户/平台 Key 与记账）
# ─────────────────────────────────────────────────────────────


class AgentToolCallOut(BaseModel):
    id: str
    name: str
    arguments: str


class AgentChatIn(BaseModel):
    scene: str = Field(default="scada_studio", min_length=1, max_length=64)
    site_id: int | None = None
    model: str | None = None
    messages: list[dict[str, Any]] = Field(..., min_length=1)
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=64, le=32768)
    has_images: bool = False


class AgentChatOut(BaseModel):
    content: str = ""
    tool_calls: list[AgentToolCallOut] = Field(default_factory=list)
    finish_reason: str = "stop"
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0


def _convert_messages_to_responses_input(
    messages: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    system_parts: list[str] = []
    input_items: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                system_parts.append(content)
            continue
        if role == "tool":
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                }
            )
            continue
        if role == "assistant" and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
            if isinstance(content, str) and content.strip():
                input_items.append({"role": "assistant", "content": content})
            for tc in msg["tool_calls"]:
                fn = tc.get("function") or {}
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": str(tc.get("id") or ""),
                        "name": str(fn.get("name") or tc.get("name") or ""),
                        "arguments": str(fn.get("arguments") or tc.get("arguments") or "{}"),
                    }
                )
            continue
        if isinstance(content, list):
            converted_parts: list[dict[str, Any]] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    converted_parts.append({"type": "input_text", "text": str(part.get("text") or "")})
                elif ptype == "image_url":
                    img_obj = part.get("image_url")
                    url = img_obj.get("url") if isinstance(img_obj, dict) else str(img_obj or "")
                    if url:
                        converted_parts.append({"type": "input_image", "image_url": url})
            input_items.append({"role": role, "content": converted_parts})
        else:
            input_items.append({"role": role, "content": str(content or "")})
    return "\n\n".join(system_parts), input_items


def _convert_tools_to_responses_format(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for t in tools:
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            converted.append(
                {
                    "type": "function",
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                }
            )
        else:
            converted.append(t)
    return converted


async def proxy_agent_chat(
    db: AsyncSession,
    redis: Any,
    user_id: int,
    payload: AgentChatIn,
) -> AgentChatOut:
    """统一前端 Agent 代理：复用用户/平台 LLM 配置、每日限额校验、双协议适配与用量记账。"""
    cfg, source, policy = await resolve_user_llm_config(redis, user_id)
    if source == "unconfigured" or not cfg.api_key or not cfg.base_url or not cfg.model:
        raise ValueError(
            "你尚未配置个人 AI 接口，请前往「系统设置 → 我的 AI 配置与用量」填写个人 OpenAI 兼容 API Key"
        )
    if policy.daily_limit > 0:
        today_calls = await _get_today_calls(redis, user_id)
        if today_calls >= policy.daily_limit:
            raise ValueError(f"今日 AI 调用次数已达上限（{policy.daily_limit} 次/天）")

    effective_model = (payload.model or "").strip() or cfg.model
    effective_cfg = LlmRuntimeConfig(
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        model=effective_model,
        api_mode=cfg.api_mode,
    )

    site_name = ""
    if payload.site_id is not None:
        site = await db.get(ScadaSite, payload.site_id)
        if site is not None:
            site_name = site.name

    base = normalize_base_url(effective_cfg.base_url)
    headers = {
        "Authorization": f"Bearer {effective_cfg.api_key}",
        "Content-Type": "application/json",
    }
    start = time.perf_counter()

    if effective_cfg.api_mode == "responses":
        endpoint = f"{base}/responses"
        instructions, input_items = _convert_messages_to_responses_input(payload.messages)
        req_body: dict[str, Any] = {
            "model": effective_cfg.model,
            "input": input_items,
            "temperature": payload.temperature,
            "max_output_tokens": payload.max_tokens,
        }
        if instructions:
            req_body["instructions"] = instructions
        if payload.tools:
            req_body["tools"] = _convert_tools_to_responses_format(payload.tools)
            if payload.tool_choice is not None:
                req_body["tool_choice"] = payload.tool_choice
    else:
        endpoint = f"{base}/chat/completions"
        req_body = {
            "model": effective_cfg.model,
            "messages": payload.messages,
            "temperature": payload.temperature,
            "max_tokens": payload.max_tokens,
        }
        if payload.tools:
            req_body["tools"] = payload.tools
            if payload.tool_choice is not None:
                req_body["tool_choice"] = payload.tool_choice

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(endpoint, headers=headers, json=req_body)
    except Exception as exc:
        await _record_ai_usage(
            redis,
            user_id=user_id,
            site_id=payload.site_id,
            site_name=site_name,
            scene=payload.scene,
            cfg=effective_cfg,
            result=None,
            ok=False,
            error=str(exc),
        )
        raise RuntimeError(f"AI 上游网络异常: {exc}") from exc

    latency_ms = max(1, int((time.perf_counter() - start) * 1000))
    if resp.status_code >= 400:
        err_msg = f"LLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}"
        await _record_ai_usage(
            redis,
            user_id=user_id,
            site_id=payload.site_id,
            site_name=site_name,
            scene=payload.scene,
            cfg=effective_cfg,
            result=None,
            ok=False,
            error=err_msg,
        )
        raise RuntimeError(err_msg)

    body = resp.json()
    in_tok, out_tok, tot_tok = _extract_usage_tokens(body)
    tool_calls_out: list[AgentToolCallOut] = []
    content_text = ""
    finish_reason = "stop"

    if effective_cfg.api_mode == "responses":
        content_text = _extract_responses_text(body)
        for item in body.get("output") or []:
            if isinstance(item, dict) and item.get("type") == "function_call":
                tool_calls_out.append(
                    AgentToolCallOut(
                        id=str(item.get("call_id") or item.get("id") or f"call_{len(tool_calls_out)}"),
                        name=str(item.get("name") or ""),
                        arguments=str(item.get("arguments") or "{}"),
                    )
                )
        if tool_calls_out:
            finish_reason = "tool_calls"
    else:
        choice = (body.get("choices") or [{}])[0]
        finish_reason = str(choice.get("finish_reason") or "stop")
        msg_obj = choice.get("message") or {}
        content_text = str(msg_obj.get("content") or "")
        for tc in msg_obj.get("tool_calls") or []:
            fn = tc.get("function") or {}
            tool_calls_out.append(
                AgentToolCallOut(
                    id=str(tc.get("id") or f"call_{len(tool_calls_out)}"),
                    name=str(fn.get("name") or ""),
                    arguments=str(fn.get("arguments") or "{}"),
                )
            )

    await _record_ai_usage(
        redis,
        user_id=user_id,
        site_id=payload.site_id,
        site_name=site_name,
        scene=payload.scene,
        cfg=effective_cfg,
        result=LlmCallResult(
            content=content_text,
            prompt_tokens=in_tok,
            completion_tokens=out_tok,
            total_tokens=tot_tok,
            latency_ms=latency_ms,
        ),
        ok=True,
    )

    return AgentChatOut(
        content=content_text,
        tool_calls=tool_calls_out,
        finish_reason=finish_reason,
        model=str(body.get("model") or effective_cfg.model),
        prompt_tokens=in_tok,
        completion_tokens=out_tok,
        total_tokens=tot_tok,
        latency_ms=latency_ms,
    )
