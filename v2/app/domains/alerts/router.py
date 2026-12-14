import asyncio
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.redis import get_redis
from app.domains.alerts.notifier import (
    AlertChannelConfigIn,
    AlertChannelOut,
    AlertDeliveryLogOut,
    AlertEventPayload,
    delete_channel,
    dispatch_alert_notifications,
    get_channel_raw,
    list_channels,
    list_delivery_logs,
    test_channel_delivery,
    test_channel_draft,
    upsert_channel,
)
from app.domains.auth.deps import get_current_user, require_admin
from app.domains.realtime.hub import realtime_hub
from app.models.existing import (
    ScadaModule,
    ScadaNotify,
    ScadaRule,
    ScadaSite,
    ScadaVariable,
    SysUser,
)

router = APIRouter(tags=["alerts"])
_bg_notify_tasks: set[asyncio.Task[Any]] = set()


class AlertItemOut(BaseModel):
    id: int
    external_id: str
    level: str
    title: str
    content: str
    source: str
    ack: bool
    notified_at: datetime
    ack_at: datetime | None = None
    meta: dict[str, Any] | None = None


class AlertCountOut(BaseModel):
    activated: int
    unacked: int


class AlertRuleOut(BaseModel):
    id: int
    variable_id: int
    variable_name: str
    name: str
    description: str
    alert_type: str
    alert_level: str
    threshold: float
    state: int
    duration: str


class AlertRuleUpsertIn(BaseModel):
    variable_id: int
    name: str
    description: str = ""
    alert_type: str = "gt"
    alert_level: str = "warning"
    threshold: float = 0.0
    state: int = 1
    duration: str = "1m"


class WebhookAlertIn(BaseModel):
    fingerprint: str
    status: str = "firing"
    labels: dict[str, Any] = {}
    annotations: dict[str, Any] = {}


class WebhookPayloadIn(BaseModel):
    alerts: list[WebhookAlertIn]


def _notify_belongs_to_site(notify: ScadaNotify, site_id: int) -> bool:
    meta = notify.meta or {}
    meta_site = meta.get("site_id")
    if meta_site is not None:
        return str(meta_site) == str(site_id)
    return notify.source == f"site:{site_id}" or notify.source == str(site_id)


def _is_active_notify(notify: ScadaNotify) -> bool:
    meta = notify.meta or {}
    return str(meta.get("status", "firing")).lower() == "firing"


def _to_alert_out(n: ScadaNotify) -> AlertItemOut:
    return AlertItemOut(
        id=n.id,
        external_id=n.external_id,
        level=n.level,
        title=n.title,
        content=n.content,
        source=n.source,
        ack=n.ack,
        notified_at=n.notified_at,
        ack_at=n.ack_at,
        meta=n.meta,
    )


