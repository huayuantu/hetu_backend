from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from redis.asyncio import Redis
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis
from app.domains.auth.deps import require_admin
from app.domains.portal.schemas import PortalLeadCreateIn, PortalLeadListOut, PortalLeadOut
from app.models.existing import SysUser
from app.models.v2_tables import PortalDemoLead

router = APIRouter(prefix="/api/v2/portal", tags=["portal"])

LEAD_RATE_LIMIT = 5
LEAD_RATE_WINDOW_SECONDS = 600


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return request.client.host[:64]
    return "unknown"


def _to_lead_out(item: PortalDemoLead) -> PortalLeadOut:
    return PortalLeadOut(
        id=item.id,
        org_name=item.org_name,
        contact=item.contact,
        note=item.note,
        source_host=item.source_host,
        status=item.status,
        created_at=item.created_at,
    )


@router.post("/leads", response_model=PortalLeadOut, status_code=status.HTTP_201_CREATED)
async def create_portal_lead(
    payload: PortalLeadCreateIn,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> PortalLeadOut:
    """官网门户公开预约提交接口（带 Redis 按 IP 限流防刷）"""
    client_ip = _extract_client_ip(request)
    rate_key = f"portal:lead:rate:{client_ip}"
    count = await redis.incr(rate_key)
    if count == 1:
        await redis.expire(rate_key, LEAD_RATE_WINDOW_SECONDS)
    if count > LEAD_RATE_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="提交过于频繁，请 10 分钟后再试",
        )

    ua = (request.headers.get("user-agent") or "")[:256] or None
    lead = PortalDemoLead(
        org_name=payload.org_name,
        contact=payload.contact,
        note=payload.note,
        source_host=payload.source_host or "hetu.xinhong.tech",
        client_ip=client_ip,
        user_agent=ua,
        status="new",
    )
    db.add(lead)
    await db.commit()
    await db.refresh(lead)
    return _to_lead_out(lead)


@router.get("/leads", response_model=PortalLeadListOut)
async def list_portal_leads(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: Annotated[SysUser, Depends(require_admin)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PortalLeadListOut:
    """管理员查看官网预约线索列表"""
    total_stmt = select(func.count()).select_from(PortalDemoLead)
    total = int((await db.execute(total_stmt)).scalar_one())

    stmt = (
        select(PortalDemoLead)
        .order_by(desc(PortalDemoLead.created_at), desc(PortalDemoLead.id))
        .limit(limit)
        .offset(offset)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return PortalLeadListOut(total=total, items=[_to_lead_out(r) for r in rows])
