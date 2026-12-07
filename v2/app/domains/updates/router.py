import hmac
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.redis import get_redis
from app.domains.auth.deps import get_current_user, require_admin, resolve_user_role
from app.domains.updates.schemas import (
    ArchType,
    ChannelType,
    PlatformType,
    ReleaseCreateIn,
    ReleaseOut,
    ReleasePatchIn,
    UpdateCheckOut,
    UpdateLogCreateIn,
    UpdateLogOut,
)
from app.domains.updates.service import (
    evaluate_update,
    parse_semver,
    select_latest_release,
    validate_download_url,
)
from app.models.existing import SysUser
from app.models.v2_tables import AppRelease, AppUpdateLog

router = APIRouter(prefix="/api/v2/updates", tags=["updates"])
_optional_bearer = HTTPBearer(auto_error=False)

UPDATE_LOG_RATE_LIMIT = 30
UPDATE_LOG_RATE_WINDOW_SECONDS = 60


def _to_release_out(item: AppRelease) -> ReleaseOut:
    return ReleaseOut(
        id=item.id,
        version=item.version,
        channel=item.channel,
        platform=item.platform,
        arch=item.arch,
        download_url=item.download_url,
        sha256=item.sha256,
        file_size=item.file_size,
        release_notes=item.release_notes,
        min_version=item.min_version,
        force_update=item.force_update,
        is_active=item.is_active,
        published_at=item.published_at,
        created_at=item.created_at,
    )


def _to_log_out(item: AppUpdateLog) -> UpdateLogOut:
    return UpdateLogOut(
        id=item.id,
        client_version=item.client_version,
        target_version=item.target_version,
        platform=item.platform,
        arch=item.arch,
        status=item.status,
        error_message=item.error_message,
        client_ip=item.client_ip,
        device_id=item.device_id,
        created_at=item.created_at,
    )


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return request.client.host[:64]
    return "unknown"


async def require_release_publisher(
    db: Annotated[AsyncSession, Depends(get_db)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_optional_bearer)],
    x_release_token: Annotated[str | None, Header(alias="X-Release-Token")] = None,
) -> str:
    """允许 CI/CD 携带 X-Release-Token 或管理员 JWT 注册发布版本"""
    expected_token = settings.release_api_token.strip()
    if x_release_token is not None:
        if expected_token and hmac.compare_digest(x_release_token.strip(), expected_token):
            return "ci-token"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效的发布令牌",
        )

    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少认证凭据",
        )

    user = await get_current_user(credentials=credentials, db=db)
    role = await resolve_user_role(db, user)
    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要管理员权限",
        )
    return f"admin:{user.username}"


@router.get("/check", response_model=UpdateCheckOut)
async def check_update(
    db: Annotated[AsyncSession, Depends(get_db)],
    version: str = Query(..., min_length=1, max_length=50),
    platform: PlatformType = Query(...),
    arch: ArchType = Query(default="x64"),
    channel: ChannelType = Query(default="stable"),
) -> UpdateCheckOut:
    """检查是否存在可用客户端更新（始终返回 HTTP 200）"""
    try:
        parse_semver(version)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    rows = list(
        (
            await db.execute(
                select(AppRelease).where(
                    AppRelease.platform == platform,
                    AppRelease.channel == channel,
                    AppRelease.is_active.is_(True),
                )
            )
        ).scalars()
    )
    latest = select_latest_release(rows, platform=platform, arch=arch)
    has_update, force_update = evaluate_update(version, latest)
    return UpdateCheckOut(
        has_update=has_update,
        force_update=force_update,
        server_time=int(time.time()),
        latest=_to_release_out(latest) if (has_update and latest is not None) else None,
    )


@router.post("/logs", response_model=UpdateLogOut, status_code=status.HTTP_201_CREATED)
async def create_update_log(
    request: Request,
    payload: UpdateLogCreateIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> UpdateLogOut:
    """客户端上报更新状态与失败原因（按 IP 限流）"""
    client_ip = _extract_client_ip(request)
    rate_key = f"updates:log:rl:{client_ip}"
    count = int(await redis.incr(rate_key))
    if count == 1:
        await redis.expire(rate_key, UPDATE_LOG_RATE_WINDOW_SECONDS)
    if count > UPDATE_LOG_RATE_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="更新日志上报过于频繁，请稍后再试",
        )

    log_entry = AppUpdateLog(
        client_version=payload.client_version.strip(),
        target_version=payload.target_version.strip(),
        platform=payload.platform,
        arch=payload.arch,
        status=payload.status,
        error_message=payload.error_message,
        client_ip=client_ip,
        device_id=payload.device_id,
    )
    db.add(log_entry)
    await db.commit()
    await db.refresh(log_entry)
    return _to_log_out(log_entry)


