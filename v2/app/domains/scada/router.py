from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.domains.auth.deps import get_current_user
from app.models.existing import (
    ScadaDashboardCard,
    ScadaGraph,
    ScadaModule,
    ScadaSite,
    ScadaSiteVideoSource,
    ScadaVariable,
    SysUser,
)

router = APIRouter(prefix="/api/v2/sites", tags=["scada"])


class SiteSummaryOut(BaseModel):
    id: int
    name: str
    contact: str
    mobile: str
    status: int
    remark: str | None = None
    variable_count: int = 0


class VariableItemOut(BaseModel):
    id: int
    name: str
    type: str
    group: str
    rw: bool
    pulse: bool
    local: bool
    details: str
    module_id: int
    module_number: str


class GraphOptionOut(BaseModel):
    id: int
    name: str
    order: int
    status: int
    remark: str | None = None


class GraphDetailOut(GraphOptionOut):
    site_id: int
    data: str


class GraphUpdateIn(BaseModel):
    data: str = Field(..., min_length=2)
    name: str | None = None
    remark: str | None = None


class VideoSourceOut(BaseModel):
    id: int
    site_id: int
    device_id: str
    device_type: str
    channel: str
    status: int
    source_type: str


class DashboardCardItem(BaseModel):
    id: int | None = None
    variable_id: int
    variable_name: str
    title: str = ""
    card_type: str = "number"
    config: dict[str, Any] = Field(default_factory=dict)
    position: int = 0
    layout: dict[str, Any] | None = None


class DashboardCardsSaveIn(BaseModel):
    cards: list[DashboardCardItem]


async def _ensure_site(db: AsyncSession, site_id: int) -> ScadaSite:
    site = (await db.execute(select(ScadaSite).where(ScadaSite.id == site_id))).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Site not found")
    return site


