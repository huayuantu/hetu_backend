from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.redis import get_redis
from app.core.security import (
    create_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    verify_and_upgrade_password,
)
from app.domains.auth.deps import get_current_user, resolve_user_role
from app.domains.auth.passkey import PasskeyService
from app.domains.auth.rate_limit import LoginRateLimiter
from app.domains.auth.schemas import (
    LogoutIn,
    PasskeyItemOut,
    PasskeyLoginOptionsIn,
    PasskeyLoginOptionsOut,
    PasskeyRegisterOptionsOut,
    PasskeyVerifyIn,
    PasswordLoginIn,
    RefreshIn,
    TokenPairOut,
    UserProfileOut,
)
from app.models.existing import SysUser
from app.models.v2_tables import AuthPasskeyCredential, AuthRefreshSession

router = APIRouter(prefix="/api/v2/auth", tags=["auth"])


async def _find_user_by_identifier(db: AsyncSession, identifier: str) -> SysUser | None:
    ident = identifier.strip()
    stmt = select(SysUser).where(
        SysUser.status == 1,
        or_(
            SysUser.username == ident,
            SysUser.mobile == ident,
            SysUser.email == ident,
        ),
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def _issue_token_pair(
    db: AsyncSession,
    user: SysUser,
    device_info: str = "",
) -> TokenPairOut:
    role = await resolve_user_role(db, user)
    access_token = create_access_token(user_id=user.id, username=user.username, roles=[role])
    raw_refresh, refresh_hash = generate_refresh_token()
    expires_at = datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days)

    session = AuthRefreshSession(
        user_id=user.id,
        token_hash=refresh_hash,
        device_info=device_info[:255],
        expires_at=expires_at,
    )
    db.add(session)
    await db.commit()

    passkey_exists = (
        await db.execute(
            select(AuthPasskeyCredential.id)
            .where(AuthPasskeyCredential.user_id == user.id)
            .limit(1)
        )
    ).scalar_one_or_none()

    return TokenPairOut(
        access_token=access_token,
        refresh_token=raw_refresh,
        expires_in=settings.access_token_expire_minutes * 60,
        has_passkey=passkey_exists is not None,
        user=UserProfileOut(
            id=user.id,
            username=user.username,
            nickname=user.nickname,
            mobile=user.mobile,
            email=user.email,
            role=role,
        ),
    )


@router.post("/login", response_model=TokenPairOut)
async def password_login(
    payload: PasswordLoginIn,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> TokenPairOut:
    client_ip = request.client.host if request.client else "unknown"
    limiter = LoginRateLimiter(
        redis=redis,
        max_attempts=settings.login_max_attempts,
        lock_seconds=settings.login_lock_seconds,
    )

    lock_status = await limiter.check_locked(payload.identifier, client_ip)
    if lock_status.locked:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "message": "登录失败次数过多，账号已临时锁定",
                "retry_after_seconds": lock_status.retry_after_seconds,
            },
        )

    user = await _find_user_by_identifier(db, payload.identifier)
    if user is None:
        fail_status = await limiter.record_failure(payload.identifier, client_ip)
        if fail_status.locked:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "message": "登录失败次数过多，账号已临时锁定",
                    "retry_after_seconds": fail_status.retry_after_seconds,
                },
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "message": "账号或密码错误",
                "remaining_attempts": fail_status.remaining_attempts,
            },
        )

    ok, upgraded_hash = verify_and_upgrade_password(payload.password, user.password)
    if not ok:
        fail_status = await limiter.record_failure(payload.identifier, client_ip)
        if fail_status.locked:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "message": "登录失败次数过多，账号已临时锁定",
                    "retry_after_seconds": fail_status.retry_after_seconds,
                },
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "message": "账号或密码错误",
                "remaining_attempts": fail_status.remaining_attempts,
            },
        )

    if upgraded_hash is not None:
        user.password = upgraded_hash

    await limiter.reset(payload.identifier, client_ip)
    return await _issue_token_pair(db, user, payload.device_info)


