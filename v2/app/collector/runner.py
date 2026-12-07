"""单进程 asyncio 异步采集器（严格只读 OP=R，热写 Redis + 冷暴露 Prometheus /metrics）"""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol

import uvicorn
from fastapi import FastAPI, Response
from sqlalchemy import select

from app.collector.drivers import DataSourceConfig, TagConfig, driver_registry
from app.collector.faults import classify_collection_error, make_partial_failure_fault
from app.collector.grm_client import GrmReadItem
from app.collector.health import module_configuration_version, record_module_health
from app.collector.rule_evaluator import (
    RealtimeRuleEvaluator,
    RuleSpec,
    dispatch_alert_transitions,
)
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.redis import get_redis_client
from app.domains.realtime.demand import demand_wake_channel, get_active_demand_ids
from app.domains.realtime.hub import TelemetryPoint, publish_points
from app.models.existing import ScadaModule, ScadaRule, ScadaSite, ScadaVariable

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
    protocol: str = "grm"
    config_json: str = "{}"
    poll_interval_seconds: int = 5
    history_push_interval_seconds: int = 60
    tags: tuple[TagConfig, ...] = ()
    configuration_version: str = ""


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
        if target.tags and hasattr(reader, "read_tags"):
            items = await reader.read_tags(list(target.tags))  # type: ignore[attr-defined]
        else:
            items = await reader.read_batch(names)
    except Exception as exc:
        logger.warning("Module %s poll failed: %s", target.module_number, exc)
        fault = classify_collection_error(target.protocol, exc)
        stale_points = [
            TelemetryPoint(id=vid, v=None, ts=ts, q="stale") for vid, _ in target.variables
        ]
        await publish_points(redis, site_id=target.site_id, points=stale_points)
        await record_module_health(
            redis,
            target.site_id,
            target.module_id,
            ts,
            0,
            target.configuration_version,
            fault=fault,
        )
        return False, 0

    points: list[TelemetryPoint] = []
    metric_updates: dict[str, float] = {}
    failed_samples: list[tuple[str, int]] = []
    for item in items:
        vid = id_by_name.get(item.name)
        if vid is None:
            continue
        if item.error_code == 0 and item.value is not None:
            points.append(TelemetryPoint(id=vid, v=item.value, ts=ts, q="good"))
            metric_updates[item.name] = item.value
        else:
            points.append(TelemetryPoint(id=vid, v=None, ts=ts, q="bad"))
            failed_samples.append((item.name, item.error_code))

    changed = await publish_points(redis, site_id=target.site_id, points=points)
    partial_fault = None
    total_points = len(target.variables)
    if len(metric_updates) < total_points:
        failed_count = total_points - len(metric_updates)
        partial_fault = make_partial_failure_fault(
            protocol=target.protocol,
            failed_samples=failed_samples,
            total_points=total_points,
            failed_points=failed_count,
        )
    await record_module_health(
        redis,
        target.site_id,
        target.module_id,
        ts,
        len(metric_updates),
        target.configuration_version,
        fault=partial_fault,
    )
    if metric_updates:
        metrics.update_module(target.module_number, metric_updates)
    return True, len(changed)


async def poll_module_subset(
    target: ModuleTarget,
    reader: ReadOnlyGrmReader,
    redis: Any,
    variable_ids: set[int],
    now_ts: int | None = None,
) -> tuple[bool, int]:
    """热轨按需采集：仅拉取当前前端全览/SCADA 订阅的精确点位子集并发布增量推送"""
    ts = now_ts if now_ts is not None else int(time.time())
    selected_vars = [(vid, name) for vid, name in target.variables if vid in variable_ids]
    if not selected_vars:
        return True, 0

    id_by_name = {name: vid for vid, name in selected_vars}
    names = [name for _, name in selected_vars]
    selected_tags = [t for t in target.tags if t.variable_id in variable_ids]

    try:
        if selected_tags and hasattr(reader, "read_tags"):
            items = await reader.read_tags(selected_tags)  # type: ignore[attr-defined]
        else:
            items = await reader.read_batch(names)
    except Exception as exc:
        logger.warning("Module %s hot poll failed: %s", target.module_number, exc)
        fault = classify_collection_error(target.protocol, exc)
        stale_points = [
            TelemetryPoint(id=vid, v=None, ts=ts, q="stale") for vid, _ in selected_vars
        ]
        await publish_points(redis, site_id=target.site_id, points=stale_points)
        await record_module_health(
            redis,
            target.site_id,
            target.module_id,
            ts,
            0,
            target.configuration_version,
            fault=fault,
        )
        return False, 0

    points: list[TelemetryPoint] = []
    for item in items:
        vid = id_by_name.get(item.name)
        if vid is None:
            continue
        if item.error_code == 0 and item.value is not None:
            points.append(TelemetryPoint(id=vid, v=item.value, ts=ts, q="good"))
        else:
            points.append(TelemetryPoint(id=vid, v=None, ts=ts, q="bad"))

    changed = await publish_points(redis, site_id=target.site_id, points=points)
    return True, len(changed)