@router.get("/api/v2/sites/{site_id}/alerts/active", response_model=list[AlertItemOut])
async def list_active_alerts(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=100, ge=1, le=500),
) -> list[AlertItemOut]:
    # SQL 下推过滤：按 source 精确匹配或最近活跃窗口筛选，避免历史表膨胀后全表扫描
    stmt = (
        select(ScadaNotify)
        .where(
            or_(
                ScadaNotify.source == f"site:{site_id}",
                ScadaNotify.source == str(site_id),
                ScadaNotify.ack.is_(False),
            )
        )
        .order_by(ScadaNotify.notified_at.desc())
        .limit(limit * 4)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    matched: list[AlertItemOut] = []
    for n in rows:
        if _notify_belongs_to_site(n, site_id) and _is_active_notify(n):
            matched.append(_to_alert_out(n))
            if len(matched) >= limit:
                break
    return matched


@router.get("/api/v2/sites/{site_id}/alerts/count", response_model=AlertCountOut)
async def get_alert_count(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AlertCountOut:
    stmt = (
        select(ScadaNotify)
        .where(
            or_(
                ScadaNotify.source == f"site:{site_id}",
                ScadaNotify.source == str(site_id),
                ScadaNotify.ack.is_(False),
            )
        )
        .order_by(ScadaNotify.notified_at.desc())
        .limit(1000)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    active = [n for n in rows if _notify_belongs_to_site(n, site_id) and _is_active_notify(n)]
    unacked = sum(1 for n in active if not n.ack)
    return AlertCountOut(activated=len(active), unacked=unacked)


@router.post("/api/v2/sites/{site_id}/alerts/{notify_id}/ack", response_model=AlertItemOut)
async def ack_single_alert(
    site_id: int,
    notify_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AlertItemOut:
    notify = (
        await db.execute(select(ScadaNotify).where(ScadaNotify.id == notify_id))
    ).scalar_one_or_none()
    if notify is None or not _notify_belongs_to_site(notify, site_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert not found")

    notify.ack = True
    notify.ack_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(notify)

    out = _to_alert_out(notify)
    await realtime_hub.broadcast_event(
        site_id, {"type": "alert", "action": "acked", "notify": out.model_dump(mode="json")}
    )
    return out


@router.post("/api/v2/sites/{site_id}/alerts/ack-all")
async def ack_all_alerts(
    site_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, int]:
    rows = list(
        (await db.execute(select(ScadaNotify).where(ScadaNotify.ack.is_(False)))).scalars().all()
    )
    now = datetime.now(UTC)
    acked = 0
    for n in rows:
        if _notify_belongs_to_site(n, site_id) and _is_active_notify(n):
            n.ack = True
            n.ack_at = now
            acked += 1
    if acked > 0:
        await db.commit()
        await realtime_hub.broadcast_event(
            site_id, {"type": "alert", "action": "acked_all", "count": acked}
        )
    return {"acked": acked}


@router.get("/api/v2/sites/{site_id}/alerts/rules", response_model=list[AlertRuleOut])
async def list_site_alert_rules(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[AlertRuleOut]:
    stmt = (
        select(ScadaRule, ScadaVariable.name)
        .join(ScadaVariable, ScadaRule.variable_id == ScadaVariable.id)
        .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
        .where(ScadaModule.site_id == site_id)
        .order_by(ScadaRule.id)
    )
    rows = (await db.execute(stmt)).all()
    return [
        AlertRuleOut(
            id=r.id,
            variable_id=r.variable_id,
            variable_name=str(var_name),
            name=r.name,
            description=r.description,
            alert_type=r.alert_type,
            alert_level=r.alert_level,
            threshold=r.threshold,
            state=r.state,
            duration=r.duration,
        )
        for r, var_name in rows
    ]


async def _ensure_site_variable(db: AsyncSession, site_id: int, variable_id: int) -> ScadaVariable:
    var = (
        await db.execute(
            select(ScadaVariable)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(ScadaVariable.id == variable_id, ScadaModule.site_id == site_id)
        )
    ).scalar_one_or_none()
    if var is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Variable not found in this site",
        )
    return var


@router.post(
    "/api/v2/sites/{site_id}/alerts/rules",
    response_model=AlertRuleOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_site_alert_rule(
    site_id: int,
    payload: AlertRuleUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AlertRuleOut:
    var = await _ensure_site_variable(db, site_id, payload.variable_id)
    rule = ScadaRule(
        variable_id=var.id,
        name=payload.name.strip() or f"{var.name}告警",
        description=payload.description.strip(),
        alert_type=payload.alert_type,
        alert_level=payload.alert_level,
        threshold=payload.threshold,
        state=1 if payload.state else 0,
        weight=1.0,
        duration=payload.duration.strip() or "1m",
    )
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return AlertRuleOut(
        id=rule.id,
        variable_id=rule.variable_id,
        variable_name=var.name,
        name=rule.name,
        description=rule.description,
        alert_type=rule.alert_type,
        alert_level=rule.alert_level,
        threshold=rule.threshold,
        state=rule.state,
        duration=rule.duration,
    )


@router.put("/api/v2/sites/{site_id}/alerts/rules/{rule_id}", response_model=AlertRuleOut)
async def update_site_alert_rule(
    site_id: int,
    rule_id: int,
    payload: AlertRuleUpsertIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AlertRuleOut:
    existing = (
        await db.execute(
            select(ScadaRule)
            .join(ScadaVariable, ScadaRule.variable_id == ScadaVariable.id)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(ScadaRule.id == rule_id, ScadaModule.site_id == site_id)
        )
    ).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert rule not found")

    var = await _ensure_site_variable(db, site_id, payload.variable_id)
    existing.variable_id = var.id
    existing.name = payload.name.strip() or existing.name
    existing.description = payload.description.strip()
    existing.alert_type = payload.alert_type
    existing.alert_level = payload.alert_level
    existing.threshold = payload.threshold
    existing.state = 1 if payload.state else 0
    existing.duration = payload.duration.strip() or "1m"

    await db.commit()
    await db.refresh(existing)
    return AlertRuleOut(
        id=existing.id,
        variable_id=existing.variable_id,
        variable_name=var.name,
        name=existing.name,
        description=existing.description,
        alert_type=existing.alert_type,
        alert_level=existing.alert_level,
        threshold=existing.threshold,
        state=existing.state,
        duration=existing.duration,
    )


@router.delete("/api/v2/sites/{site_id}/alerts/rules/{rule_id}")
async def delete_site_alert_rule(
    site_id: int,
    rule_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    existing = (
        await db.execute(
            select(ScadaRule)
            .join(ScadaVariable, ScadaRule.variable_id == ScadaVariable.id)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(ScadaRule.id == rule_id, ScadaModule.site_id == site_id)
        )
    ).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert rule not found")
    await db.delete(existing)
    await db.commit()
    return {"ok": True}


@router.post("/api/v2/alerts/webhook")
async def receive_alertmanager_webhook(
    payload: WebhookPayloadIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
    x_webhook_secret: Annotated[str | None, Header(alias="X-Webhook-Secret")] = None,
) -> dict[str, int]:
    """Alertmanager / 内部采集器 Webhook 去重接收（配置了 ALERT_WEBHOOK_SECRET 时强制校验密钥）"""
    if settings.alert_webhook_secret and x_webhook_secret != settings.alert_webhook_secret:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid webhook secret",
        )
    created = 0
    updated = 0
    now = datetime.now(UTC)

    for alert in payload.alerts:
        ext_id = alert.fingerprint
        alert_status = alert.status.lower()
        site_id_raw = alert.labels.get("site_id")
        site_id = int(site_id_raw) if site_id_raw is not None else 0
        level = str(alert.labels.get("severity") or alert.labels.get("level") or "warning")
        title = str(alert.annotations.get("summary") or alert.labels.get("alertname") or ext_id)
        content = str(alert.annotations.get("description") or title)

        existing = (
            (
                await db.execute(
                    select(ScadaNotify)
                    .where(ScadaNotify.external_id == ext_id)
                    .order_by(ScadaNotify.id.desc())
                )
            )
            .scalars()
            .first()
        )

        meta_data: dict[str, Any] = {
            "status": alert_status,
            "site_id": site_id,
            "labels": alert.labels,
        }

        if existing is not None and _is_active_notify(existing):
            existing.notified_at = now
            existing.meta = meta_data
            if alert_status == "resolved":
                existing.ack = True
                existing.ack_at = now
            updated += 1
            notify_obj = existing
        elif alert_status == "firing":
            notify_obj = ScadaNotify(
                external_id=ext_id,
                level=level,
                title=title,
                content=content,
                source=f"site:{site_id}",
                notified_at=now,
                ack=False,
                meta=meta_data,
            )
            db.add(notify_obj)
            created += 1
        else:
            continue

        await db.commit()
        await db.refresh(notify_obj)
        if site_id > 0:
            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "alert",
                    "action": alert_status,
                    "notify": _to_alert_out(notify_obj).model_dump(mode="json"),
                },
            )

        # 异步派发外部告警通知渠道（邮件 / 企微 / 飞书），绝不阻塞 Webhook 响应
        should_notify_external = (alert_status == "firing") or (alert_status == "resolved")
        if should_notify_external:
            site_name = f"站点 #{site_id}" if site_id > 0 else "全站"
            if site_id > 0:
                sname = (
                    await db.execute(select(ScadaSite.name).where(ScadaSite.id == site_id))
                ).scalar_one_or_none()
                if sname:
                    site_name = str(sname)
            ev = AlertEventPayload(
                fingerprint=ext_id,
                site_id=site_id,
                site_name=site_name,
                status=alert_status,
                level=level,
                title=title,
                content=content,
                variable_name=str(alert.labels.get("variable_name") or ""),
                occurred_at=now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            )
            task = asyncio.create_task(dispatch_alert_notifications(redis, ev))
            _bg_notify_tasks.add(task)
            task.add_done_callback(_bg_notify_tasks.discard)

    return {"created": created, "updated": updated}


# ─────────────────────────────────────────────────────────────
# 外部告警通知渠道管理（邮件 SMTP / 企微 / 飞书）
# ─────────────────────────────────────────────────────────────


@router.get("/api/v2/alerts/channels", response_model=list[AlertChannelOut])
async def get_alert_channels(
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> list[AlertChannelOut]:
    return await list_channels(redis)


@router.post(
    "/api/v2/alerts/channels",
    response_model=AlertChannelOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_alert_channel(
    payload: AlertChannelConfigIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AlertChannelOut:
    return await upsert_channel(redis, payload)


@router.post("/api/v2/alerts/channels/test-draft")
async def test_alert_channel_draft(
    payload: AlertChannelConfigIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
    channel_id: str | None = Query(default=None),
) -> dict[str, Any]:
    ok, message = await test_channel_draft(redis, payload, channel_id=channel_id)
    return {"ok": ok, "message": message}


@router.put("/api/v2/alerts/channels/{channel_id}", response_model=AlertChannelOut)
async def update_alert_channel(
    channel_id: str,
    payload: AlertChannelConfigIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> AlertChannelOut:
    existing = await get_channel_raw(redis, channel_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert channel not found")
    return await upsert_channel(redis, payload, channel_id=channel_id)


@router.delete("/api/v2/alerts/channels/{channel_id}")
async def remove_alert_channel(
    channel_id: str,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> dict[str, bool]:
    ok = await delete_channel(redis, channel_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert channel not found")
    return {"ok": True}


@router.post("/api/v2/alerts/channels/{channel_id}/test")
async def test_alert_channel(
    channel_id: str,
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
) -> dict[str, Any]:
    try:
        ok, message = await test_channel_delivery(redis, channel_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return {"ok": ok, "message": message}


@router.get("/api/v2/alerts/channels/logs", response_model=list[AlertDeliveryLogOut])
async def get_alert_delivery_logs(
    _user: Annotated[SysUser, Depends(require_admin)],
    redis: Annotated[Any, Depends(get_redis)],
    limit: int = Query(default=50, ge=1, le=100),
) -> list[AlertDeliveryLogOut]:
    return await list_delivery_logs(redis, limit=limit)