@router.get("", response_model=list[SiteSummaryOut])
async def list_sites(
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[SiteSummaryOut]:
    sites = list((await db.execute(select(ScadaSite).order_by(ScadaSite.id))).scalars().all())
    count_rows = (
        await db.execute(
            select(ScadaModule.site_id, func.count(ScadaVariable.id))
            .join(ScadaVariable, ScadaVariable.module_id == ScadaModule.id)
            .group_by(ScadaModule.site_id)
        )
    ).all()
    counts_by_site = {int(row[0]): int(row[1]) for row in count_rows if row[0] is not None}

    return [
        SiteSummaryOut(
            id=s.id,
            name=s.name,
            contact=s.contact,
            mobile=s.mobile,
            status=s.status,
            remark=s.remark,
            variable_count=counts_by_site.get(s.id, 0),
        )
        for s in sites
    ]


@router.get("/{site_id}/variables", response_model=list[VariableItemOut])
async def list_site_variables(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    group: str | None = Query(default=None),
    keywords: str | None = Query(default=None),
) -> list[VariableItemOut]:
    await _ensure_site(db, site_id)
    stmt = (
        select(ScadaVariable, ScadaModule.module_number)
        .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
        .where(ScadaModule.site_id == site_id)
        .order_by(ScadaVariable.id)
    )
    if group:
        stmt = stmt.where(ScadaVariable.group == group)
    if keywords:
        stmt = stmt.where(ScadaVariable.name.ilike(f"%{keywords}%"))

    rows = (await db.execute(stmt)).all()
    return [
        VariableItemOut(
            id=v.id,
            name=v.name,
            type=v.type,
            group=v.group,
            rw=v.rw,
            pulse=v.pulse,
            local=v.local,
            details=v.details,
            module_id=v.module_id,
            module_number=str(mod_num),
        )
        for v, mod_num in rows
    ]


@router.get("/{site_id}/graphs", response_model=list[GraphOptionOut])
async def list_site_graphs(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[GraphOptionOut]:
    await _ensure_site(db, site_id)
    graphs = list(
        (
            await db.execute(
                select(ScadaGraph)
                .where(ScadaGraph.site_id == site_id)
                .order_by(ScadaGraph.order, ScadaGraph.id)
            )
        )
        .scalars()
        .all()
    )
    return [
        GraphOptionOut(id=g.id, name=g.name, order=g.order, status=g.status, remark=g.remark)
        for g in graphs
    ]


@router.get("/{site_id}/graphs/{graph_id}", response_model=GraphDetailOut)
async def get_site_graph(
    site_id: int,
    graph_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> GraphDetailOut:
    graph = (
        await db.execute(
            select(ScadaGraph).where(ScadaGraph.id == graph_id, ScadaGraph.site_id == site_id)
        )
    ).scalar_one_or_none()
    if graph is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Graph not found")
    return GraphDetailOut(
        id=graph.id,
        site_id=graph.site_id,
        name=graph.name,
        order=graph.order,
        status=graph.status,
        remark=graph.remark,
        data=graph.data,
    )


@router.put("/{site_id}/graphs/{graph_id}", response_model=GraphDetailOut)
async def update_site_graph(
    site_id: int,
    graph_id: int,
    payload: GraphUpdateIn,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> GraphDetailOut:
    graph = (
        await db.execute(
            select(ScadaGraph).where(ScadaGraph.id == graph_id, ScadaGraph.site_id == site_id)
        )
    ).scalar_one_or_none()
    if graph is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Graph not found")

    graph.data = payload.data
    if payload.name is not None:
        graph.name = payload.name
    if payload.remark is not None:
        graph.remark = payload.remark
    await db.commit()
    await db.refresh(graph)
    return GraphDetailOut(
        id=graph.id,
        site_id=graph.site_id,
        name=graph.name,
        order=graph.order,
        status=graph.status,
        remark=graph.remark,
        data=graph.data,
    )


@router.get("/{site_id}/videos", response_model=list[VideoSourceOut])
async def list_site_videos(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[VideoSourceOut]:
    await _ensure_site(db, site_id)
    videos = list(
        (
            await db.execute(
                select(ScadaSiteVideoSource)
                .where(ScadaSiteVideoSource.site_id == site_id)
                .order_by(ScadaSiteVideoSource.id)
            )
        )
        .scalars()
        .all()
    )
    return [
        VideoSourceOut(
            id=v.id,
            site_id=v.site_id,
            device_id=v.device_id,
            device_type=v.device_type,
            channel=v.channel,
            status=v.status,
            source_type=v.source_type,
        )
        for v in videos
    ]


@router.get("/{site_id}/dashboard/cards", response_model=list[DashboardCardItem])
async def list_dashboard_cards(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[DashboardCardItem]:
    await _ensure_site(db, site_id)
    cards = list(
        (
            await db.execute(
                select(ScadaDashboardCard)
                .where(ScadaDashboardCard.site_id == site_id)
                .order_by(ScadaDashboardCard.position, ScadaDashboardCard.id)
            )
        )
        .scalars()
        .all()
    )
    return [
        DashboardCardItem(
            id=c.id,
            variable_id=c.variable_id,
            variable_name=c.variable_name,
            title=c.title,
            card_type=c.card_type,
            config=c.config or {},
            position=c.position,
            layout=c.layout,
        )
        for c in cards
    ]


@router.put("/{site_id}/dashboard/cards", response_model=list[DashboardCardItem])
async def save_dashboard_cards(
    site_id: int,
    payload: DashboardCardsSaveIn,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[DashboardCardItem]:
    await _ensure_site(db, site_id)
    await db.execute(delete(ScadaDashboardCard).where(ScadaDashboardCard.site_id == site_id))

    created: list[ScadaDashboardCard] = []
    for idx, item in enumerate(payload.cards):
        card = ScadaDashboardCard(
            site_id=site_id,
            variable_id=item.variable_id,
            variable_name=item.variable_name,
            title=item.title or item.variable_name,
            card_type=item.card_type,
            config=item.config,
            position=item.position if item.position is not None else idx,
            layout=item.layout,
        )
        db.add(card)
        created.append(card)

    await db.commit()
    for card in created:
        await db.refresh(card)

    return [
        DashboardCardItem(
            id=c.id,
            variable_id=c.variable_id,
            variable_name=c.variable_name,
            title=c.title,
            card_type=c.card_type,
            config=c.config or {},
            position=c.position,
            layout=c.layout,
        )
        for c in created
    ]