@router.post("/refresh", response_model=TokenPairOut)
async def refresh_token(
    payload: RefreshIn,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenPairOut:
    digest = hash_refresh_token(payload.refresh_token)
    result = await db.execute(
        select(AuthRefreshSession).where(AuthRefreshSession.token_hash == digest)
    )
    session = result.scalar_one_or_none()
    now = datetime.now(UTC)

    if session is None or session.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token invalid or revoked",
        )

    expires_at = (
        session.expires_at
        if session.expires_at.tzinfo is not None
        else session.expires_at.replace(tzinfo=UTC)
    )
    if expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token expired",
        )

    user_res = await db.execute(
        select(SysUser).where(SysUser.id == session.user_id, SysUser.status == 1)
    )
    user = user_res.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )

    session.revoked_at = now
    return await _issue_token_pair(db, user, payload.device_info or session.device_info)


@router.post("/logout")
async def logout(
    payload: LogoutIn,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    digest = hash_refresh_token(payload.refresh_token)
    result = await db.execute(
        select(AuthRefreshSession).where(AuthRefreshSession.token_hash == digest)
    )
    session = result.scalar_one_or_none()
    if session is not None and session.revoked_at is None:
        session.revoked_at = datetime.now(UTC)
        await db.commit()
    return {"ok": True}


@router.get("/me", response_model=UserProfileOut)
async def get_me(
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserProfileOut:
    role = await resolve_user_role(db, user)
    return UserProfileOut(
        id=user.id,
        username=user.username,
        nickname=user.nickname,
        mobile=user.mobile,
        email=user.email,
        role=role,
    )


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    ok, _ = verify_and_upgrade_password(payload.old_password, user.password)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="原密码不正确",
        )
    if len(payload.new_password.strip()) < 4:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="新密码长度至少 4 位",
        )
    user.password = hash_password(payload.new_password.strip())
    await db.commit()
    return {"ok": True}


@router.post("/passkey/register/options", response_model=PasskeyRegisterOptionsOut)
async def passkey_register_options(
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> PasskeyRegisterOptionsOut:
    svc = PasskeyService(redis)
    challenge_id, options = await svc.create_registration_options(db, user)
    return PasskeyRegisterOptionsOut(challenge_id=challenge_id, options=options)


@router.post("/passkey/register/verify", response_model=PasskeyItemOut)
async def passkey_register_verify(
    payload: PasskeyVerifyIn,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> PasskeyItemOut:
    svc = PasskeyService(redis)
    record = await svc.verify_registration(
        db=db,
        user=user,
        challenge_id=payload.challenge_id,
        credential=payload.credential,
        device_name=payload.device_name,
    )
    return PasskeyItemOut(
        id=record.id,
        device_name=record.device_name,
        created_at=record.created_at,
        last_used_at=record.last_used_at,
    )


@router.post("/passkey/login/options", response_model=PasskeyLoginOptionsOut)
async def passkey_login_options(
    payload: PasskeyLoginOptionsIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> PasskeyLoginOptionsOut:
    user = None
    if payload.identifier:
        user = await _find_user_by_identifier(db, payload.identifier)
    svc = PasskeyService(redis)
    challenge_id, options = await svc.create_login_options(db, user)
    return PasskeyLoginOptionsOut(challenge_id=challenge_id, options=options)


@router.post("/passkey/login/verify", response_model=TokenPairOut)
async def passkey_login_verify(
    payload: PasskeyVerifyIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> TokenPairOut:
    svc = PasskeyService(redis)
    user = await svc.verify_login(
        db=db,
        challenge_id=payload.challenge_id,
        credential=payload.credential,
    )
    return await _issue_token_pair(db, user, payload.device_info)


@router.get("/passkeys", response_model=list[PasskeyItemOut])
async def list_passkeys(
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[PasskeyItemOut]:
    result = await db.execute(
        select(AuthPasskeyCredential).where(AuthPasskeyCredential.user_id == user.id)
    )
    records = list(result.scalars().all())
    return [
        PasskeyItemOut(
            id=r.id,
            device_name=r.device_name,
            created_at=r.created_at,
            last_used_at=r.last_used_at,
        )
        for r in records
    ]


@router.delete("/passkeys/{passkey_id}")
async def delete_passkey(
    passkey_id: int,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    result = await db.execute(
        select(AuthPasskeyCredential).where(
            AuthPasskeyCredential.id == passkey_id,
            AuthPasskeyCredential.user_id == user.id,
        )
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey not found")
    await db.delete(record)
    await db.commit()
    return {"ok": True}
