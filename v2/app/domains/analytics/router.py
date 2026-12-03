from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated, Any, Protocol

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.domains.auth.deps import get_current_user, require_admin
from app.models.existing import ScadaModule, ScadaVariable, SysUser
from app.models.v2_tables import ScadaManualEntry, ScadaQueryPreset

router = APIRouter(prefix="/api/v2/sites/{site_id}/analytics", tags=["analytics"])


class PromClientProtocol(Protocol):
    async def query_range(
        self, query: str, start: int, end: int, step: int
    ) -> list[dict[str, Any]]: ...


class HttpPromClient:
    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")

    async def query_range(
        self, query: str, start: int, end: int, step: int
    ) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.get(
                f"{self._base_url}/api/v1/query_range",
                params={"query": query, "start": start, "end": end, "step": step},
            )
            if resp.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Prometheus HTTP {resp.status_code}",
                )
            body = resp.json()
            if body.get("status") != "success":
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Prometheus query error: {body.get('error', 'unknown')}",
                )
            return list(body.get("data", {}).get("result", []))


def get_prom_client() -> PromClientProtocol:
    return HttpPromClient(settings.prometheus_url)


class AnalyticsQueryIn(BaseModel):
    variable_ids: list[int] = Field(..., min_length=1)
    start_time: int
    end_time: int
    step: int = Field(default=60, ge=1)


class SeriesPointOut(BaseModel):
    timestamp: int
    value: float


class SeriesSummaryOut(BaseModel):
    avg: float | None = None
    min: float | None = None
    max: float | None = None
    latest: float | None = None
    sample_count: int = 0


class AnalyticsSeriesOut(BaseModel):
    variable_id: int
    variable_name: str
    points: list[SeriesPointOut]
    summary: SeriesSummaryOut


class QueryPresetIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    variable_ids: list[int] = Field(..., min_length=1)
    time_range: str = "24h"
    step: str = "5m"


class QueryPresetOut(BaseModel):
    id: int
    site_id: int
    name: str
    variable_ids: list[int]
    time_range: str
    step: str
    created_at: datetime


