import asyncio
import time
from collections.abc import AsyncGenerator
from typing import Any

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient

from app.core.redis import get_redis
from app.core.security import create_access_token
from app.domains.realtime.hub import TelemetryPoint, publish_points, read_snapshot, realtime_hub
from app.main import app


@pytest.mark.asyncio
async def test_publish_points_only_emits_changed_and_marks_stale() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    now = 1_700_000_100

    first_delta = await publish_points(
        redis,
        site_id=1,
        points=[
            TelemetryPoint(id=101, v=34.2, ts=now, q="good"),
            TelemetryPoint(id=102, v=1.18, ts=now - 30, q="good"),
        ],
    )
    assert len(first_delta) == 2

    # Repeat same values: zero delta emitted
    second_delta = await publish_points(
        redis,
        site_id=1,
        points=[
            TelemetryPoint(id=101, v=34.2, ts=now + 5, q="good"),
            TelemetryPoint(id=102, v=1.18, ts=now - 30, q="good"),
        ],
    )
    assert second_delta == []

    # Snapshot marks var 102 as stale (30s > 15s threshold)
    snap = await read_snapshot(
        redis,
        site_id=1,
        variable_ids=[101, 102, 999],
        now_ts=now,
        stale_threshold_seconds=15,
    )
    assert snap[0]["q"] == "good"
    assert snap[0]["v"] == 34.2
    assert snap[1]["q"] == "stale"
    assert snap[2]["q"] == "stale"
    assert snap[2]["v"] is None
    await redis.aclose()


def test_websocket_subscribe_snapshot_and_filtered_delta() -> None:
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def _override_redis() -> AsyncGenerator[Any, None]:
        yield fake_redis

    app.dependency_overrides[get_redis] = _override_redis
    token = create_access_token(user_id=1, username="operator1", roles=["operator"])

    try:
        with TestClient(app) as client:
            with client.websocket_connect(f"/api/v2/ws/realtime?token={token}") as ws:
                ws.send_json({"type": "ping"})
                pong = ws.receive_json()
                assert pong["type"] == "pong"

                ws.send_json(
                    {
                        "type": "subscribe",
                        "subId": "scada-main",
                        "siteId": 1,
                        "variableIds": [101, 102],
                    }
                )
                snap = ws.receive_json()
                assert snap["type"] == "snapshot"
                assert snap["subId"] == "scada-main"
                assert len(snap["points"]) == 2

                # Broadcast delta containing subscribed (101) and unsubscribed (205)
                asyncio.run(
                    realtime_hub.broadcast_delta(
                        1,
                        [
                            {"id": 101, "v": 35.6, "ts": int(time.time()), "q": "good"},
                            {"id": 205, "v": 99.0, "ts": int(time.time()), "q": "good"},
                        ],
                    )
                )
                delta = ws.receive_json()
                assert delta["type"] == "delta"
                assert [p["id"] for p in delta["points"]] == [101]

                ws.send_json({"type": "unsubscribe", "subId": "scada-main"})
    finally:
        app.dependency_overrides.clear()
