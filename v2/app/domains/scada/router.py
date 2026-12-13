import asyncio
import base64
import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.collector.drivers import driver_registry
from app.collector.health import (
    SiteHealthOut,
    module_configuration_version,
    module_health_key,
    summarize_module_health,
    summarize_site_health,
)
from app.core.database import get_db
from app.core.redis import get_redis
from app.domains.auth.deps import get_current_user, require_admin
from app.domains.scada.dwg_vector_service import parse_dwg_bytes_to_compact_vector
from app.domains.scada.video_client import (
    fetch_ivm_stream,
    fetch_ys_stream,
    probe_ivm_channels,
    probe_ys_devices,
)
from app.models.existing import (
    ScadaDashboardCard,
    ScadaGraph,
    ScadaModule,
    ScadaSite,
    ScadaSiteVideoSource,
    ScadaVariable,
    SysUser,
)
from app.models.v2_tables import ScadaProcessGraph

logger = logging.getLogger(__name__)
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
    address: str = ""
    meta: dict[str, Any] = {}


class GraphOptionOut(BaseModel):
    id: int
    name: str
    order: int
    status: int
    remark: str | None = None


class GraphDetailOut(GraphOptionOut):
    site_id: int
    data: str


class GraphCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    data: str = Field(default='{"version":"5.5.2","objects":[]}', min_length=2)
    order: int = 0
    remark: str | None = None


class GraphUpdateIn(BaseModel):
    data: str = Field(..., min_length=2)
    name: str | None = None
    order: int | None = None
    remark: str | None = None


class ProcessGraphOptionOut(BaseModel):
    id: int
    name: str
    schema_version: str
    order: int
    status: int
    remark: str | None = None


class ProcessGraphDetailOut(ProcessGraphOptionOut):
    site_id: int
    data: str


class ProcessGraphCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    schema_version: str = Field(default="hetu-svg-v1", min_length=1, max_length=32)
    data: str = Field(
        default='{"schema":"hetu-svg-v1","containers":[],"devices":[],"pipes":[],"groups":[]}',
        min_length=2,
    )
    order: int = 0
    remark: str | None = None


class ProcessGraphUpdateIn(BaseModel):
    data: str = Field(..., min_length=2)
    name: str | None = None
    schema_version: str | None = None
    order: int | None = None
    remark: str | None = None


class DwgParseIn(BaseModel):
    filename: str = Field(default="drawing.dwg", min_length=1, max_length=255)
    data_base64: str = Field(..., min_length=4)


class VideoSourceOut(BaseModel):
    id: int
    site_id: int
    device_id: str
    device_type: str
    channel: str
    status: int
    source_type: str


class VideoSourceDetailOut(VideoSourceOut):
    video_source: str | None = None
    token: str | None = None
    error: str | None = None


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
    counts_by_site = {site_id: count for site_id, count in count_rows if site_id is not None}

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


