import time
from typing import Annotated, Any

import jwt
from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect, status

from app.core.redis import get_redis
from app.core.security import decode_access_token
from app.domains.realtime.hub import read_snapshot, realtime_hub

router = APIRouter(tags=["realtime"])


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
    try:
        while True:
            msg = await websocket.receive_json()
            msg_type = msg.get("type")

            if msg_type == "ping":
                await websocket.send_json({"type": "pong", "ts": int(time.time())})
            elif msg_type == "subscribe":
                sub_id = str(msg.get("subId", "default"))
                site_id = int(msg["siteId"])
                variable_ids = [int(v) for v in msg.get("variableIds", [])]
                realtime_hub.subscribe(websocket, sub_id, site_id, variable_ids)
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
    except WebSocketDisconnect:
        pass
    finally:
        realtime_hub.unregister(websocket)