@router.post("/releases", response_model=ReleaseOut, status_code=status.HTTP_201_CREATED)
async def create_release(
    payload: ReleaseCreateIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    _publisher: Annotated[str, Depends(require_release_publisher)],
) -> ReleaseOut:
    """注册新的客户端发布版本（CI X-Release-Token 或管理员 JWT）"""
    try:
        validate_download_url(payload.download_url)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    release = AppRelease(
        version=payload.version,
        channel=payload.channel,
        platform=payload.platform,
        arch=payload.arch,
        download_url=payload.download_url.strip(),
        sha256=payload.sha256,
        file_size=payload.file_size,
        release_notes=payload.release_notes,
        min_version=payload.min_version,
        force_update=payload.force_update,
        is_active=payload.is_active,
    )
    db.add(release)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"版本 {payload.version} ({payload.platform}/{payload.arch}/{payload.channel}) 已存在",
        ) from exc
    await db.refresh(release)
    return _to_release_out(release)


@router.get("/releases", response_model=list[ReleaseOut])
async def list_releases(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: Annotated[SysUser, Depends(require_admin)],
    platform: PlatformType | None = Query(default=None),
    channel: ChannelType | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[ReleaseOut]:
    """管理员查看客户端发布版本列表"""
    stmt = select(AppRelease)
    if platform is not None:
        stmt = stmt.where(AppRelease.platform == platform)
    if channel is not None:
        stmt = stmt.where(AppRelease.channel == channel)
    stmt = stmt.order_by(desc(AppRelease.published_at), desc(AppRelease.id)).limit(limit)
    rows = list((await db.execute(stmt)).scalars())
    return [_to_release_out(r) for r in rows]


@router.patch("/releases/{release_id}", response_model=ReleaseOut)
async def patch_release(
    release_id: int,
    payload: ReleasePatchIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: Annotated[SysUser, Depends(require_admin)],
) -> ReleaseOut:
    """管理员启停版本（回滚）或更新强制策略与发布说明"""
    release = await db.get(AppRelease, release_id)
    if release is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="发布版本不存在")

    if payload.download_url is not None:
        try:
            validate_download_url(payload.download_url)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        release.download_url = payload.download_url.strip()

    if payload.is_active is not None:
        release.is_active = payload.is_active
    if payload.force_update is not None:
        release.force_update = payload.force_update
    if payload.min_version is not None:
        release.min_version = payload.min_version or None
    if payload.release_notes is not None:
        release.release_notes = payload.release_notes
    if payload.sha256 is not None:
        release.sha256 = payload.sha256
    if payload.file_size is not None:
        release.file_size = payload.file_size

    await db.commit()
    await db.refresh(release)
    return _to_release_out(release)


@router.delete("/releases/{release_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_release(
    release_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: Annotated[SysUser, Depends(require_admin)],
) -> None:
    """管理员删除误发布的版本记录"""
    release = await db.get(AppRelease, release_id)
    if release is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="发布版本不存在")
    await db.delete(release)
    await db.commit()


@router.get("/logs", response_model=list[UpdateLogOut])
async def list_update_logs(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: Annotated[SysUser, Depends(require_admin)],
    status_filter: str | None = Query(default=None, alias="status"),
    platform: PlatformType | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[UpdateLogOut]:
    """管理员查询近期客户端更新日志"""
    stmt = select(AppUpdateLog)
    if status_filter:
        stmt = stmt.where(AppUpdateLog.status == status_filter)
    if platform is not None:
        stmt = stmt.where(AppUpdateLog.platform == platform)
    stmt = stmt.order_by(desc(AppUpdateLog.created_at), desc(AppUpdateLog.id)).limit(limit)
    rows = list((await db.execute(stmt)).scalars())
    return [_to_log_out(row) for row in rows]
