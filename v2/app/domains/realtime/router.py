import time
import uuid
from typing import Annotated, Any

import jwt
from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis
from app.core.security import decode_access_token
from app.domains.auth.deps import require_admin
from app.domains.realtime.commands import CommandService
from app.domains.realtime.demand import clear_connection_demand, set_connection_demand
from app.domains.realtime.hub import read_snapshot, realtime_hub
from app.models.existing import SysUser

router = APIRouter(tags=["realtime"])


class CommandIn(BaseModel):
    variable_id: int
    target_value: float = 1.0


class CommandOut(BaseModel):
    command_id: str
    site_id: int
    variable_id: int
    status: str
    actual_value: float | None = None
    error_msg: str | None = None


@router.post("/api/v2/sites/{site_id}/commands", response_model=CommandOut)
async def execute_site_command(
    site_id: int,
    payload: CommandIn,
    user: Annotated[SysUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Any, Depends(get_redis)],
) -> CommandOut:
    service = CommandService(db=db, redis=redis)
    audit = await service.execute_command(
        site_id=site_id,
        variable_id=payload.variable_id,
        target_value=payload.target_value,
        operator_id=user.id,
    )
    return CommandOut(
        command_id=audit.command_id,
        site_id=audit.site_id,
        variable_id=audit.variable_id,
        status=audit.status,
        actual_value=audit.actual_value,
        error_msg=audit.error_msg,
    )


@router.websocket("/api/v2/ws/realtime")
async def realtime_websocket(
    websocket: WebSocket,
    redis: Annotated[Any, Depends(get_redis)],
    token: str | None = Query(default=None),
) -> None:
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Missing token")
        return
    try:
        decode_access_token(token)
    except jwt.PyJWTError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token")
        return

    await websocket.accept()
    realtime_hub.register(websocket)
    conn_id = uuid.uuid4().hex
    sub_demands: dict[str, tuple[int, list[int]]] = {}

    async def _sync_site_demand(site_id: int, *, notify_wake: bool) -> None:
        merged: set[int] = set()
        for sid, vids in sub_demands.values():
            if sid == site_id:
                merged.update(vids)
        await set_connection_demand(redis, conn_id, site_id, merged, notify_wake=notify_wake)

    try:
        while True:
            msg = await websocket.receive_json()
            msg_type = msg.get("type")

            if msg_type == "ping":
                await websocket.send_json({"type": "pong", "ts": int(time.time())})
                for sid in {s for s, vids in sub_demands.values() if vids}:
                    await _sync_site_demand(sid, notify_wake=False)
            elif msg_type == "subscribe":
                raw_site_id = msg.get("siteId", msg.get("site_id"))
                if raw_site_id is None:
                    continue
                sub_id = str(msg.get("subId", msg.get("sub_id", "default")))
                site_id = int(raw_site_id)
                raw_vars = msg.get("variableIds", msg.get("variable_ids", []))
                variable_ids = [int(v) for v in raw_vars]
                prev = sub_demands.get(sub_id)
                sub_demands[sub_id] = (site_id, variable_ids)
                realtime_hub.subscribe(websocket, sub_id, site_id, variable_ids)
                if prev is not None and prev[0] != site_id:
                    await _sync_site_demand(prev[0], notify_wake=False)
                await _sync_site_demand(site_id, notify_wake=bool(variable_ids))
                points = await read_snapshot(redis, site_id, variable_ids)
                await websocket.send_json(
                    {
                        "type": "snapshot",
                        "subId": sub_id,
                        "siteId": site_id,
                        "points": points,
                    }
                )
            elif msg_type == "unsubscribe":
                sub_id = str(msg.get("subId", "default"))
                realtime_hub.unsubscribe(websocket, sub_id)
                removed = sub_demands.pop(sub_id, None)
                if removed is not None:
                    await _sync_site_demand(removed[0], notify_wake=False)
    except WebSocketDisconnect:
        pass
    finally:
        realtime_hub.unregister(websocket)
        touched_sites = {sid for sid, _ in sub_demands.values()}
        if touched_sites:
            await clear_connection_demand(redis, conn_id, touched_sites)
