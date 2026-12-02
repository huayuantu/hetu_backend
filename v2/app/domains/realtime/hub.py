import json
import time
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket

from app.core.config import settings


def latest_hash_key(site_id: int) -> str:
    return f"scada:latest:{site_id}"


def delta_channel(site_id: int) -> str:
    return f"scada:delta:{site_id}"


@dataclass(frozen=True)
class TelemetryPoint:
    id: int
    v: float | None
    ts: int
    q: str = "good"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "v": self.v, "ts": self.ts, "q": self.q}


async def publish_points(
    redis: Any,
    site_id: int,
    points: list[TelemetryPoint],
    deadband: float = 0.0,
) -> list[dict[str, Any]]:
    """写入 Redis 最新快照 Hash，仅将变化点位发布至 Pub/Sub 增量频道"""
    if not points:
        return []

    hkey = latest_hash_key(site_id)
    fields = [str(p.id) for p in points]
    existing_raw = await redis.hmget(hkey, fields)

    changed: list[dict[str, Any]] = []
    mapping: dict[str, str] = {}

    for point, old_raw in zip(points, existing_raw, strict=True):
        payload = point.to_dict()
        mapping[str(point.id)] = json.dumps(payload)

        if old_raw is None:
            changed.append(payload)
            continue

        old = json.loads(old_raw)
        if old.get("q") != point.q:
            changed.append(payload)
            continue

        old_v = old.get("v")
        if old_v is None or point.v is None:
            if old_v != point.v:
                changed.append(payload)
        elif abs(float(point.v) - float(old_v)) > deadband:
            changed.append(payload)

    if mapping:
        await redis.hset(hkey, mapping=mapping)

    if changed:
        await redis.publish(
            delta_channel(site_id),
            json.dumps({"type": "delta", "siteId": site_id, "points": changed}),
        )

    return changed


async def read_snapshot(
    redis: Any,
    site_id: int,
    variable_ids: list[int],
    now_ts: int | None = None,
    stale_threshold_seconds: int | None = None,
) -> list[dict[str, Any]]:
    if not variable_ids:
        return []
    now = now_ts if now_ts is not None else int(time.time())
    threshold = (
        stale_threshold_seconds
        if stale_threshold_seconds is not None
        else settings.grm_stale_threshold_seconds
    )

    raw_list = await redis.hmget(latest_hash_key(site_id), [str(vid) for vid in variable_ids])
    out: list[dict[str, Any]] = []
    for vid, raw in zip(variable_ids, raw_list, strict=True):
        if raw is None:
            out.append({"id": vid, "v": None, "ts": 0, "q": "stale"})
            continue
        item = json.loads(raw)
        item_ts = int(item.get("ts", 0))
        quality = item.get("q", "good")
        if quality == "good" and (now - item_ts) > threshold:
            quality = "stale"
        out.append({"id": vid, "v": item.get("v"), "ts": item_ts, "q": quality})
    return out


class RealtimeHub:
    """客户端 WebSocket 订阅管理器（单连接多订阅 + 按点位精准过滤推送）"""

    def __init__(self) -> None:
        self._connections: dict[WebSocket, dict[str, tuple[int, set[int]]]] = {}

    def register(self, ws: WebSocket) -> None:
        self._connections.setdefault(ws, {})

    def unregister(self, ws: WebSocket) -> None:
        self._connections.pop(ws, None)

    def subscribe(self, ws: WebSocket, sub_id: str, site_id: int, variable_ids: list[int]) -> None:
        subs = self._connections.setdefault(ws, {})
        subs[sub_id] = (site_id, set(variable_ids))

    def unsubscribe(self, ws: WebSocket, sub_id: str) -> None:
        subs = self._connections.get(ws)
        if subs is not None:
            subs.pop(sub_id, None)

    async def broadcast_delta(self, site_id: int, points: list[dict[str, Any]]) -> None:
        if not points:
            return
        dead: list[WebSocket] = []
        for ws, subs in list(self._connections.items()):
            wanted_ids: set[int] = set()
            for sub_site_id, var_ids in subs.values():
                if sub_site_id == site_id:
                    wanted_ids.update(var_ids)
            if not wanted_ids:
                continue
            matched = [p for p in points if int(p["id"]) in wanted_ids]
            if not matched:
                continue
            try:
                await ws.send_json({"type": "delta", "siteId": site_id, "points": matched})
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.unregister(ws)

    async def broadcast_event(self, site_id: int, payload: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for ws, subs in list(self._connections.items()):
            if any(sub_site_id == site_id for sub_site_id, _ in subs.values()):
                try:
                    await ws.send_json(payload)
                except Exception:
                    dead.append(ws)
        for ws in dead:
            self.unregister(ws)


realtime_hub = RealtimeHub()