@router.post("/query", response_model=list[AnalyticsSeriesOut])
async def query_analytics_range(
    site_id: int,
    payload: AnalyticsQueryIn,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    prom: Annotated[PromClientProtocol, Depends(get_prom_client)],
) -> list[AnalyticsSeriesOut]:
    if payload.start_time >= payload.end_time:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start_time must be less than end_time",
        )

    stmt = (
        select(ScadaVariable, ScadaModule.module_number)
        .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
        .where(ScadaVariable.id.in_(payload.variable_ids), ScadaModule.site_id == site_id)
    )
    rows = (await db.execute(stmt)).all()
    if len(rows) != len(set(payload.variable_ids)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Some variables not found in this site",
        )

    by_module: dict[str, list[ScadaVariable]] = defaultdict(list)
    manual_vars: list[ScadaVariable] = []
    for var, mod_num in rows:
        if var.local:
            manual_vars.append(var)
        else:
            by_module[str(mod_num)].append(var)

    series_out: list[AnalyticsSeriesOut] = []
    for mod_num, mod_vars in by_module.items():
        names_regex = "|".join(v.name for v in mod_vars)
        promql = f'grm_{mod_num}_gauge{{name=~"{names_regex}"}}'
        raw_results = await prom.query_range(
            promql, payload.start_time, payload.end_time, payload.step
        )

        by_name: dict[str, list[SeriesPointOut]] = {}
        for item in raw_results:
            m_name = str(item.get("metric", {}).get("name", ""))
            pts = [
                SeriesPointOut(timestamp=int(val[0]), value=float(val[1]))
                for val in item.get("values", [])
            ]
            by_name[m_name] = pts

        for v in mod_vars:
            pts = by_name.get(v.name, [])
            if pts:
                vals = [p.value for p in pts]
                summary = SeriesSummaryOut(
                    avg=round(sum(vals) / len(vals), 4),
                    min=min(vals),
                    max=max(vals),
                    latest=vals[-1],
                    sample_count=len(vals),
                )
            else:
                summary = SeriesSummaryOut()
            series_out.append(
                AnalyticsSeriesOut(
                    variable_id=v.id,
                    variable_name=v.name,
                    points=pts,
                    summary=summary,
                )
            )

    # 手抄运行台账点位：直接从 PostgreSQL scada_manual_entry 查询，返回统一时序结构
    if manual_vars:
        start_d = datetime.fromtimestamp(payload.start_time, tz=UTC).date()
        end_d = datetime.fromtimestamp(payload.end_time, tz=UTC).date()
        manual_ids = [v.id for v in manual_vars]
        entry_rows = list(
            (
                await db.execute(
                    select(ScadaManualEntry)
                    .where(
                        ScadaManualEntry.site_id == site_id,
                        ScadaManualEntry.variable_id.in_(manual_ids),
                        ScadaManualEntry.entry_date >= start_d,
                        ScadaManualEntry.entry_date <= end_d,
                        ScadaManualEntry.value.is_not(None),
                    )
                    .order_by(ScadaManualEntry.entry_date.asc(), ScadaManualEntry.id.asc())
                )
            )
            .scalars()
            .all()
        )
        by_var_pts: dict[int, list[SeriesPointOut]] = defaultdict(list)
        shift_hour = {"day": 8, "daily": 12, "night": 20}
        for e in entry_rows:
            if e.value is None:
                continue
            hr = shift_hour.get(e.shift, 12)
            ts = int(
                datetime(
                    e.entry_date.year, e.entry_date.month, e.entry_date.day, hr, 0, tzinfo=UTC
                ).timestamp()
            )
            by_var_pts[e.variable_id].append(SeriesPointOut(timestamp=ts, value=float(e.value)))

        for v in manual_vars:
            pts = by_var_pts.get(v.id, [])
            if pts:
                vals = [p.value for p in pts]
                summary = SeriesSummaryOut(
                    avg=round(sum(vals) / len(vals), 4),
                    min=min(vals),
                    max=max(vals),
                    latest=vals[-1],
                    sample_count=len(vals),
                )
            else:
                summary = SeriesSummaryOut()
            series_out.append(
                AnalyticsSeriesOut(
                    variable_id=v.id,
                    variable_name=v.details or v.name,
                    points=pts,
                    summary=summary,
                )
            )

    return series_out


@router.get("/presets", response_model=list[QueryPresetOut])
async def list_query_presets(
    site_id: int,
    user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[QueryPresetOut]:
    rows = list(
        (
            await db.execute(
                select(ScadaQueryPreset)
                .where(ScadaQueryPreset.site_id == site_id, ScadaQueryPreset.user_id == user.id)
                .order_by(ScadaQueryPreset.id.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        QueryPresetOut(
            id=r.id,
            site_id=r.site_id,
            name=r.name,
            variable_ids=r.variable_ids,
            time_range=r.time_range,
            step=r.step,
            created_at=r.created_at,
        )
        for r in rows
    ]


@router.post("/presets", response_model=QueryPresetOut, status_code=status.HTTP_201_CREATED)
async def create_query_preset(
    site_id: int,
    payload: QueryPresetIn,
    user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> QueryPresetOut:
    record = ScadaQueryPreset(
        site_id=site_id,
        user_id=user.id,
        name=payload.name,
        variable_ids=payload.variable_ids,
        time_range=payload.time_range,
        step=payload.step,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return QueryPresetOut(
        id=record.id,
        site_id=record.site_id,
        name=record.name,
        variable_ids=record.variable_ids,
        time_range=record.time_range,
        step=record.step,
        created_at=record.created_at,
    )


@router.delete("/presets/{preset_id}")
async def delete_query_preset(
    site_id: int,
    preset_id: int,
    user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    record = (
        await db.execute(
            select(ScadaQueryPreset).where(
                ScadaQueryPreset.id == preset_id,
                ScadaQueryPreset.site_id == site_id,
                ScadaQueryPreset.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found")
    await db.delete(record)
    await db.commit()
    return {"ok": True}