async def _load_site_rules(site_id: int) -> list[RuleSpec]:
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(ScadaRule, ScadaVariable.name)
                .join(ScadaVariable, ScadaRule.variable_id == ScadaVariable.id)
                .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
                .where(ScadaModule.site_id == site_id)
            )
        ).all()
        return [
            RuleSpec(
                id=r.id,
                site_id=site_id,
                variable_id=r.variable_id,
                variable_name=str(var_name),
                name=r.name,
                description=r.description or "",
                alert_type=r.alert_type or "gt",
                alert_level=r.alert_level or "warning",
                threshold=float(r.threshold),
                state=int(r.state),
                duration=r.duration or "0s",
            )
            for r, var_name in rows
        ]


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
        self._tasks: dict[int, tuple[ModuleTarget, asyncio.Task[None]]] = {}
        self._reconcile_task: asyncio.Task[None] | None = None
        self._evaluator = RealtimeRuleEvaluator()

    async def load_targets_from_db(self) -> list[ModuleTarget]:
        async with AsyncSessionLocal() as db:
            modules = list(
                (
                    await db.execute(
                        select(ScadaModule)
                        .join(ScadaSite, ScadaModule.site_id == ScadaSite.id)
                        .where(ScadaSite.status != 0, ScadaModule.enabled.is_(True))
                    )
                )
                .scalars()
                .all()
            )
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
                tags = tuple(
                    TagConfig(
                        variable_id=v.id,
                        name=v.name,
                        address=v.address or v.name,
                        rw=v.rw,
                        pulse=v.pulse,
                        meta=dict(v.meta or {}),
                    )
                    for v in vars_rows
                )
                targets.append(
                    ModuleTarget(
                        site_id=mod.site_id,
                        module_id=mod.id,
                        module_number=mod.module_number,
                        module_secret=mod.module_secret,
                        module_url=mod.module_url,
                        variables=[(v.id, v.name) for v in vars_rows],
                        protocol=driver_registry.infer_protocol(mod.module_url, mod.protocol),
                        config_json=json.dumps(mod.config or {}, sort_keys=True),
                        poll_interval_seconds=max(3, int(mod.poll_interval_seconds or 5)),
                        history_push_interval_seconds=max(
                            5, int(mod.history_push_interval_seconds or 60)
                        ),
                        tags=tags,
                        configuration_version=module_configuration_version(mod.updated_at),
                    )
                )
            return targets

    async def _module_loop(self, target: ModuleTarget) -> None:
        cfg_dict = json.loads(target.config_json) if target.config_json else {}
        source = DataSourceConfig(
            site_id=target.site_id,
            module_id=target.module_id,
            name=target.module_number,
            protocol=target.protocol,
            module_number=target.module_number,
            module_secret=target.module_secret,
            module_url=target.module_url,
            poll_interval_seconds=target.poll_interval_seconds,
            history_push_interval_seconds=target.history_push_interval_seconds,
            config=cfg_dict,
        )
        driver = driver_registry.create(source=source, redis=self._redis)
        name_by_id = dict(target.variables)

        try:
            # 事件推送型驱动（如 MQTT）：长连接监听推送
            if driver.meta.mode == "push":

                async def _on_push_points(points: list[TelemetryPoint]) -> None:
                    await publish_points(self._redis, site_id=target.site_id, points=points)
                    updates = {
                        name_by_id[p.id]: p.v
                        for p in points
                        if p.id in name_by_id and p.v is not None and p.q == "good"
                    }
                    await record_module_health(
                        self._redis,
                        target.site_id,
                        target.module_id,
                        int(time.time()),
                        len(updates),
                        target.configuration_version,
                    )
                    if updates:
                        self._metrics.update_module(target.module_number, updates)
                    await self._evaluate_site_rules(target)

                await driver.run_push_loop(list(target.tags), _on_push_points, self._stop_event)
                return

            # 轮询型驱动（如 GRM / HTTP）：冷轨（全量归档）与热轨（按需看盘）双轨独立运行，共用同一驱动串行锁
            wake_event = asyncio.Event()
            cold_task = asyncio.create_task(
                self._cold_archive_loop(target, driver, source),
                name=f"collector-cold-{target.module_id}",
            )
            hot_task = asyncio.create_task(
                self._hot_ondemand_loop(target, driver, source, wake_event),
                name=f"collector-hot-{target.module_id}",
            )
            wake_task = asyncio.create_task(
                self._listen_demand_wake(target.site_id, wake_event),
                name=f"collector-wake-{target.module_id}",
            )
            try:
                done, pending = await asyncio.wait(
                    [cold_task, hot_task, wake_task],
                    return_when=asyncio.FIRST_EXCEPTION,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            raise exc
            finally:
                for task in (cold_task, hot_task, wake_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(cold_task, hot_task, wake_task, return_exceptions=True)
        finally:
            await driver.close()

    async def _cold_archive_loop(
        self,
        target: ModuleTarget,
        driver: Any,
        source: DataSourceConfig,
    ) -> None:
        """冷轨：无论是否有前端连接，严格按 history_push_interval_seconds 定时全量归档"""
        base_interval = max(5, source.history_push_interval_seconds)
        failures = 0
        while not self._stop_event.is_set():
            ok, _ = await poll_module_once(
                target,
                driver,
                self._redis,
                self._metrics,
            )
            if ok:
                await self._evaluate_site_rules(target)
            failures = 0 if ok else failures + 1
            delay = (
                base_interval
                if ok
                else min(base_interval, compute_backoff_seconds(max(5, source.poll_interval_seconds), failures))
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def _listen_demand_wake(self, site_id: int, wake_event: asyncio.Event) -> None:
        """监听 Redis Pub/Sub 唤醒频道，前端订阅点位到达时毫秒级唤醒热轨"""
        channel = demand_wake_channel(site_id)
        while not self._stop_event.is_set():
            pubsub = None
            try:
                pubsub = self._redis.pubsub()
                await pubsub.subscribe(channel)
                while not self._stop_event.is_set():
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg is not None:
                        wake_event.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Demand wake listener error for site %s: %s", site_id, exc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=2.0)
                except TimeoutError:
                    continue
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.unsubscribe(channel)
                        await pubsub.aclose()
                    except Exception:
                        pass

    async def _hot_ondemand_loop(
        self,
        target: ModuleTarget,
        driver: Any,
        source: DataSourceConfig,
        wake_event: asyncio.Event,
    ) -> None:
        """热轨：仅在全览/SCADA 存在活跃点位订阅时按 poll_interval_seconds 精确拉取，无人看盘完全休眠"""
        module_var_ids = {vid for vid, _ in target.variables}
        hot_interval = max(1, source.poll_interval_seconds)
        idle_check_seconds = 5.0
        failures = 0

        while not self._stop_event.is_set():
            demand_ids = await get_active_demand_ids(self._redis, target.site_id)
            target_ids = demand_ids & module_var_ids
            if not target_ids:
                failures = 0
                wake_event.clear()
                wait_stop = asyncio.create_task(self._stop_event.wait())
                wait_wake = asyncio.create_task(wake_event.wait())
                try:
                    await asyncio.wait(
                        [wait_stop, wait_wake],
                        timeout=idle_check_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for t in (wait_stop, wait_wake):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(wait_stop, wait_wake, return_exceptions=True)
                continue

            ok, _ = await poll_module_subset(
                target,
                driver,
                self._redis,
                target_ids,
            )
            failures = 0 if ok else failures + 1
            delay = hot_interval if ok else compute_backoff_seconds(hot_interval, failures)
            wake_event.clear()
            wait_stop = asyncio.create_task(self._stop_event.wait())
            wait_wake = asyncio.create_task(wake_event.wait())
            try:
                await asyncio.wait(
                    [wait_stop, wait_wake],
                    timeout=delay,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (wait_stop, wait_wake):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(wait_stop, wait_wake, return_exceptions=True)

    async def _evaluate_site_rules(self, target: ModuleTarget) -> None:
        try:
            rules = await _load_site_rules(target.site_id)
            raw_latest = await self._redis.hgetall(f"scada:latest:{target.site_id}")
            live_by_var_id: dict[int, float] = {}
            for vid_str, payload_str in raw_latest.items():
                try:
                    parsed = json.loads(payload_str)
                    if parsed.get("q") == "good" and parsed.get("v") is not None:
                        live_by_var_id[int(vid_str)] = float(parsed["v"])
                except Exception:
                    continue
            transitions = self._evaluator.evaluate(
                site_id=target.site_id,
                rules=rules,
                live_by_var_id=live_by_var_id,
                now_ts=time.time(),
            )
            if transitions:
                await dispatch_alert_transitions(
                    settings.internal_api_url,
                    transitions,
                    webhook_secret=settings.alert_webhook_secret,
                )
        except Exception as exc:
            logger.warning("Rule evaluation failed for site %s: %s", target.site_id, exc)

    async def _supervise_module(self, target: ModuleTarget) -> None:
        while not self._stop_event.is_set():
            try:
                await self._module_loop(target)
            except Exception:
                logger.exception("Collector task failed for module %s", target.module_id)
            else:
                if self._stop_event.is_set():
                    return
                logger.warning("Collector task exited for module %s", target.module_id)

            if not self._stop_event.is_set():
                # A broken driver or dependency must not cause a tight restart loop.
                await asyncio.sleep(self._base_interval)

    async def _reconcile_once(self) -> None:
        targets = await self.load_targets_from_db()
        desired = {t.module_id: t for t in targets}

        # 停止已删除/已停用或配置发生变化的模块协程
        for mid in list(self._tasks.keys()):
            old_target, task = self._tasks[mid]
            new_target = desired.get(mid)
            if new_target is None or new_target != old_target:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self._tasks.pop(mid, None)
                logger.info("Collector hot-stopped module %s (%s)", mid, old_target.module_number)

        # 启动新增或已重建的模块协程
        for mid, target in desired.items():
            if mid not in self._tasks:
                task = asyncio.create_task(self._supervise_module(target))
                self._tasks[mid] = (target, task)
                logger.info(
                    "Collector hot-started module %s (%s, %d vars)",
                    mid,
                    target.module_number,
                    len(target.variables),
                )

    async def _reconcile_loop(self, interval_seconds: int = 30) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_seconds)
                break
            except TimeoutError:
                try:
                    await self._reconcile_once()
                except Exception as exc:
                    logger.warning("Collector config reconcile failed: %s", exc)

    async def start(self) -> None:
        await self._reconcile_once()
        self._reconcile_task = asyncio.create_task(self._reconcile_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        tasks_to_cancel: list[asyncio.Task[None]] = [t for _, t in self._tasks.values()]
        if self._reconcile_task is not None:
            tasks_to_cancel.append(self._reconcile_task)
            self._reconcile_task = None
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        self._tasks.clear()


metrics_registry = MetricsRegistry()


@asynccontextmanager
async def collector_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    collector = SingleProcessCollector(
        redis=get_redis_client(),
        metrics=metrics_registry,
        base_interval_seconds=settings.grm_poll_interval_seconds,
    )
    await collector.start()
    try:
        yield
    finally:
        await collector.stop()


metrics_app = FastAPI(
    title="Hetu SCADA Collector Metrics", version=settings.app_version, lifespan=collector_lifespan
)


@metrics_app.get("/metrics")
async def get_metrics() -> Response:
    return Response(
        content=metrics_registry.render_prometheus_text(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@metrics_app.get("/health")
async def get_health() -> dict[str, str]:
    return {"status": "ok"}


if __name__ == "__main__":
    bind_host = os.getenv("COLLECTOR_METRICS_HOST", "0.0.0.0")
    bind_port = int(os.getenv("COLLECTOR_METRICS_PORT", "9108"))
    uvicorn.run(metrics_app, host=bind_host, port=bind_port)
