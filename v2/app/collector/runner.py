"""单进程 asyncio 异步采集器（严格只读 OP=R，热写 Redis + 冷暴露 Prometheus /metrics）"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol

from fastapi import FastAPI, Response
from sqlalchemy import select

from app.collector.grm_client import AsyncGrmClient, GrmReadItem
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.redis import get_redis_client
from app.domains.realtime.hub import TelemetryPoint, publish_points
from app.models.existing import ScadaModule, ScadaVariable

logger = logging.getLogger(__name__)


class ReadOnlyGrmReader(Protocol):
    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]: ...


@dataclass(frozen=True)
class ModuleTarget:
    site_id: int
    module_id: int
    module_number: str
    module_secret: str
    module_url: str
    variables: list[tuple[int, str]]  # (variable_id, variable_name)


class MetricsRegistry:
    """轻量线程/协程安全内存指标表，输出标准 Prometheus 文本格式"""

    def __init__(self) -> None:
        self._values: dict[str, dict[str, float]] = {}

    def update_module(self, module_number: str, values: dict[str, float]) -> None:
        metric_name = f"grm_{module_number}_gauge"
        bucket = self._values.setdefault(metric_name, {})
        bucket.update(values)

    def render_prometheus_text(self) -> str:
        lines: list[str] = []
        for metric_name in sorted(self._values.keys()):
            lines.append(f"# TYPE {metric_name} gauge")
            for var_name, val in sorted(self._values[metric_name].items()):
                escaped = var_name.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'{metric_name}{{name="{escaped}"}} {val}')
        return "\n".join(lines) + ("\n" if lines else "")


def compute_backoff_seconds(
    base_interval: int, consecutive_failures: int, max_backoff: int = 30
) -> int:
    if consecutive_failures <= 0:
        return base_interval
    return min(max_backoff, base_interval * (2 ** min(consecutive_failures, 4)))


async def poll_module_once(
    target: ModuleTarget,
    reader: ReadOnlyGrmReader,
    redis: Any,
    metrics: MetricsRegistry,
    now_ts: int | None = None,
) -> tuple[bool, int]:
    """执行单模块一轮只读批量采集：成功写热路径 Redis + 冷路径 Metrics；失败标 stale"""
    ts = now_ts if now_ts is not None else int(time.time())
    if not target.variables:
        return True, 0

    id_by_name = {name: vid for vid, name in target.variables}
    names = [name for _, name in target.variables]

    try:
        items = await reader.read_batch(names)
    except Exception as exc:
        logger.warning("Module %s poll failed: %s", target.module_number, exc)
        stale_points = [
            TelemetryPoint(id=vid, v=None, ts=ts, q="stale") for vid, _ in target.variables
        ]
        await publish_points(redis, site_id=target.site_id, points=stale_points)
        return False, 0

    points: list[TelemetryPoint] = []
    metric_updates: dict[str, float] = {}
    for item in items:
        vid = id_by_name.get(item.name)
        if vid is None:
            continue
        if item.error_code == 0 and item.value is not None:
            points.append(TelemetryPoint(id=vid, v=item.value, ts=ts, q="good"))
            metric_updates[item.name] = item.value
        else:
            points.append(TelemetryPoint(id=vid, v=None, ts=ts, q="bad"))

    changed = await publish_points(redis, site_id=target.site_id, points=points)
    if metric_updates:
        metrics.update_module(target.module_number, metric_updates)
    return True, len(changed)


class SingleProcessCollector:
    """单进程异步采集器：替代旧版 Supervisor 多进程模型"""

    def __init__(
        self,
        redis: Any,
        metrics: MetricsRegistry,
        base_interval_seconds: int = 5,
    ) -> None:
        self._redis = redis
        self._metrics = metrics
        self._base_interval = max(3, base_interval_seconds)
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    async def load_targets_from_db(self) -> list[ModuleTarget]:
        async with AsyncSessionLocal() as db:
            modules = list((await db.execute(select(ScadaModule))).scalars().all())
            targets: list[ModuleTarget] = []
            for mod in modules:
                if mod.site_id is None:
                    continue
                vars_rows = list(
                    (
                        await db.execute(
                            select(ScadaVariable).where(
                                ScadaVariable.module_id == mod.id,
                                ScadaVariable.local.is_(False),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                targets.append(
                    ModuleTarget(
                        site_id=mod.site_id,
                        module_id=mod.id,
                        module_number=mod.module_number,
                        module_secret=mod.module_secret,
                        module_url=mod.module_url,
                        variables=[(v.id, v.name) for v in vars_rows],
                    )
                )
            return targets

    async def _module_loop(self, target: ModuleTarget) -> None:
        reader = AsyncGrmClient(
            module_number=target.module_number,
            module_secret=target.module_secret,
            module_url=target.module_url,
            redis=self._redis,
            batch_size=settings.grm_batch_size,
        )
        failures = 0
        while not self._stop_event.is_set():
            ok, _ = await poll_module_once(target, reader, self._redis, self._metrics)
            failures = 0 if ok else failures + 1
            delay = compute_backoff_seconds(self._base_interval, failures)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def start(self) -> None:
        targets = await self.load_targets_from_db()
        for target in targets:
            self._tasks.append(asyncio.create_task(self._module_loop(target)))

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


metrics_registry = MetricsRegistry()
metrics_app = FastAPI(title="Hetu SCADA Collector Metrics", version=settings.app_version)


@metrics_app.get("/metrics")
async def get_metrics() -> Response:
    return Response(
        content=metrics_registry.render_prometheus_text(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


async def run_collector_forever() -> None:
    collector = SingleProcessCollector(
        redis=get_redis_client(),
        metrics=metrics_registry,
        base_interval_seconds=settings.grm_poll_interval_seconds,
    )
    await collector.start()
    try:
        await asyncio.Event().wait()
    finally:
        await collector.stop()
