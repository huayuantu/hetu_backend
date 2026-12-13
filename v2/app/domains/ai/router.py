"""AI 助手配置（按用户独立 Key、双协议与上游模型拉取）、用量统计、全局知识库与业务编排 API 路由。"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis
from app.domains.ai.kb import (
    KbDocCreateIn,
    KbDocRecord,
    KbDocUpdateIn,
    KbFileParseIn,
    KbListOut,
    KbParsedPreviewOut,
    KbTestQueryIn,
    KbTestQueryOut,
    KbUrlFetchIn,
    create_kb_doc,
    delete_kb_doc,
    fetch_url_to_markdown,
    get_kb_doc,
    list_kb_docs,
    parse_uploaded_file_base64,
    resync_url_kb_doc,
    search_kb_docs,
    seed_missing_industry_docs,
    update_kb_doc,
)
from app.domains.ai.service import (
    AdminUsersAiUsageOut,
    AgentChatIn,
    AgentChatOut,
    AiComposeIn,
    AiComposeOut,
    AiPolicyOut,
    AiPolicyUpdateIn,
    AlertRuleAiRecommendIn,
    AlertRuleAiRecommendOut,
    AnalyticsAiDiagnoseIn,
    AnalyticsAiDiagnoseOut,
    AnalyticsAiQueryIn,
    AnalyticsAiQueryOut,
    AnalyticsAiReportIn,
    AnalyticsAiReportOut,
    LlmConfigOut,
    LlmConfigUpdateIn,
    LlmModelsIn,
    LlmModelsOut,
    LlmRuntimeConfig,
    LlmTestIn,
    LlmTestOut,
    SiteInventoryOut,
    UserAiConfigOut,
    UserAiUsageOut,
    ai_diagnose_analytics,
    ai_generate_analytics_report,
    ai_query_analytics,
    ai_recommend_alert_rules,
    build_site_inventory,
    compose_dashboard,
    delete_user_llm_config,
    fetch_upstream_models,
    get_admin_users_ai_usage,
    get_ai_policy,
    get_llm_config,
    get_user_ai_config_out,
    get_user_ai_usage,
    get_user_personal_llm_config,
    normalize_base_url,
    proxy_agent_chat,
    save_ai_policy,
    save_llm_config,
    save_user_llm_config,
    test_llm_connection,
    to_config_out,
)
from app.domains.auth.deps import get_current_user, require_admin
from app.models.existing import SysUser

router = APIRouter(tags=["ai"])


# ─────────────────────────────────────────────────────────────
# 个人 AI 配置、上游模型拉取、连通性测试与个人用量统计
# ─────────────────────────────────────────────────────────────


@router.get("/api/v2/me/ai/config", response_model=UserAiConfigOut)
async def get_my_ai_config(
    user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
) -> UserAiConfigOut:
    return await get_user_ai_config_out(redis, user.id)


@router.put("/api/v2/me/ai/config", response_model=UserAiConfigOut)
async def update_my_ai_config(
    payload: LlmConfigUpdateIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
) -> UserAiConfigOut:
    await save_user_llm_config(redis, user.id, payload)
    return await get_user_ai_config_out(redis, user.id)


@router.delete("/api/v2/me/ai/config", response_model=UserAiConfigOut)
async def clear_my_ai_config(
    user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
) -> UserAiConfigOut:
    await delete_user_llm_config(redis, user.id)
    return await get_user_ai_config_out(redis, user.id)


@router.post("/api/v2/me/ai/test", response_model=LlmTestOut)
async def test_my_ai_config(
    payload: LlmTestIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
) -> LlmTestOut:
    saved = await get_user_personal_llm_config(redis, user.id)
    effective = LlmRuntimeConfig(
        base_url=normalize_base_url(payload.base_url)
        if payload.base_url
        else (saved.base_url if saved else ""),
        model=payload.model.strip() if payload.model else (saved.model if saved else ""),
        api_mode=payload.api_mode or (saved.api_mode if saved else "chat_completions"),
        api_key=payload.api_key.strip()
        if payload.api_key and payload.api_key.strip()
        else (saved.api_key if saved else ""),
    )
    return await test_llm_connection(effective)


@router.post("/api/v2/me/ai/models", response_model=LlmModelsOut)
async def list_my_ai_models(
    payload: LlmModelsIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
) -> LlmModelsOut:
    saved = await get_user_personal_llm_config(redis, user.id)
    effective = LlmRuntimeConfig(
        base_url=normalize_base_url(payload.base_url)
        if payload.base_url
        else (saved.base_url if saved else ""),
        api_key=payload.api_key.strip()
        if payload.api_key and payload.api_key.strip()
        else (saved.api_key if saved else ""),
        model="",
    )
    return await fetch_upstream_models(effective)


@router.get("/api/v2/me/ai/usage", response_model=UserAiUsageOut)
async def get_my_ai_usage(
    user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
) -> UserAiUsageOut:
    return await get_user_ai_usage(redis, user.id, month=month)


# ─────────────────────────────────────────────────────────────
# 管理员：AI 限额策略、全员用量汇总与代配专属 Key
# ─────────────────────────────────────────────────────────────


@router.get("/api/v2/admin/ai/policy", response_model=AiPolicyOut)
async def read_admin_ai_policy(
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AiPolicyOut:
    return await get_ai_policy(redis)


@router.put("/api/v2/admin/ai/policy", response_model=AiPolicyOut)
async def update_admin_ai_policy(
    payload: AiPolicyUpdateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AiPolicyOut:
    return await save_ai_policy(redis, payload)


@router.get("/api/v2/admin/ai/users-usage", response_model=AdminUsersAiUsageOut)
async def list_admin_users_ai_usage(
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
) -> AdminUsersAiUsageOut:
    return await get_admin_users_ai_usage(db, redis, month=month)


@router.put("/api/v2/admin/ai/users/{target_user_id}/config", response_model=UserAiConfigOut)
async def admin_assign_user_ai_config(
    target_user_id: int,
    payload: LlmConfigUpdateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> UserAiConfigOut:
    target = await db.get(SysUser, target_user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="目标用户不存在")
    await save_user_llm_config(redis, target_user_id, payload)
    return await get_user_ai_config_out(redis, target_user_id)


@router.delete("/api/v2/admin/ai/users/{target_user_id}/config", response_model=UserAiConfigOut)
async def admin_clear_user_ai_config(
    target_user_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> UserAiConfigOut:
    target = await db.get(SysUser, target_user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="目标用户不存在")
    await delete_user_llm_config(redis, target_user_id)
    return await get_user_ai_config_out(redis, target_user_id)


@router.post("/api/v2/admin/ai/users/{target_user_id}/models", response_model=LlmModelsOut)
async def admin_list_user_ai_models(
    target_user_id: int,
    payload: LlmModelsIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> LlmModelsOut:
    saved = await get_user_personal_llm_config(redis, target_user_id)
    effective = LlmRuntimeConfig(
        base_url=normalize_base_url(payload.base_url)
        if payload.base_url
        else (saved.base_url if saved else ""),
        api_key=payload.api_key.strip()
        if payload.api_key and payload.api_key.strip()
        else (saved.api_key if saved else ""),
        model="",
    )
    return await fetch_upstream_models(effective)


@router.get("/api/v2/admin/ai/config", response_model=LlmConfigOut)
async def get_ai_config(
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> LlmConfigOut:
    cfg = await get_llm_config(redis)
    return to_config_out(cfg)


@router.put("/api/v2/admin/ai/config", response_model=LlmConfigOut)
async def update_ai_config(
    payload: LlmConfigUpdateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> LlmConfigOut:
    updated = await save_llm_config(redis, payload)
    return to_config_out(updated)


@router.post("/api/v2/admin/ai/test", response_model=LlmTestOut)
async def test_ai_config(
    payload: LlmTestIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> LlmTestOut:
    saved = await get_llm_config(redis)
    effective = LlmRuntimeConfig(
        base_url=normalize_base_url(payload.base_url) if payload.base_url else saved.base_url,
        model=payload.model.strip() if payload.model else saved.model,
        api_mode=payload.api_mode or saved.api_mode,
        api_key=payload.api_key.strip() if payload.api_key and payload.api_key.strip() else saved.api_key,
    )
    return await test_llm_connection(effective)


# ─────────────────────────────────────────────────────────────
# 全应用 Agent 共享知识库管理（文档 CRUD、文件/URL 解析、查库测试）
# ─────────────────────────────────────────────────────────────


@router.get("/api/v2/ai/kb/docs", response_model=KbListOut)
async def api_list_kb_docs(
    _user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
    site_id: int | None = Query(default=None),
    category: str | None = Query(default=None),
    keyword: str | None = Query(default=None),
) -> KbListOut:
    return await list_kb_docs(redis, site_id=site_id, category=category, keyword=keyword)


@router.get("/api/v2/ai/kb/docs/{doc_id}", response_model=KbDocRecord)
async def api_get_kb_doc(
    doc_id: str,
    _user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
) -> KbDocRecord:
    doc = await get_kb_doc(redis, doc_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库文档不存在")
    return doc


@router.post("/api/v2/ai/kb/docs", response_model=KbDocRecord)
async def api_create_kb_doc(
    payload: KbDocCreateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> KbDocRecord:
    return await create_kb_doc(redis, payload)


@router.put("/api/v2/ai/kb/docs/{doc_id}", response_model=KbDocRecord)
async def api_update_kb_doc(
    doc_id: str,
    payload: KbDocUpdateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> KbDocRecord:
    updated = await update_kb_doc(redis, doc_id, payload)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库文档不存在")
    return updated


@router.delete("/api/v2/ai/kb/docs/{doc_id}")
async def api_delete_kb_doc(
    doc_id: str,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> dict[str, bool]:
    ok = await delete_kb_doc(redis, doc_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库文档不存在")
    return {"ok": True}


@router.post("/api/v2/ai/kb/parse-file", response_model=KbParsedPreviewOut)
async def api_parse_kb_file(
    payload: KbFileParseIn,
    _user: Annotated[SysUser, Depends(require_admin)],
) -> KbParsedPreviewOut:
    return parse_uploaded_file_base64(payload.filename, payload.content_base64)


@router.post("/api/v2/ai/kb/fetch-url", response_model=KbParsedPreviewOut)
async def api_fetch_kb_url(
    payload: KbUrlFetchIn,
    _user: Annotated[SysUser, Depends(require_admin)],
) -> KbParsedPreviewOut:
    return await fetch_url_to_markdown(payload.url)


@router.post("/api/v2/ai/kb/docs/{doc_id}/resync", response_model=KbDocRecord)
async def api_resync_kb_doc(
    doc_id: str,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> KbDocRecord:
    doc, err = await resync_url_kb_doc(redis, doc_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err or "重新抓取失败")
    return doc


@router.post("/api/v2/ai/kb/seed-defaults")
async def api_seed_kb_defaults(
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> dict[str, int]:
    added = await seed_missing_industry_docs(redis)
    return {"added": added}


@router.post("/api/v2/ai/kb/test-query", response_model=KbTestQueryOut)
async def api_test_kb_query(
    payload: KbTestQueryIn,
    _user: Annotated[SysUser, Depends(get_current_user)],
    redis: Annotated[Any, Depends(get_redis)],
) -> KbTestQueryOut:
    listing = await list_kb_docs(redis, site_id=payload.site_id, enabled_only=True)
    pinned_titles = [f"[{d.id}] {d.title}" for d in listing.docs if d.mode == "pinned"]
    hits = await search_kb_docs(redis, payload.query, site_id=payload.site_id, limit=5)
    return KbTestQueryOut(
        query=payload.query,
        site_id=payload.site_id,
        pinned_docs=pinned_titles,
        hits=hits,
    )


# ─────────────────────────────────────────────────────────────
# 站点 AI 业务能力（按调用用户独立鉴权、计费与限流 + 自动共享知识库）
# ─────────────────────────────────────────────────────────────


@router.get("/api/v2/sites/{site_id}/dashboard/ai-inventory", response_model=SiteInventoryOut)
async def get_dashboard_ai_inventory(
    site_id: int,
    user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> SiteInventoryOut:
    inventory = await build_site_inventory(db, redis, site_id, user.id)
    if inventory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="站点不存在")
    return inventory


@router.post("/api/v2/sites/{site_id}/dashboard/ai-compose", response_model=AiComposeOut)
async def compose_site_dashboard(
    site_id: int,
    payload: AiComposeIn,
    user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AiComposeOut:
    try:
        return await compose_dashboard(db, redis, site_id, user.id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/api/v2/sites/{site_id}/analytics/ai-query", response_model=AnalyticsAiQueryOut)
async def analytics_ai_query(
    site_id: int,
    payload: AnalyticsAiQueryIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AnalyticsAiQueryOut:
    try:
        return await ai_query_analytics(db, redis, site_id, user.id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/api/v2/sites/{site_id}/analytics/ai-diagnose", response_model=AnalyticsAiDiagnoseOut)
async def analytics_ai_diagnose(
    site_id: int,
    payload: AnalyticsAiDiagnoseIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AnalyticsAiDiagnoseOut:
    try:
        return await ai_diagnose_analytics(db, redis, site_id, user.id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/api/v2/sites/{site_id}/analytics/ai-report", response_model=AnalyticsAiReportOut)
async def analytics_ai_report(
    site_id: int,
    payload: AnalyticsAiReportIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AnalyticsAiReportOut:
    try:
        return await ai_generate_analytics_report(db, redis, site_id, user.id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/api/v2/sites/{site_id}/alerts/ai-recommend", response_model=AlertRuleAiRecommendOut)
async def alerts_ai_recommend(
    site_id: int,
    payload: AlertRuleAiRecommendIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AlertRuleAiRecommendOut:
    try:
        return await ai_recommend_alert_rules(db, redis, site_id, user.id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/api/v2/ai/chat", response_model=AgentChatOut)
async def unified_agent_chat_proxy(
    payload: AgentChatIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AgentChatOut:
    try:
        return await proxy_agent_chat(db, redis, user.id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
