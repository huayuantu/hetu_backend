"""运行台账（类 Excel 电子表格）与修改留痕审计路由"""

import calendar
import time
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis_client
from app.domains.auth.deps import get_current_user, require_admin
from app.domains.realtime.hub import TelemetryPoint, publish_points, realtime_hub
from app.models.existing import ScadaModule, ScadaVariable, SysUser
from app.models.v2_tables import ScadaManualEntry, ScadaManualEntryAudit

router = APIRouter(prefix="/api/v2/sites/{site_id}/ledger", tags=["ledger"])

EDITABLE_WINDOW_DAYS = 3  # 默认近 3 天（含今天）可直接编辑，更早历史默认锁定


class LedgerColumnIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    label: str = Field(..., min_length=1, max_length=128)
    group: str = Field(default="能耗计量", max_length=64)
    unit: str = Field(default="", max_length=32)
    entry_mode: str = Field(default="direct")  # direct | meter | text
    agg: str = Field(default="sum")  # sum | avg | none
    unit_price: float | None = None
    limit_max: float | None = None
    order: int = 10


class LedgerColumnOut(BaseModel):
    id: int
    name: str
    label: str
    group: str
    unit: str
    entry_mode: str
    agg: str
    unit_price: float | None = None
    limit_max: float | None = None
    order: int = 10


class LedgerEntryOut(BaseModel):
    id: int
    variable_id: int
    entry_date: str
    shift: str
    value: float | None = None
    text_value: str = ""
    operator_id: int | None = None
    updated_at: datetime


class LedgerAuditOut(BaseModel):
    id: int
    variable_id: int
    variable_label: str
    entry_date: str
    shift: str
    old_value: str
    new_value: str
    reason: str
    operator_name: str
    created_at: datetime


class LedgerSheetOut(BaseModel):
    site_id: int
    month: str
    shift_mode: str
    lock_cutoff_date: str
    columns: list[LedgerColumnOut]
    entries: list[LedgerEntryOut]
    prev_meter_values: dict[str, float]
    cell_audits: dict[str, LedgerAuditOut]


class LedgerCellUpsertIn(BaseModel):
    variable_id: int
    entry_date: date
    shift: str = Field(default="daily", max_length=16)
    value: float | None = None
    text_value: str = ""


class LedgerBatchUpsertIn(BaseModel):
    cells: list[LedgerCellUpsertIn] = Field(..., min_length=1)
    unlock_history: bool = False
    reason: str = Field(default="", max_length=255)


class LedgerBatchUpsertOut(BaseModel):
    saved: int
    deleted: int
    audited: int


def _col_from_var(v: ScadaVariable) -> LedgerColumnOut:
    meta = v.meta if isinstance(v.meta, dict) else {}
    return LedgerColumnOut(
        id=v.id,
        name=v.name,
        label=(v.details or v.name).strip(),
        group=(v.group or "通用记录").strip(),
        unit=str(meta.get("unit") or ""),
        entry_mode=str(meta.get("entry_mode") or ("text" if v.type == "S" else "direct")),
        agg=str(meta.get("agg") or "sum"),
        unit_price=float(meta["unit_price"]) if meta.get("unit_price") is not None else None,
        limit_max=float(meta["limit_max"]) if meta.get("limit_max") is not None else None,
        order=int(meta.get("order") or 10),
    )


def _parse_month(month: str) -> tuple[date, date]:
    try:
        year_s, mon_s = month.strip().split("-", 1)
        year, mon = int(year_s), int(mon_s)
        last_day = calendar.monthrange(year, mon)[1]
        return date(year, mon, 1), date(year, mon, last_day)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="month 格式必须为 YYYY-MM",
        ) from exc


def _lock_cutoff_date() -> date:
    return date.today() - timedelta(days=EDITABLE_WINDOW_DAYS - 1)


