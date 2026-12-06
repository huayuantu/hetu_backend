"""后台资产管理（站点 / 数据采集源 / 点位变量 / 视频通道 / 账号角色）与审计/历史追溯接口"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.collector.drivers import driver_registry
from app.core.database import get_db
from app.core.security import hash_password
from app.domains.auth.deps import get_current_user, require_admin, resolve_user_role
from app.models.existing import (
    ScadaModule,
    ScadaNotify,
    ScadaSite,
    ScadaSiteVideoSource,
    ScadaVariable,
    SysUser,
)
from app.models.v2_tables import ScadaCommandAudit

router = APIRouter(tags=["admin"])


# ─── Schemas ──────────────────────────────────────────────────────────────────


class SiteUpsertIn(BaseModel):
    name: str
    contact: str = ""
    mobile: str = ""
    status: int = 1
    remark: str | None = None


class SiteOut(BaseModel):
    id: int
    name: str
    contact: str
    mobile: str
    status: int
    remark: str | None = None


class ModuleUpsertIn(BaseModel):
    name: str
    protocol: str = "grm"
    module_number: str
    module_secret: str = ""
    module_url: str = "http://www.yunplc.com:7080"
    config: dict[str, Any] = {}
    poll_interval_seconds: int = 5
    history_push_interval_seconds: int = 60
    enabled: bool = True


class ModuleEnabledIn(BaseModel):
    enabled: bool


class ModuleOut(BaseModel):
    id: int
    site_id: int | None
    name: str
    protocol: str
    module_number: str
    module_url: str
    config: dict[str, Any] = {}
    poll_interval_seconds: int = 5
    history_push_interval_seconds: int = 60
    enabled: bool = True
    has_secret: bool
    variable_count: int = 0


class VariableUpsertIn(BaseModel):
    module_id: int
    name: str
    type: str = "F"
    group: str = "数据监控"
    rw: bool = False
    pulse: bool = False
    local: bool = False
    details: str = ""
    address: str = ""
    meta: dict[str, Any] = {}


class VariableAdminOut(BaseModel):
    id: int
    module_id: int
    module_name: str
    name: str
    type: str
    group: str
    rw: bool
    pulse: bool
    local: bool
    details: str
    address: str = ""
    meta: dict[str, Any] = {}


class VideoUpsertIn(BaseModel):
    device_id: str
    device_type: str = "IPC"
    channel: str = "1"
    source_type: str = "YS"
    status: int = 1


class VideoAdminOut(BaseModel):
    id: int
    site_id: int
    device_id: str
    device_type: str
    channel: str
    source_type: str
    status: int


class UserAdminOut(BaseModel):
    id: int
    username: str
    nickname: str
    mobile: str | None = None
    email: str | None = None
    status: int
    role: str


class UserCreateIn(BaseModel):
    username: str
    password: str
    nickname: str = ""
    mobile: str | None = None
    email: str | None = None
    role: str = "readonly"  # "admin" | "readonly"
    status: int = 1


class UserUpdateIn(BaseModel):
    nickname: str | None = None
    mobile: str | None = None
    email: str | None = None
    password: str | None = None
    role: str | None = None  # "admin" | "readonly"
    status: int | None = None


class AlertHistoryOut(BaseModel):
    id: int
    external_id: str
    level: str
    title: str
    content: str
    status: str
    ack: bool
    notified_at: datetime
    ack_at: datetime | None = None


class CommandAuditOut(BaseModel):
    id: int
    command_id: str
    site_id: int
    variable_id: int
    variable_name: str
    operator_id: int
    operator_name: str
    target_value: float
    actual_value: float | None = None
    status: str
    error_msg: str | None = None
    created_at: datetime
    completed_at: datetime | None = None


# ─── 站点管理 (仅管理员可写) ─────────────────────────────────────────────────


@router.post("/api/v2/sites", response_model=SiteOut, status_code=status.HTTP_201_CREATED)
async def create_site(
    payload: SiteUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SiteOut:
    site = ScadaSite(
        name=payload.name.strip(),
        contact=payload.contact.strip(),
        mobile=payload.mobile.strip(),
        status=payload.status,
        remark=payload.remark,
    )
    db.add(site)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="站点名称已存在") from exc
    await db.refresh(site)
    return SiteOut(
        id=site.id,
        name=site.name,
        contact=site.contact,
        mobile=site.mobile,
        status=site.status,
        remark=site.remark,
    )


@router.put("/api/v2/sites/{site_id}", response_model=SiteOut)
async def update_site(
    site_id: int,
    payload: SiteUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SiteOut:
    site = (await db.execute(select(ScadaSite).where(ScadaSite.id == site_id))).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="Site not found")
    site.name = payload.name.strip() or site.name
    site.contact = payload.contact.strip()
    site.mobile = payload.mobile.strip()
    site.status = payload.status
    site.remark = payload.remark
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="站点名称已存在") from exc
    await db.refresh(site)
    return SiteOut(
        id=site.id,
        name=site.name,
        contact=site.contact,
        mobile=site.mobile,
        status=site.status,
        remark=site.remark,
    )


# ─── 数据采集源 / 模块管理 ───────────────────────────────────────────────────


@router.get("/api/v2/sites/{site_id}/modules", response_model=list[ModuleOut])
async def list_site_modules(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[ModuleOut]:
    mods = list(
        (
            await db.execute(
                select(ScadaModule).where(ScadaModule.site_id == site_id).order_by(ScadaModule.id)
            )
        )
        .scalars()
        .all()
    )
    counts = dict(
        (
            await db.execute(
                select(ScadaVariable.module_id, func.count(ScadaVariable.id)).group_by(
                    ScadaVariable.module_id
                )
            )
        ).all()
    )
    return [
        ModuleOut(
            id=m.id,
            site_id=m.site_id,
            name=m.name,
            protocol=driver_registry.infer_protocol(m.module_url, m.protocol),
            module_number=m.module_number,
            module_url=m.module_url,
            config=dict(m.config or {}),
            poll_interval_seconds=int(m.poll_interval_seconds or 5),
            history_push_interval_seconds=int(m.history_push_interval_seconds or 60),
            enabled=bool(m.enabled),
            has_secret=bool(m.module_secret),
            variable_count=int(counts.get(m.id, 0)),
        )
        for m in mods
    ]


@router.post(
    "/api/v2/sites/{site_id}/modules",
    response_model=ModuleOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_site_module(
    site_id: int,
    payload: ModuleUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ModuleOut:
    mod = ScadaModule(
        site_id=site_id,
        name=payload.name.strip(),
        protocol=driver_registry.infer_protocol(payload.module_url, payload.protocol),
        module_number=payload.module_number.strip(),
        module_secret=payload.module_secret.strip(),
        module_url=payload.module_url.strip() or "http://www.yunplc.com:7080",
        config=dict(payload.config or {}),
        poll_interval_seconds=max(3, payload.poll_interval_seconds),
        history_push_interval_seconds=max(5, payload.history_push_interval_seconds),
        enabled=payload.enabled,
        updated_at=datetime.now(UTC),
    )
    db.add(mod)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="模块名称或编号已存在") from exc
    await db.refresh(mod)
    return ModuleOut(
        id=mod.id,
        site_id=mod.site_id,
        name=mod.name,
        protocol=mod.protocol,
        module_number=mod.module_number,
        module_url=mod.module_url,
        config=dict(mod.config or {}),
        poll_interval_seconds=mod.poll_interval_seconds,
        history_push_interval_seconds=mod.history_push_interval_seconds,
        enabled=mod.enabled,
        has_secret=bool(mod.module_secret),
        variable_count=0,
    )


@router.put("/api/v2/sites/{site_id}/modules/{module_id}", response_model=ModuleOut)
async def update_site_module(
    site_id: int,
    module_id: int,
    payload: ModuleUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ModuleOut:
    mod = (
        await db.execute(
            select(ScadaModule).where(ScadaModule.id == module_id, ScadaModule.site_id == site_id)
        )
    ).scalar_one_or_none()
    if mod is None:
        raise HTTPException(status_code=404, detail="Module not found")
    mod.name = payload.name.strip() or mod.name
    mod.protocol = driver_registry.infer_protocol(payload.module_url, payload.protocol)
    mod.module_number = payload.module_number.strip() or mod.module_number
    if payload.module_secret.strip():
        mod.module_secret = payload.module_secret.strip()
    mod.module_url = payload.module_url.strip() or mod.module_url
    mod.config = dict(payload.config or {})
    mod.poll_interval_seconds = max(3, payload.poll_interval_seconds)
    mod.history_push_interval_seconds = max(5, payload.history_push_interval_seconds)
    mod.enabled = payload.enabled
    mod.updated_at = datetime.now(UTC)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="模块名称或编号已存在") from exc
    await db.refresh(mod)
    cnt = int(
        (
            await db.execute(
                select(func.count(ScadaVariable.id)).where(ScadaVariable.module_id == mod.id)
            )
        ).scalar_one()
    )
    return ModuleOut(
        id=mod.id,
        site_id=mod.site_id,
        name=mod.name,
        protocol=mod.protocol,
        module_number=mod.module_number,
        module_url=mod.module_url,
        config=dict(mod.config or {}),
        poll_interval_seconds=mod.poll_interval_seconds,
        history_push_interval_seconds=mod.history_push_interval_seconds,
        enabled=mod.enabled,
        has_secret=bool(mod.module_secret),
        variable_count=cnt,
    )


@router.patch("/api/v2/sites/{site_id}/modules/{module_id}/enabled", response_model=ModuleEnabledIn)
async def set_site_module_enabled(
    site_id: int,
    module_id: int,
    payload: ModuleEnabledIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ModuleEnabledIn:
    module_filter = (ScadaModule.site_id == site_id, ScadaModule.id == module_id)
    changed_id = (
        await db.execute(
            update(ScadaModule)
            .where(*module_filter, ScadaModule.enabled != payload.enabled)
            .values(enabled=payload.enabled, updated_at=datetime.now(UTC))
            .returning(ScadaModule.id)
        )
    ).scalar_one_or_none()
    if changed_id is None:
        existing_id = (
            await db.execute(select(ScadaModule.id).where(*module_filter))
        ).scalar_one_or_none()
        if existing_id is None:
            raise HTTPException(status_code=404, detail="Module not found")
    await db.commit()
    return payload


@router.delete("/api/v2/sites/{site_id}/modules/{module_id}")
async def delete_site_module(
    site_id: int,
    module_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    mod = (
        await db.execute(
            select(ScadaModule).where(ScadaModule.id == module_id, ScadaModule.site_id == site_id)
        )
    ).scalar_one_or_none()
    if mod is None:
        raise HTTPException(status_code=404, detail="Module not found")
    try:
        await db.delete(mod)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="该采集源下仍有关联点位，请先清理点位") from exc
    return {"ok": True}


# ─── 点位变量管理 ─────────────────────────────────────────────────────────────


@router.post(
    "/api/v2/sites/{site_id}/variables",
    response_model=VariableAdminOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_site_variable(
    site_id: int,
    payload: VariableUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> VariableAdminOut:
    mod = (
        await db.execute(
            select(ScadaModule).where(
                ScadaModule.id == payload.module_id, ScadaModule.site_id == site_id
            )
        )
    ).scalar_one_or_none()
    if mod is None:
        raise HTTPException(status_code=404, detail="所属采集源不存在于当前站点")
    var = ScadaVariable(
        module_id=mod.id,
        name=payload.name.strip(),
        type=payload.type.strip() or "F",
        group=payload.group.strip() or "数据监控",
        rw=payload.rw,
        pulse=payload.pulse,
        local=payload.local,
        details=payload.details.strip(),
        address=payload.address.strip(),
        meta=dict(payload.meta or {}),
    )
    db.add(var)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="该采集源下已存在同名点位") from exc
    await db.refresh(var)
    return VariableAdminOut(
        id=var.id,
        module_id=var.module_id,
        module_name=mod.name,
        name=var.name,
        type=var.type,
        group=var.group,
        rw=var.rw,
        pulse=var.pulse,
        local=var.local,
        details=var.details,
        address=var.address,
        meta=dict(var.meta or {}),
    )


@router.put("/api/v2/sites/{site_id}/variables/{var_id}", response_model=VariableAdminOut)
async def update_site_variable(
    site_id: int,
    var_id: int,
    payload: VariableUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> VariableAdminOut:
    row = (
        await db.execute(
            select(ScadaVariable, ScadaModule)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(ScadaVariable.id == var_id, ScadaModule.site_id == site_id)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Variable not found")
    var, mod = row
    if payload.module_id != var.module_id:
        next_mod = (
            await db.execute(
                select(ScadaModule).where(
                    ScadaModule.id == payload.module_id, ScadaModule.site_id == site_id
                )
            )
        ).scalar_one_or_none()
        if next_mod is None:
            raise HTTPException(status_code=404, detail="目标采集源不存在于当前站点")
        mod = next_mod
        var.module_id = mod.id

    var.name = payload.name.strip() or var.name
    var.type = payload.type.strip() or var.type
    var.group = payload.group.strip()
    var.rw = payload.rw
    var.pulse = payload.pulse
    var.local = payload.local
    var.details = payload.details.strip()
    var.address = payload.address.strip()
    var.meta = dict(payload.meta or {})
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="该采集源下已存在同名点位") from exc
    await db.refresh(var)
    return VariableAdminOut(
        id=var.id,
        module_id=var.module_id,
        module_name=mod.name,
        name=var.name,
        type=var.type,
        group=var.group,
        rw=var.rw,
        pulse=var.pulse,
        local=var.local,
        details=var.details,
        address=var.address,
        meta=dict(var.meta or {}),
    )


@router.delete("/api/v2/sites/{site_id}/variables/{var_id}")
async def delete_site_variable(
    site_id: int,
    var_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    var = (
        await db.execute(
            select(ScadaVariable)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(ScadaVariable.id == var_id, ScadaModule.site_id == site_id)
        )
    ).scalar_one_or_none()
    if var is None:
        raise HTTPException(status_code=404, detail="Variable not found")
    try:
        await db.delete(var)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="该点位已被报警规则引用，请先删除对应规则"
        ) from exc
    return {"ok": True}


# ─── 视频通道管理 ─────────────────────────────────────────────────────────────


@router.post(
    "/api/v2/sites/{site_id}/videos",
    response_model=VideoAdminOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_site_video(
    site_id: int,
    payload: VideoUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> VideoAdminOut:
    video = ScadaSiteVideoSource(
        site_id=site_id,
        device_id=payload.device_id.strip(),
        device_type=payload.device_type.strip() or "IPC",
        channel=payload.channel.strip() or "1",
        source_type="VIM" if payload.source_type.upper() == "VIM" else "YS",
        status=payload.status,
    )
    db.add(video)
    await db.commit()
    await db.refresh(video)
    return VideoAdminOut(
        id=video.id,
        site_id=video.site_id,
        device_id=video.device_id,
        device_type=video.device_type,
        channel=video.channel,
        source_type=video.source_type,
        status=video.status,
    )


@router.put("/api/v2/sites/{site_id}/videos/{video_id}", response_model=VideoAdminOut)
async def update_site_video(
    site_id: int,
    video_id: int,
    payload: VideoUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> VideoAdminOut:
    video = (
        await db.execute(
            select(ScadaSiteVideoSource).where(
                ScadaSiteVideoSource.id == video_id, ScadaSiteVideoSource.site_id == site_id
            )
        )
    ).scalar_one_or_none()
    if video is None:
        raise HTTPException(status_code=404, detail="Video source not found")
    video.device_id = payload.device_id.strip() or video.device_id
    video.device_type = payload.device_type.strip() or video.device_type
    video.channel = payload.channel.strip() or video.channel
    video.source_type = "VIM" if payload.source_type.upper() == "VIM" else "YS"
    video.status = payload.status
    await db.commit()
    await db.refresh(video)
    return VideoAdminOut(
        id=video.id,
        site_id=video.site_id,
        device_id=video.device_id,
        device_type=video.device_type,
        channel=video.channel,
        source_type=video.source_type,
        status=video.status,
    )


@router.delete("/api/v2/sites/{site_id}/videos/{video_id}")
async def delete_site_video(
    site_id: int,
    video_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    video = (
        await db.execute(
            select(ScadaSiteVideoSource).where(
                ScadaSiteVideoSource.id == video_id, ScadaSiteVideoSource.site_id == site_id
            )
        )
    ).scalar_one_or_none()
    if video is None:
        raise HTTPException(status_code=404, detail="Video source not found")
    await db.delete(video)
    await db.commit()
    return {"ok": True}


# ─── 账号与两角色管理 (admin / readonly) ─────────────────────────────────────


async def _set_user_role(db: AsyncSession, user_id: int, role: str) -> None:
    """将用户角色同步写入 sys_user_roles（admin → ADMIN 角色；readonly → 清空 ADMIN 角色）"""
    try:
        await db.execute(text("DELETE FROM sys_user_roles WHERE user_id = :uid"), {"uid": user_id})
        if role.lower() == "admin":
            admin_role_id = (
                await db.execute(
                    text("SELECT id FROM sys_role WHERE UPPER(code) = 'ADMIN' LIMIT 1")
                )
            ).scalar_one_or_none()
            if admin_role_id is not None:
                await db.execute(
                    text("INSERT INTO sys_user_roles (user_id, role_id) VALUES (:uid, :rid)"),
                    {"uid": user_id, "rid": int(admin_role_id)},
                )
    except SQLAlchemyError:
        pass


@router.get("/api/v2/admin/users", response_model=list[UserAdminOut])
async def list_users(
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[UserAdminOut]:
    users = list((await db.execute(select(SysUser).order_by(SysUser.id))).scalars().all())
    result: list[UserAdminOut] = []
    for u in users:
        role = await resolve_user_role(db, u)
        result.append(
            UserAdminOut(
                id=u.id,
                username=u.username,
                nickname=u.nickname,
                mobile=u.mobile,
                email=u.email,
                status=u.status,
                role=role,
            )
        )
    return result


@router.post(
    "/api/v2/admin/users", response_model=UserAdminOut, status_code=status.HTTP_201_CREATED
)
async def create_user(
    payload: UserCreateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserAdminOut:
    if len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="密码长度至少 4 位")
    user = SysUser(
        username=payload.username.strip(),
        password=hash_password(payload.password),
        nickname=payload.nickname.strip() or payload.username.strip(),
        mobile=payload.mobile,
        email=payload.email,
        status=payload.status,
        dept_id=1,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="用户名已存在") from exc
    normalized_role = "admin" if payload.role.lower() == "admin" else "readonly"
    await _set_user_role(db, user.id, normalized_role)
    await db.commit()
    await db.refresh(user)
    return UserAdminOut(
        id=user.id,
        username=user.username,
        nickname=user.nickname,
        mobile=user.mobile,
        email=user.email,
        status=user.status,
        role=await resolve_user_role(db, user),
    )


@router.put("/api/v2/admin/users/{user_id}", response_model=UserAdminOut)
async def update_user(
    user_id: int,
    payload: UserUpdateIn,
    _admin: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserAdminOut:
    target = (await db.execute(select(SysUser).where(SysUser.id == user_id))).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if payload.nickname is not None:
        target.nickname = payload.nickname.strip()
    if payload.mobile is not None:
        target.mobile = payload.mobile.strip() or None
    if payload.email is not None:
        target.email = payload.email.strip() or None
    if payload.status is not None:
        if target.username.lower() == "admin" and payload.status == 0:
            raise HTTPException(status_code=400, detail="不能停用主管理员 admin 账号")
        target.status = payload.status
    if payload.password and payload.password.strip():
        if len(payload.password.strip()) < 4:
            raise HTTPException(status_code=400, detail="密码长度至少 4 位")
        target.password = hash_password(payload.password.strip())
    if payload.role is not None and target.username.lower() != "admin":
        await _set_user_role(db, target.id, payload.role)
    await db.commit()
    await db.refresh(target)
    return UserAdminOut(
        id=target.id,
        username=target.username,
        nickname=target.nickname,
        mobile=target.mobile,
        email=target.email,
        status=target.status,
        role=await resolve_user_role(db, target),
    )


# ─── 历史告警 & 远程控制审计日志查询 ─────────────────────────────────────────


@router.get("/api/v2/sites/{site_id}/alerts/history", response_model=list[AlertHistoryOut])
async def list_alert_history(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=100, ge=1, le=300),
) -> list[AlertHistoryOut]:
    stmt = (
        select(ScadaNotify)
        .where(or_(ScadaNotify.source == f"site:{site_id}", ScadaNotify.source == str(site_id)))
        .order_by(ScadaNotify.notified_at.desc())
        .limit(limit)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [
        AlertHistoryOut(
            id=n.id,
            external_id=n.external_id,
            level=n.level,
            title=n.title,
            content=n.content,
            status=str((n.meta or {}).get("status", "firing")),
            ack=n.ack,
            notified_at=n.notified_at,
            ack_at=n.ack_at,
        )
        for n in rows
    ]


@router.get("/api/v2/sites/{site_id}/commands/audit", response_model=list[CommandAuditOut])
async def list_command_audits(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=100, ge=1, le=300),
) -> list[CommandAuditOut]:
    stmt = (
        select(ScadaCommandAudit, ScadaVariable.name, SysUser.username, SysUser.nickname)
        .outerjoin(ScadaVariable, ScadaCommandAudit.variable_id == ScadaVariable.id)
        .outerjoin(SysUser, ScadaCommandAudit.operator_id == SysUser.id)
        .where(ScadaCommandAudit.site_id == site_id)
        .order_by(ScadaCommandAudit.created_at.desc())
        .limit(limit)
    )
    rows: list[Any] = list((await db.execute(stmt)).all())
    return [
        CommandAuditOut(
            id=audit.id,
            command_id=audit.command_id,
            site_id=audit.site_id,
            variable_id=audit.variable_id,
            variable_name=str(var_name or f"变量 #{audit.variable_id}"),
            operator_id=audit.operator_id,
            operator_name=str(nickname or username or f"用户 #{audit.operator_id}"),
            target_value=audit.target_value,
            actual_value=audit.actual_value,
            status=audit.status,
            error_msg=audit.error_msg,
            created_at=audit.created_at,
            completed_at=audit.completed_at,
        )
        for audit, var_name, username, nickname in rows
    ]
