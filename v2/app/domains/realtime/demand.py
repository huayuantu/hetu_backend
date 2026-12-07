"""WebSocket 活跃看盘点位需求登记与采集器热轨即时唤醒协议（Redis 共享）"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterable
from typing import Any

from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

DEFAULT_DEMAND_TTL_SECONDS = 90


def demand_hash_key(site_id: int) -> str:
    return f"scada:demand:site:{site_id}"


def demand_wake_channel(site_id: int) -> str:
    return f"scada:demand:wake:{site_id}"


async def set_connection_demand(
    redis: Any,
    conn_id: str,
    site_id: int,
    variable_ids: Iterable[int],
    *,
    ttl_seconds: int = DEFAULT_DEMAND_TTL_SECONDS,
    now_ts: int | None = None,
    notify_wake: bool = True,
) -> None:
    """登记或清空单个 WebSocket 连接在指定站点上的实时看盘点位需求"""
    unique_ids = sorted({int(vid) for vid in variable_ids if int(vid) > 0})
    key = demand_hash_key(site_id)
    now = now_ts if now_ts is not None else int(time.time())
    try:
        if not unique_ids:
            await redis.hdel(key, conn_id)
            return
        payload = json.dumps({"ids": unique_ids, "expires_at": now + ttl_seconds})
        await redis.hset(key, conn_id, payload)
        await redis.expire(key, ttl_seconds)
        if notify_wake:
            await redis.publish(demand_wake_channel(site_id), "wake")
    except RedisError:
        logger.warning("Failed to update demand for site %s conn %s", site_id, conn_id, exc_info=True)


async def clear_connection_demand(
    redis: Any,
    conn_id: str,
    site_ids: Iterable[int],
) -> None:
    """断开连接或取消订阅时立即释放对应站点的热采集需求"""
    for site_id in set(site_ids):
        try:
            await redis.hdel(demand_hash_key(site_id), conn_id)
        except RedisError:
            logger.warning(
                "Failed to clear demand for site %s conn %s", site_id, conn_id, exc_info=True
            )


async def get_active_demand_ids(
    redis: Any,
    site_id: int,
    *,
    now_ts: int | None = None,
) -> set[int]:
    """汇总当前站点所有活跃连接的点位需求并集（自动忽略并清理已过期条目）"""
    now = now_ts if now_ts is not None else int(time.time())
    key = demand_hash_key(site_id)
    try:
        raw_map: dict[str, str] = await redis.hgetall(key)
    except RedisError:
        logger.warning("Failed to read active demand for site %s", site_id, exc_info=True)
        return set()

    active_ids: set[int] = set()
    expired_fields: list[str] = []
    for field, raw_val in raw_map.items():
        try:
            parsed = json.loads(raw_val)
            expires_at = int(parsed.get("expires_at", 0))
            if expires_at < now:
                expired_fields.append(field)
                continue
            for vid in parsed.get("ids", []):
                active_ids.add(int(vid))
        except (TypeError, ValueError):
            expired_fields.append(field)

    if expired_fields:
        try:
            await redis.hdel(key, *expired_fields)
        except RedisError:
            pass

    return active_ids
