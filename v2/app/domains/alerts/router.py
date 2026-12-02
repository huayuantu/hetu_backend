from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.domains.auth.deps import get_current_user
from app.domains.realtime.hub import realtime_hub
from app.models.existing import ScadaModule, ScadaNotify, ScadaRule, ScadaVariable, SysUser

router = APIRouter(tags=["alerts"])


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
) -> list[AlertItemOut]:
    rows = list(
        (await db.execute(select(ScadaNotify).order_by(ScadaNotify.notified_at.desc())))
        .scalars()
        .all()
    )
    return [
        _to_alert_out(n)
        for n in rows
        if _notify_belongs_to_site(n, site_id) and _is_active_notify(n)
    ]


@router.get("/api/v2/sites/{site_id}/alerts/count", response_model=AlertCountOut)
async def get_alert_count(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AlertCountOut:
    rows = list((await db.execute(select(ScadaNotify))).scalars().all())
    active = [n for n in rows if _notify_belongs_to_site(n, site_id) and _is_active_notify(n)]
    unacked = sum(1 for n in active if not n.ack)
    return AlertCountOut(activated=len(active), unacked=unacked)


@router.post("/api/v2/sites/{site_id}/alerts/{notify_id}/ack", response_model=AlertItemOut)
async def ack_single_alert(
    site_id: int,
    notify_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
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
    _user: Annotated[SysUser, Depends(get_current_user)],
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


@router.post("/api/v2/alerts/webhook")
async def receive_alertmanager_webhook(
    payload: WebhookPayloadIn,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, int]:
    """Alertmanager Webhook 去重接收：重复 firing 不重复插行，resolved 结单并实时广播"""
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

    return {"created": created, "updated": updated}
