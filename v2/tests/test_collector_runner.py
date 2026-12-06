import asyncio
import json
from dataclasses import replace
from typing import Any

import fakeredis.aioredis
import pytest

from app.collector.grm_client import GrmReadItem
from app.collector.runner import (
    MetricsRegistry,
    ModuleTarget,
    SingleProcessCollector,
    compute_backoff_seconds,
    poll_module_once,
)
from app.domains.realtime.bridge import process_delta_message
from app.domains.realtime.hub import RealtimeHub, read_snapshot


class FakeReadOnlyReader:
    def __init__(self, items: list[GrmReadItem] | None = None, should_fail: bool = False) -> None:
        self._items = items or []
        self._should_fail = should_fail

    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        if self._should_fail:
            raise RuntimeError("GRM gateway unreachable")
        return self._items


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


@pytest.mark.unit
def test_compute_backoff_seconds_caps_at_max() -> None:
    assert compute_backoff_seconds(5, 0) == 5
    assert compute_backoff_seconds(5, 1) == 10
    assert compute_backoff_seconds(5, 2) == 20
    assert compute_backoff_seconds(5, 3) == 30
    assert compute_backoff_seconds(5, 8) == 30


@pytest.mark.unit
@pytest.mark.asyncio
async def test_poll_module_once_dual_writes_redis_and_prometheus_metrics() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    metrics = MetricsRegistry()
    target = ModuleTarget(
        site_id=1,
        module_id=10,
        module_number="M010",
        module_secret="sec",
        module_url="http://yunplc.com",
        variables=[(101, "出水COD"), (102, "好氧DO1")],
    )
    reader = FakeReadOnlyReader(
        items=[
            GrmReadItem(name="出水COD", value=34.2, error_code=0),
            GrmReadItem(name="好氧DO1", value=1.18, error_code=0),
        ]
    )

    ok, changed_cnt = await poll_module_once(target, reader, redis, metrics, now_ts=1_700_000_000)
    assert ok is True
    assert changed_cnt == 2

    snap = await read_snapshot(
        redis, site_id=1, variable_ids=[101, 102], now_ts=1_700_000_002, stale_threshold_seconds=15
    )
    assert snap[0]["v"] == 34.2 and snap[0]["q"] == "good"
    assert snap[1]["v"] == 1.18 and snap[1]["q"] == "good"

    prom_text = metrics.render_prometheus_text()
    assert "# TYPE grm_M010_gauge gauge" in prom_text
    assert 'grm_M010_gauge{name="出水COD"} 34.2' in prom_text
    assert 'grm_M010_gauge{name="好氧DO1"} 1.18' in prom_text
    await redis.aclose()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_poll_module_failure_marks_points_stale() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    metrics = MetricsRegistry()
    target = ModuleTarget(
        site_id=1,
        module_id=10,
        module_number="M010",
        module_secret="sec",
        module_url="http://yunplc.com",
        variables=[(101, "出水COD")],
    )
    ok, changed_cnt = await poll_module_once(
        target, FakeReadOnlyReader(should_fail=True), redis, metrics, now_ts=1_700_000_000
    )
    assert ok is False
    assert changed_cnt == 0

    snap = await read_snapshot(redis, site_id=1, variable_ids=[101], now_ts=1_700_000_001)
    assert snap[0]["q"] == "stale"
    await redis.aclose()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_redis_delta_bridge_forwards_to_subscribed_clients() -> None:
    hub = RealtimeHub()
    ws = FakeWebSocket()
    hub.subscribe(ws, "sub-1", site_id=1, variable_ids=[101])  # type: ignore[arg-type]

    raw = json.dumps(
        {
            "type": "delta",
            "siteId": 1,
            "points": [
                {"id": 101, "v": 36.5, "ts": 1000, "q": "good"},
                {"id": 999, "v": 1.0, "ts": 1000, "q": "good"},
            ],
        }
    )
    forwarded = await process_delta_message(raw, hub)
    assert forwarded == 2
    assert len(ws.sent) == 1
    assert ws.sent[0]["type"] == "delta"
    assert [p["id"] for p in ws.sent[0]["points"]] == [101]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_module_restarts_without_reloading_other_modules(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    unstable = ModuleTarget(1, 10, "M010", "sec", "http://test", [(101, "COD")])
    healthy = replace(unstable, module_id=11, module_number="M011")
    collector = SingleProcessCollector(
        redis=None, metrics=MetricsRegistry(), base_interval_seconds=3
    )
    starts: list[int] = []
    restarted = asyncio.Event()
    running = asyncio.Event()
    failures = [RuntimeError("Redis unavailable")]

    async def load_targets() -> list[ModuleTarget]:
        return [unstable, healthy]

    async def cycle(target: ModuleTarget) -> None:
        starts.append(target.module_id)
        if target == unstable:
            if failures:
                raise failures.pop()
            restarted.set()
        await running.wait()

    monkeypatch.setattr(collector, "load_targets_from_db", load_targets)
    monkeypatch.setattr(collector, "_module_loop", cycle)
    await collector.start()
    try:
        await asyncio.wait_for(restarted.wait(), 5)
        assert starts.count(unstable.module_id) == 2
        assert starts.count(healthy.module_id) == 1
        assert "Redis unavailable" in caplog.text
    finally:
        await collector.stop()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_disabling_module_cancels_restart_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = ModuleTarget(1, 10, "M010", "sec", "http://test", [(101, "COD")])
    enabled = [target]
    collector = SingleProcessCollector(redis=None, metrics=MetricsRegistry())
    failed = asyncio.Event()

    async def load_targets() -> list[ModuleTarget]:
        return enabled

    async def fail(_: ModuleTarget) -> None:
        failed.set()
        raise RuntimeError("Redis unavailable")

    monkeypatch.setattr(collector, "load_targets_from_db", load_targets)
    monkeypatch.setattr(collector, "_module_loop", fail)
    await collector.start()
    try:
        await asyncio.wait_for(failed.wait(), 1)
        task = collector._tasks[target.module_id][1]
        enabled.clear()
        await collector._reconcile_once()
        assert task.cancelled()
        assert collector._tasks == {}
    finally:
        await collector.stop()
