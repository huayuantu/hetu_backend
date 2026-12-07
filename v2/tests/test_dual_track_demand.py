import asyncio
from typing import Any

import pytest

from app.collector.drivers import DataSourceConfig
from app.collector.grm_client import GrmReadItem
from app.collector.runner import (
    MetricsRegistry,
    ModuleTarget,
    SingleProcessCollector,
    poll_module_subset,
)
from app.domains.realtime.demand import (
    clear_connection_demand,
    get_active_demand_ids,
    set_connection_demand,
)
from app.domains.realtime.hub import latest_hash_key


class _RecordingReader:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def read_batch(self, names: list[str]) -> list[GrmReadItem]:
        self.calls.append(list(names))
        return [GrmReadItem(name=n, value=42.0, error_code=0) for n in names]


@pytest.mark.asyncio
async def test_demand_union_expiry_and_clear(fake_redis: Any) -> None:
    await set_connection_demand(fake_redis, "c1", 1, [101, 102], ttl_seconds=60, now_ts=1000)
    await set_connection_demand(fake_redis, "c2", 1, [102, 103], ttl_seconds=10, now_ts=1000)

    assert await get_active_demand_ids(fake_redis, 1, now_ts=1005) == {101, 102, 103}
    # c2 过期后自动剔除
    assert await get_active_demand_ids(fake_redis, 1, now_ts=1020) == {101, 102}

    # 空数组立即释放 c1
    await set_connection_demand(fake_redis, "c1", 1, [], ttl_seconds=60, now_ts=1025)
    assert await get_active_demand_ids(fake_redis, 1, now_ts=1025) == set()

    # clear_connection_demand 释放
    await set_connection_demand(fake_redis, "c3", 1, [201], ttl_seconds=60, now_ts=1030)
    await clear_connection_demand(fake_redis, "c3", [1])
    assert await get_active_demand_ids(fake_redis, 1, now_ts=1030) == set()


@pytest.mark.asyncio
async def test_poll_module_subset_reads_only_requested_variables(fake_redis: Any) -> None:
    target = ModuleTarget(
        site_id=1,
        module_id=10,
        module_number="54513650108",
        module_secret="sec",
        module_url="http://grm.example",
        variables=((101, "DO_1"), (102, "COD_1"), (103, "NH3_1")),
        protocol="grm",
        configuration_version="v1",
    )
    reader = _RecordingReader()

    ok, changed = await poll_module_subset(target, reader, fake_redis, {101, 103}, now_ts=2000)
    assert ok is True
    assert changed == 2
    assert reader.calls == [["DO_1", "NH3_1"]]

    stored = await fake_redis.hgetall(latest_hash_key(1))
    assert set(stored.keys()) == {"101", "103"}


@pytest.mark.asyncio
async def test_hot_loop_sleeps_with_zero_calls_and_wakes_on_demand(fake_redis: Any) -> None:
    target = ModuleTarget(
        site_id=1,
        module_id=10,
        module_number="54513650108",
        module_secret="sec",
        module_url="http://grm.example",
        variables=((101, "DO_1"), (102, "COD_1"), (103, "NH3_1")),
        protocol="grm",
        poll_interval_seconds=1,
        history_push_interval_seconds=3600,
        configuration_version="v1",
    )
    source = DataSourceConfig(
        module_id=10,
        site_id=1,
        name="生产模块",
        protocol="grm",
        module_number="54513650108",
        module_secret="sec",
        module_url="http://grm.example",
        poll_interval_seconds=1,
        history_push_interval_seconds=3600,
    )
    reader = _RecordingReader()
    collector = SingleProcessCollector(redis=fake_redis, metrics=MetricsRegistry())
    wake_event = asyncio.Event()

    hot_task = asyncio.create_task(collector._hot_ondemand_loop(target, reader, source, wake_event))
    try:
        # 无人订阅时，等待一段时间应为 0 次调用
        await asyncio.sleep(0.15)
        assert reader.calls == []

        # 前端打开全览/SCADA 订阅 102 号点并唤醒
        await set_connection_demand(fake_redis, "ws-1", 1, [102])
        wake_event.set()
        await asyncio.sleep(0.15)
        assert len(reader.calls) >= 1
        assert reader.calls[0] == ["COD_1"]

        # 前端离开页面释放订阅，停止继续拉取
        await set_connection_demand(fake_redis, "ws-1", 1, [])
        calls_after_leave = len(reader.calls)
        await asyncio.sleep(0.15)
        assert len(reader.calls) == calls_after_leave
    finally:
        collector._stop_event.set()
        wake_event.set()
        await asyncio.wait_for(hot_task, timeout=2.0)