@router.get("/{site_id}/collection-health", response_model=SiteHealthOut)
async def get_site_collection_health(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> SiteHealthOut:
    site = await _ensure_site(db, site_id)
    rows = (
        await db.execute(
            select(ScadaModule, func.count(ScadaVariable.id))
            .outerjoin(
                ScadaVariable,
                (ScadaVariable.module_id == ScadaModule.id) & ScadaVariable.local.is_(False),
            )
            .where(ScadaModule.site_id == site_id)
            .group_by(ScadaModule.id)
            .order_by(ScadaModule.id)
        )
    ).all()
    if not rows:
        return summarize_site_health([])
    async with redis.pipeline(transaction=False) as pipeline:
        for module, _ in rows:
            pipeline.hgetall(module_health_key(site_id, module.id))
        reports = await pipeline.execute()

    now = int(time.time())
    module_summaries = []
    for (module, count), report in zip(rows, reports, strict=True):
        inferred_protocol = driver_registry.infer_protocol(module.module_url, module.protocol)
        module_summaries.append(
            summarize_module_health(
                module_id=module.id,
                name=module.name,
                protocol=inferred_protocol,
                enabled=module.enabled and site.status != 0,
                point_count=count,
                interval_seconds=max(3, module.poll_interval_seconds or 5),
                archive_interval_seconds=max(5, module.history_push_interval_seconds or 60),
                report=report,
                now=now,
                configuration_version=module_configuration_version(module.updated_at),
            )
        )
    return summarize_site_health(module_summaries)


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
            address=v.address or "",
            meta=dict(v.meta or {}),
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


@router.post(
    "/{site_id}/graphs", response_model=GraphDetailOut, status_code=status.HTTP_201_CREATED
)
async def create_site_graph(
    site_id: int,
    payload: GraphCreateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> GraphDetailOut:
    await _ensure_site(db, site_id)
    graph = ScadaGraph(
        site_id=site_id,
        name=payload.name,
        data=payload.data,
        order=payload.order,
        status=1,
        remark=payload.remark,
    )
    db.add(graph)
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


@router.put("/{site_id}/graphs/{graph_id}", response_model=GraphDetailOut)
async def update_site_graph(
    site_id: int,
    graph_id: int,
    payload: GraphUpdateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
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
    if payload.order is not None:
        graph.order = payload.order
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


@router.delete("/{site_id}/graphs/{graph_id}")
async def delete_site_graph(
    site_id: int,
    graph_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    graph = (
        await db.execute(
            select(ScadaGraph).where(ScadaGraph.id == graph_id, ScadaGraph.site_id == site_id)
        )
    ).scalar_one_or_none()
    if graph is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Graph not found")
    await db.delete(graph)
    await db.commit()
    return {"ok": True}


@router.get("/{site_id}/videos", response_model=list[VideoSourceOut])
async def list_site_videos(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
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

    ivm_pairs = [(v.device_id, str(v.channel)) for v in videos if v.source_type == "VIM"]
    ys_devs = {v.device_id for v in videos if v.source_type != "VIM"}
    ivm_online = await probe_ivm_channels(redis, ivm_pairs) if ivm_pairs else {}
    ys_online = await probe_ys_devices(redis, ys_devs) if ys_devs else {}

    result: list[VideoSourceOut] = []
    for v in videos:
        if v.source_type == "VIM":
            live_flag = ivm_online.get((v.device_id, str(v.channel)))
        else:
            live_flag = ys_online.get(v.device_id)
        # 1=在线, 2=离线, 0=未探测/未知
        resolved_status = 1 if live_flag is True else (2 if live_flag is False else 0)
        result.append(
            VideoSourceOut(
                id=v.id,
                site_id=v.site_id,
                device_id=v.device_id,
                device_type=v.device_type,
                channel=v.channel,
                status=resolved_status,
                source_type=v.source_type,
            )
        )
    return result


@router.get("/{site_id}/videos/{video_id}", response_model=VideoSourceDetailOut)
async def get_site_video_detail(
    site_id: int,
    video_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> VideoSourceDetailOut:
    video = (
        await db.execute(
            select(ScadaSiteVideoSource).where(
                ScadaSiteVideoSource.id == video_id,
                ScadaSiteVideoSource.site_id == site_id,
            )
        )
    ).scalar_one_or_none()
    if video is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video source not found")

    video_url: str | None = None
    token: str | None = None
    err_msg: str | None = None
    try:
        if video.source_type == "YS":
            video_url, token = await fetch_ys_stream(redis, video.device_id, video.channel)
        elif video.source_type == "VIM":
            video_url, token = await fetch_ivm_stream(redis, video.device_id, video.channel)
        else:
            err_msg = f"不支持的视频源类型: {video.source_type}"
    except Exception as exc:
        logger.warning(
            "Failed to fetch video stream %s/%s: %s", video.device_id, video.channel, exc
        )
        err_msg = str(exc)

    return VideoSourceDetailOut(
        id=video.id,
        site_id=video.site_id,
        device_id=video.device_id,
        device_type=video.device_type,
        channel=video.channel,
        status=video.status,
        source_type=video.source_type,
        video_source=video_url,
        token=token,
        error=err_msg,
    )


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
    _user: Annotated[SysUser, Depends(require_admin)],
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


# ─────────────────────────────────────────────────────────────
# 新一代 SVG 工艺组态图页 CRUD（独立表 scada_process_graph）与 DWG 无状态解析
# ─────────────────────────────────────────────────────────────


@router.get("/{site_id}/process-graphs", response_model=list[ProcessGraphOptionOut])
async def list_site_process_graphs(
    site_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[ProcessGraphOptionOut]:
    await _ensure_site(db, site_id)
    graphs = list(
        (
            await db.execute(
                select(ScadaProcessGraph)
                .where(ScadaProcessGraph.site_id == site_id)
                .order_by(ScadaProcessGraph.order, ScadaProcessGraph.id)
            )
        )
        .scalars()
        .all()
    )
    return [
        ProcessGraphOptionOut(
            id=g.id,
            name=g.name,
            schema_version=g.schema_version,
            order=g.order,
            status=g.status,
            remark=g.remark,
        )
        for g in graphs
    ]


@router.get("/{site_id}/process-graphs/{graph_id}", response_model=ProcessGraphDetailOut)
async def get_site_process_graph(
    site_id: int,
    graph_id: int,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProcessGraphDetailOut:
    graph = (
        await db.execute(
            select(ScadaProcessGraph).where(
                ScadaProcessGraph.id == graph_id, ScadaProcessGraph.site_id == site_id
            )
        )
    ).scalar_one_or_none()
    if graph is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Process graph not found")
    return ProcessGraphDetailOut(
        id=graph.id,
        site_id=graph.site_id,
        name=graph.name,
        schema_version=graph.schema_version,
        order=graph.order,
        status=graph.status,
        remark=graph.remark,
        data=graph.data,
    )


@router.post(
    "/{site_id}/process-graphs",
    response_model=ProcessGraphDetailOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_site_process_graph(
    site_id: int,
    payload: ProcessGraphCreateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProcessGraphDetailOut:
    await _ensure_site(db, site_id)
    graph = ScadaProcessGraph(
        site_id=site_id,
        name=payload.name,
        schema_version=payload.schema_version,
        data=payload.data,
        order=payload.order,
        status=1,
        remark=payload.remark,
    )
    db.add(graph)
    await db.commit()
    await db.refresh(graph)
    return ProcessGraphDetailOut(
        id=graph.id,
        site_id=graph.site_id,
        name=graph.name,
        schema_version=graph.schema_version,
        order=graph.order,
        status=graph.status,
        remark=graph.remark,
        data=graph.data,
    )


@router.put("/{site_id}/process-graphs/{graph_id}", response_model=ProcessGraphDetailOut)
async def update_site_process_graph(
    site_id: int,
    graph_id: int,
    payload: ProcessGraphUpdateIn,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProcessGraphDetailOut:
    graph = (
        await db.execute(
            select(ScadaProcessGraph).where(
                ScadaProcessGraph.id == graph_id, ScadaProcessGraph.site_id == site_id
            )
        )
    ).scalar_one_or_none()
    if graph is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Process graph not found")

    graph.data = payload.data
    if payload.name is not None:
        graph.name = payload.name
    if payload.schema_version is not None:
        graph.schema_version = payload.schema_version
    if payload.order is not None:
        graph.order = payload.order
    if payload.remark is not None:
        graph.remark = payload.remark
    await db.commit()
    await db.refresh(graph)
    return ProcessGraphDetailOut(
        id=graph.id,
        site_id=graph.site_id,
        name=graph.name,
        schema_version=graph.schema_version,
        order=graph.order,
        status=graph.status,
        remark=graph.remark,
        data=graph.data,
    )


@router.delete("/{site_id}/process-graphs/{graph_id}")
async def delete_site_process_graph(
    site_id: int,
    graph_id: int,
    _user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    graph = (
        await db.execute(
            select(ScadaProcessGraph).where(
                ScadaProcessGraph.id == graph_id, ScadaProcessGraph.site_id == site_id
            )
        )
    ).scalar_one_or_none()
    if graph is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Process graph not found")
    await db.delete(graph)
    await db.commit()
    return {"ok": True}


@router.post("/{site_id}/dwg/parse")
async def parse_site_dwg(
    site_id: int,
    payload: DwgParseIn,
    _user: Annotated[SysUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    await _ensure_site(db, site_id)
    try:
        raw_b64 = payload.data_base64.split(",", 1)[-1]
        raw_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="无效的 Base64 文件内容"
        ) from exc

    if len(raw_bytes) > 30 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="DWG 文件不能超过 30MB",
        )

    try:
        return await asyncio.to_thread(
            parse_dwg_bytes_to_compact_vector, raw_bytes, payload.filename
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
