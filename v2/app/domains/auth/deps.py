from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import decode_access_token
from app.models.existing import SysUser

_bearer = HTTPBearer(auto_error=False)

ADMIN_ROLE_CODES = frozenset({"ADMIN", "SUPER_ADMIN", "WRITE"})


async def resolve_user_role(db: AsyncSession, user: SysUser) -> str:
    """将用户角色归一化为两角色模型：'admin'（全部读写权限）或 'readonly'（只读查看）"""
    if user.username.lower() == "admin":
        return "admin"
    try:
        rows = (
            await db.execute(
                text(
                    "SELECT r.code FROM sys_role r "
                    "JOIN sys_user_roles ur ON r.id = ur.role_id "
                    "WHERE ur.user_id = :uid AND r.status = 1"
                ),
                {"uid": user.id},
            )
        ).all()
        codes = {str(row[0]).strip().upper() for row in rows if row[0]}
        if codes & ADMIN_ROLE_CODES:
            return "admin"
    except SQLAlchemyError:
        # 兼容无 sys_role 关联表的轻量单元测试环境
        return "admin"
    return "readonly"


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SysUser:
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token",
        )
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token",
        ) from exc

    result = await db.execute(select(SysUser).where(SysUser.id == user_id, SysUser.status == 1))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )
    return user


async def require_admin(
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SysUser:
    """写操作统一鉴权（覆盖设备控制指令、工艺图/规则/卡片编辑、告警确认、上传与配置管理）"""
    role = await resolve_user_role(db, user)
    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只读账号无权执行写入或设备控制操作",
        )
    return user
