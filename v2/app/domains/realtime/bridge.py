"""Redis Pub/Sub -> FastAPI RealtimeHub 跨进程增量事件桥接器"""

import asyncio
import json
import logging
from typing import Any

from app.domains.realtime.hub import RealtimeHub, realtime_hub

logger = logging.getLogger(__name__)


async def process_delta_message(raw_data: Any, hub: RealtimeHub = realtime_hub) -> int:
    """解析单条 Redis scada:delta:* 消息并分发给订阅的 WebSocket 客户端"""
    if isinstance(raw_data, bytes):
        raw_text = raw_data.decode("utf-8", errors="ignore")
    elif isinstance(raw_data, str):
        raw_text = raw_data
    else:
        return 0

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return 0

    if payload.get("type") != "delta":
        return 0

    site_id = payload.get("siteId")
    points = payload.get("points")
    if not isinstance(site_id, int) or not isinstance(points, list):
        return 0

    await hub.broadcast_delta(site_id, points)
    return len(points)


class RedisDeltaBridge:
    def __init__(self, redis: Any, hub: RealtimeHub = realtime_hub) -> None:
        self._redis = redis
        self._hub = hub
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def _listen(self) -> None:
        pubsub = self._redis.pubsub()
        try:
            await pubsub.psubscribe("scada:delta:*")
            while not self._stop.is_set():
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
                if msg and msg.get("data") is not None:
                    await process_delta_message(msg["data"], self._hub)
                else:
                    await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("RedisDeltaBridge listener stopped: %s", exc)
        finally:
            try:
                await pubsub.punsubscribe("scada:delta:*")
                await pubsub.aclose()
            except Exception:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._listen())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