async def _ensure_site_manual_module(db: AsyncSession, site_id: int) -> ScadaModule:
    existing = (
        await db.execute(
            select(ScadaModule)
            .where(ScadaModule.site_id == site_id)
            .order_by(ScadaModule.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    mod = ScadaModule(
        site_id=site_id,
        name="运行台账虚拟源",
        protocol="manual",
        module_number=f"MANUAL-{site_id}",
        module_secret="",
        module_url="",
        poll_interval_seconds=60,
        history_push_interval_seconds=60,
        enabled=False,
        config={},
    )
    db.add(mod)
    await db.flush()
    return mod


async def _load_site_ledger_vars(db: AsyncSession, site_id: int) -> list[ScadaVariable]:
    stmt = (
        select(ScadaVariable)
        .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
        .where(ScadaModule.site_id == site_id, ScadaVariable.local.is_(True))
        .order_by(ScadaVariable.id.asc())
    )
    rows = list((await db.execute(stmt)).scalars().all())
    rows.sort(
        key=lambda v: (
            int((v.meta or {}).get("order", 10)) if isinstance(v.meta, dict) else 10,
            v.id,
        )
    )
    return rows


def _shift_sort_minutes(shift: str) -> int:
    """将班次或 HH:mm 时刻转为一天内的分钟数，兼容老数据 daily/day/night。"""
    clean = (shift or "").strip()
    if clean == "day":
        return 8 * 60
    if clean == "daily":
        return 12 * 60
    if clean == "night":
        return 20 * 60
    parts = clean.split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        hr = max(0, min(23, int(parts[0])))
        mn = max(0, min(59, int(parts[1])))
        return hr * 60 + mn
    return 12 * 60


@router.get("", response_model=LedgerSheetOut)
async def get_ledger_sheet(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    month: str = Query(default="", description="YYYY-MM，默认当月"),
    shift_mode: str = Query(default="all", description="all | daily | two"),
) -> LedgerSheetOut:
    target_month = month.strip() or date.today().strftime("%Y-%m")
    start_d, end_d = _parse_month(target_month)
    shifts: list[str] | None = None
    if shift_mode == "daily":
        shifts = ["daily"]
    elif shift_mode == "two":
        shifts = ["day", "night"]

    vars_list = await _load_site_ledger_vars(db, site_id)
    columns = [_col_from_var(v) for v in vars_list]
    var_labels = {c.id: c.label for c in columns}
    var_ids = [c.id for c in columns]

    entries: list[LedgerEntryOut] = []
    prev_meter_values: dict[str, float] = {}
    cell_audits: dict[str, LedgerAuditOut] = {}

    if var_ids:
        entry_filters = [
            ScadaManualEntry.site_id == site_id,
            ScadaManualEntry.variable_id.in_(var_ids),
            ScadaManualEntry.entry_date >= start_d,
            ScadaManualEntry.entry_date <= end_d,
        ]
        if shifts is not None:
            entry_filters.append(ScadaManualEntry.shift.in_(shifts))
        entry_rows = list(
            (
                await db.execute(
                    select(ScadaManualEntry)
                    .where(*entry_filters)
                    .order_by(ScadaManualEntry.entry_date.asc(), ScadaManualEntry.id.asc())
                )
            )
            .scalars()
            .all()
        )
        entry_rows.sort(
            key=lambda e: (e.entry_date, _shift_sort_minutes(e.shift), e.id)
        )
        entries = [
            LedgerEntryOut(
                id=e.id,
                variable_id=e.variable_id,
                entry_date=e.entry_date.isoformat(),
                shift=e.shift,
                value=e.value,
                text_value=e.text_value,
                operator_id=e.operator_id,
                updated_at=e.updated_at,
            )
            for e in entry_rows
        ]

        # 查询上月末之前最近一条累计表底数（用于计算 1 号用量）
        meter_var_ids = [c.id for c in columns if c.entry_mode == "meter"]
        for mvid in meter_var_ids:
            prev_row = (
                await db.execute(
                    select(ScadaManualEntry.value)
                    .where(
                        ScadaManualEntry.site_id == site_id,
                        ScadaManualEntry.variable_id == mvid,
                        ScadaManualEntry.entry_date < start_d,
                        ScadaManualEntry.value.is_not(None),
                    )
                    .order_by(ScadaManualEntry.entry_date.desc(), ScadaManualEntry.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if prev_row is not None:
                prev_meter_values[str(mvid)] = float(prev_row)

        # 查询当月修订留痕（每单元格保留最新一条，用于前端修订角标提示）
        audit_rows = (
            await db.execute(
                select(ScadaManualEntryAudit, SysUser.username, SysUser.nickname)
                .outerjoin(SysUser, ScadaManualEntryAudit.operator_id == SysUser.id)
                .where(
                    ScadaManualEntryAudit.site_id == site_id,
                    ScadaManualEntryAudit.entry_date >= start_d,
                    ScadaManualEntryAudit.entry_date <= end_d,
                )
                .order_by(ScadaManualEntryAudit.created_at.desc())
            )
        ).all()
        for aud, uname, nick in audit_rows:
            cell_key = f"{aud.entry_date.isoformat()}__{aud.shift}__{aud.variable_id}"
            if cell_key not in cell_audits:
                cell_audits[cell_key] = LedgerAuditOut(
                    id=aud.id,
                    variable_id=aud.variable_id,
                    variable_label=var_labels.get(aud.variable_id, f"#{aud.variable_id}"),
                    entry_date=aud.entry_date.isoformat(),
                    shift=aud.shift,
                    old_value=aud.old_value,
                    new_value=aud.new_value,
                    reason=aud.reason,
                    operator_name=str(nick or uname or f"UID-{aud.operator_id}"),
                    created_at=aud.created_at,
                )

    return LedgerSheetOut(
        site_id=site_id,
        month=target_month,
        shift_mode=shift_mode,
        lock_cutoff_date=_lock_cutoff_date().isoformat(),
        columns=columns,
        entries=entries,
        prev_meter_values=prev_meter_values,
        cell_audits=cell_audits,
    )


@router.post("/batch-upsert", response_model=LedgerBatchUpsertOut)
async def batch_upsert_ledger(
    site_id: int,
    payload: LedgerBatchUpsertIn,
    user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> LedgerBatchUpsertOut:
    cutoff = _lock_cutoff_date()
    vars_list = await _load_site_ledger_vars(db, site_id)
    valid_var_ids = {v.id for v in vars_list}

    saved = 0
    deleted = 0
    audited = 0
    latest_numeric: dict[int, tuple[date, int, float]] = {}

    today = date.today()
    for cell in payload.cells:
        if cell.variable_id not in valid_var_ids:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"台账列 {cell.variable_id} 不属于当前站点",
            )
        if cell.entry_date > today:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"不能录入未来日期（{cell.entry_date.isoformat()}）的运行数据",
            )
        is_history = cell.entry_date < cutoff
        if is_history and not payload.unlock_history:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"{cell.entry_date.isoformat()} 已超过 {EDITABLE_WINDOW_DAYS} 天编辑窗口，请先解锁历史修改",
            )

        existing = (
            await db.execute(
                select(ScadaManualEntry).where(
                    and_(
                        ScadaManualEntry.site_id == site_id,
                        ScadaManualEntry.variable_id == cell.variable_id,
                        ScadaManualEntry.entry_date == cell.entry_date,
                        ScadaManualEntry.shift == cell.shift,
                    )
                )
            )
        ).scalar_one_or_none()

        old_str = ""
        if existing is not None:
            old_str = (
                existing.text_value
                if existing.value is None and existing.text_value
                else ("" if existing.value is None else str(existing.value))
            )
        new_str = (
            cell.text_value.strip()
            if cell.value is None and cell.text_value.strip()
            else ("" if cell.value is None else str(cell.value))
        )

        is_empty = cell.value is None and not cell.text_value.strip()
        if is_empty:
            if existing is not None:
                await db.delete(existing)
                deleted += 1
                if old_str:
                    db.add(
                        ScadaManualEntryAudit(
                            site_id=site_id,
                            variable_id=cell.variable_id,
                            entry_date=cell.entry_date,
                            shift=cell.shift,
                            old_value=old_str,
                            new_value="",
                            reason=payload.reason.strip()
                            or ("历史解锁清空" if is_history else "清空数据"),
                            operator_id=user.id,
                        )
                    )
                    audited += 1
            continue

        if existing is None:
            record = ScadaManualEntry(
                site_id=site_id,
                variable_id=cell.variable_id,
                entry_date=cell.entry_date,
                shift=cell.shift,
                value=cell.value,
                text_value=cell.text_value.strip(),
                operator_id=user.id,
                updated_at=datetime.now(UTC),
            )
            db.add(record)
            saved += 1
            if is_history:
                db.add(
                    ScadaManualEntryAudit(
                        site_id=site_id,
                        variable_id=cell.variable_id,
                        entry_date=cell.entry_date,
                        shift=cell.shift,
                        old_value="",
                        new_value=new_str,
                        reason=payload.reason.strip() or "历史解锁补录",
                        operator_id=user.id,
                    )
                )
                audited += 1
        else:
            changed = existing.value != cell.value or existing.text_value != cell.text_value.strip()
            if changed:
                existing.value = cell.value
                existing.text_value = cell.text_value.strip()
                existing.operator_id = user.id
                existing.updated_at = datetime.now(UTC)
                saved += 1
                db.add(
                    ScadaManualEntryAudit(
                        site_id=site_id,
                        variable_id=cell.variable_id,
                        entry_date=cell.entry_date,
                        shift=cell.shift,
                        old_value=old_str,
                        new_value=new_str,
                        reason=payload.reason.strip()
                        or ("历史解锁修正" if is_history else "台账修改"),
                        operator_id=user.id,
                    )
                )
                audited += 1

        if cell.value is not None:
            curr_order = (cell.entry_date, _shift_sort_minutes(cell.shift))
            prev_triple = latest_numeric.get(cell.variable_id)
            if prev_triple is None or curr_order >= (prev_triple[0], prev_triple[1]):
                latest_numeric[cell.variable_id] = (
                    cell.entry_date,
                    _shift_sort_minutes(cell.shift),
                    float(cell.value),
                )

    await db.commit()

    # 将最新数值同步写入 Redis 实时缓存并广播 WS，看板与组态即时刷新
    if latest_numeric:
        try:
            redis = get_redis_client()
            now_ts = int(time.time())
            pts = [
                TelemetryPoint(id=vid, v=val, ts=now_ts, q="good")
                for vid, (_dt, _mins, val) in latest_numeric.items()
            ]
            changed_pts = await publish_points(redis, site_id=site_id, points=pts)
            if changed_pts:
                await realtime_hub.broadcast_delta(site_id, changed_pts)
        except Exception:
            pass

    if saved > 0 or deleted > 0:
        try:
            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "ledger_updated",
                    "site_id": site_id,
                    "operator": str(user.nickname or user.username),
                    "operator_id": user.id,
                    "saved": saved,
                    "deleted": deleted,
                },
            )
        except Exception:
            pass

    return LedgerBatchUpsertOut(saved=saved, deleted=deleted, audited=audited)


@router.post("/columns", response_model=LedgerColumnOut, status_code=status.HTTP_201_CREATED)
async def create_ledger_column(
    site_id: int,
    payload: LedgerColumnIn,
    _admin: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> LedgerColumnOut:
    module = await _ensure_site_manual_module(db, site_id)
    meta: dict[str, Any] = {
        "unit": payload.unit.strip(),
        "entry_mode": payload.entry_mode,
        "agg": payload.agg,
        "order": payload.order,
    }
    if payload.unit_price is not None:
        meta["unit_price"] = payload.unit_price
    if payload.limit_max is not None:
        meta["limit_max"] = payload.limit_max

    var = ScadaVariable(
        module_id=module.id,
        name=payload.name.strip(),
        details=payload.label.strip(),
        group=payload.group.strip() or "通用记录",
        type="S" if payload.entry_mode == "text" else "F",
        rw=False,
        pulse=False,
        local=True,
        address="",
        meta=meta,
    )
    db.add(var)
    await db.commit()
    await db.refresh(var)
    return _col_from_var(var)


@router.put("/columns/{column_id}", response_model=LedgerColumnOut)
async def update_ledger_column(
    site_id: int,
    column_id: int,
    payload: LedgerColumnIn,
    _admin: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> LedgerColumnOut:
    var = (
        await db.execute(
            select(ScadaVariable)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(
                ScadaVariable.id == column_id,
                ScadaModule.site_id == site_id,
                ScadaVariable.local.is_(True),
            )
        )
    ).scalar_one_or_none()
    if var is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="台账列不存在")

    meta: dict[str, Any] = {
        "unit": payload.unit.strip(),
        "entry_mode": payload.entry_mode,
        "agg": payload.agg,
        "order": payload.order,
    }
    if payload.unit_price is not None:
        meta["unit_price"] = payload.unit_price
    if payload.limit_max is not None:
        meta["limit_max"] = payload.limit_max

    var.name = payload.name.strip()
    var.details = payload.label.strip()
    var.group = payload.group.strip() or "通用记录"
    var.type = "S" if payload.entry_mode == "text" else "F"
    var.meta = meta
    await db.commit()
    await db.refresh(var)
    return _col_from_var(var)


@router.delete("/columns/{column_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_ledger_column(
    site_id: int,
    column_id: int,
    _admin: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    var = (
        await db.execute(
            select(ScadaVariable)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(
                ScadaVariable.id == column_id,
                ScadaModule.site_id == site_id,
                ScadaVariable.local.is_(True),
            )
        )
    ).scalar_one_or_none()
    if var is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="台账列不存在")
    await db.delete(var)
    await db.commit()


@router.post("/columns/init-defaults", response_model=list[LedgerColumnOut])
async def init_default_ledger_columns(
    site_id: int,
    _admin: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[LedgerColumnOut]:
    existing = await _load_site_ledger_vars(db, site_id)
    existing_names = {v.name for v in existing}

    module = await _ensure_site_manual_module(db, site_id)
    presets: list[dict[str, Any]] = [
        {
            "name": "LEDGER_ELEC_METER",
            "label": "电表读数",
            "group": "能耗计量",
            "unit": "kWh",
            "entry_mode": "meter",
            "agg": "sum",
            "unit_price": 0.85,
            "order": 10,
        },
        {
            "name": "LEDGER_WATER_METER",
            "label": "水表读数",
            "group": "能耗计量",
            "unit": "m³",
            "entry_mode": "meter",
            "agg": "sum",
            "unit_price": 3.2,
            "order": 20,
        },
        {
            "name": "LEDGER_PAC",
            "label": "PAC 聚合氯化铝",
            "group": "药剂耗用",
            "unit": "kg",
            "entry_mode": "direct",
            "agg": "sum",
            "order": 30,
        },
        {
            "name": "LEDGER_PAM",
            "label": "PAM 絮凝剂",
            "group": "药剂耗用",
            "unit": "kg",
            "entry_mode": "direct",
            "agg": "sum",
            "order": 40,
        },
        {
            "name": "LEDGER_CARBON",
            "label": "碳源 / 葡萄糖",
            "group": "药剂耗用",
            "unit": "kg",
            "entry_mode": "direct",
            "agg": "sum",
            "order": 50,
        },
        {
            "name": "LEDGER_COD_IN",
            "label": "进水 COD",
            "group": "化验监测",
            "unit": "mg/L",
            "entry_mode": "direct",
            "agg": "avg",
            "order": 60,
        },
        {
            "name": "LEDGER_COD_OUT",
            "label": "出水 COD",
            "group": "化验监测",
            "unit": "mg/L",
            "entry_mode": "direct",
            "agg": "avg",
            "limit_max": 50.0,
            "order": 70,
        },
        {
            "name": "LEDGER_NH3N",
            "label": "出水氨氮",
            "group": "化验监测",
            "unit": "mg/L",
            "entry_mode": "direct",
            "agg": "avg",
            "limit_max": 8.0,
            "order": 80,
        },
        {
            "name": "LEDGER_REMARK",
            "label": "运行备注",
            "group": "交接备注",
            "unit": "",
            "entry_mode": "text",
            "agg": "none",
            "order": 90,
        },
    ]
    created: list[ScadaVariable] = []
    for item in presets:
        if item["name"] in existing_names:
            continue
        meta: dict[str, Any] = {
            "unit": item["unit"],
            "entry_mode": item["entry_mode"],
            "agg": item["agg"],
            "order": item["order"],
        }
        if "unit_price" in item:
            meta["unit_price"] = item["unit_price"]
        if "limit_max" in item:
            meta["limit_max"] = item["limit_max"]
        v = ScadaVariable(
            module_id=module.id,
            name=item["name"],
            details=item["label"],
            group=item["group"],
            type="S" if item["entry_mode"] == "text" else "F",
            rw=False,
            pulse=False,
            local=True,
            address="",
            meta=meta,
        )
        db.add(v)
        created.append(v)
    if created:
        await db.commit()
    all_vars = await _load_site_ledger_vars(db, site_id)
    return [_col_from_var(v) for v in all_vars]


@router.get("/audits", response_model=list[LedgerAuditOut])
async def list_ledger_audits(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=100, ge=1, le=300),
) -> list[LedgerAuditOut]:
    vars_list = await _load_site_ledger_vars(db, site_id)
    var_labels = {v.id: (v.details or v.name) for v in vars_list}
    rows = (
        await db.execute(
            select(ScadaManualEntryAudit, SysUser.username, SysUser.nickname)
            .outerjoin(SysUser, ScadaManualEntryAudit.operator_id == SysUser.id)
            .where(ScadaManualEntryAudit.site_id == site_id)
            .order_by(ScadaManualEntryAudit.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        LedgerAuditOut(
            id=aud.id,
            variable_id=aud.variable_id,
            variable_label=var_labels.get(aud.variable_id, f"#{aud.variable_id}"),
            entry_date=aud.entry_date.isoformat(),
            shift=aud.shift,
            old_value=aud.old_value,
            new_value=aud.new_value,
            reason=aud.reason,
            operator_name=str(nick or uname or f"UID-{aud.operator_id}"),
            created_at=aud.created_at,
        )
        for aud, uname, nick in rows
    ]
