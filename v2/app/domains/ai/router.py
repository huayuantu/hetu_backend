"""AI 助手配置与总览构建 API 路由。"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis
from app.domains.ai.service import (
    AiComposeIn,
    AiComposeOut,
    AnalyticsAiDiagnoseIn,
    AnalyticsAiDiagnoseOut,
    AnalyticsAiQueryIn,
    AnalyticsAiQueryOut,
    AnalyticsAiReportIn,
    AnalyticsAiReportOut,
    LlmConfigOut,
    LlmConfigUpdateIn,
    LlmRuntimeConfig,
    LlmTestIn,
    LlmTestOut,
    SiteInventoryOut,
    ai_diagnose_analytics,
    ai_generate_analytics_report,
    ai_query_analytics,
    build_site_inventory,
    compose_dashboard,
    get_llm_config,
    normalize_base_url,
    save_llm_config,
    test_llm_connection,
    to_config_out,
)
from app.domains.auth.deps import get_current_user, require_admin
from app.models.existing import SysUser

router = APIRouter(tags=["ai"])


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
        api_key=payload.api_key.strip() if payload.api_key and payload.api_key.strip() else saved.api_key,
    )
    return await test_llm_connection(effective)


@router.get("/api/v2/sites/{site_id}/dashboard/ai-inventory", response_model=SiteInventoryOut)
async def get_dashboard_ai_inventory(
    site_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> SiteInventoryOut:
    inventory = await build_site_inventory(db, redis, site_id)
    if inventory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="站点不存在")
    return inventory


@router.post("/api/v2/sites/{site_id}/dashboard/ai-compose", response_model=AiComposeOut)
async def compose_site_dashboard(
    site_id: int,
    payload: AiComposeIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AiComposeOut:
    try:
        return await compose_dashboard(db, redis, site_id, payload)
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
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AnalyticsAiQueryOut:
    try:
        return await ai_query_analytics(db, redis, site_id, payload)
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
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AnalyticsAiDiagnoseOut:
    try:
        return await ai_diagnose_analytics(db, redis, site_id, payload)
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
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AnalyticsAiReportOut:
    try:
        return await ai_generate_analytics_report(db, redis, site_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
