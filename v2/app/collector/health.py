import logging
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger(__name__)

ModuleHealthState = Literal[
    "healthy", "degraded", "failed", "stale", "waiting", "disabled", "unconfigured"
]
SiteHealthState = Literal["healthy", "degraded", "failed", "waiting", "unconfigured"]


class ModuleHealthOut(BaseModel):
    id: int
    name: str
    protocol: str
    status: ModuleHealthState
    point_count: int
    valid_points: int | None = None
    last_report_at: int | None = None
    last_success_at: int | None = None


class SiteHealthOut(BaseModel):
    status: SiteHealthState
    healthy_modules: int
    monitored_modules: int
    modules: list[ModuleHealthOut]


def module_health_key(site_id: int, module_id: int) -> str:
    return f"scada:collection:health:{site_id}:{module_id}"


def module_configuration_version(updated_at: datetime) -> str:
    aware = updated_at if updated_at.tzinfo is not None else updated_at.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


async def record_module_health(
    redis: Any,
    site_id: int,
    module_id: int,
    timestamp: int,
    valid: int,
    configuration_version: str = "",
) -> None:
    mapping = {
        "last_report_at": timestamp,
        "valid_points": valid,
        "configuration_version": configuration_version,
    }
    if valid > 0:
        mapping["last_success_at"] = timestamp
    try:
        await redis.hset(module_health_key(site_id, module_id), mapping=mapping)
    except RedisError:
        logger.warning("Unable to record collection health for module %s", module_id, exc_info=True)


def summarize_module_health(
    *,
    module_id: int,
    name: str,
    protocol: str,
    enabled: bool,
    point_count: int,
    interval_seconds: int,
    report: dict[str, str],
    now: int,
    configuration_version: str,
) -> ModuleHealthOut:
    last_report = int(report["last_report_at"]) if "last_report_at" in report else None
    last_success = int(report["last_success_at"]) if "last_success_at" in report else None
    valid = int(report["valid_points"]) if "valid_points" in report else None
    push = protocol == "mqtt"
    freshness_seconds = max(
        60 if push else settings.grm_stale_threshold_seconds, interval_seconds * 3
    )

    state: ModuleHealthState
    if not enabled:
        state = "disabled"
    elif point_count == 0:
        state = "unconfigured"
    elif (
        last_report is None
        or valid is None
        or report.get("configuration_version") != configuration_version
    ):
        state = "waiting"
    elif now - last_report > freshness_seconds:
        state = "waiting" if push else "stale"
    elif valid == 0:
        state = "failed"
    elif not push and valid < point_count:
        state = "degraded"
    else:
        state = "healthy"

    return ModuleHealthOut(
        id=module_id,
        name=name,
        protocol=protocol,
        status=state,
        point_count=point_count,
        valid_points=valid,
        last_report_at=last_report,
        last_success_at=last_success,
    )


def summarize_site_health(modules: list[ModuleHealthOut]) -> SiteHealthOut:
    monitored = [m for m in modules if m.status not in ("disabled", "unconfigured")]
    healthy = sum(m.status == "healthy" for m in monitored)
    if not monitored:
        state: SiteHealthState = "unconfigured"
    elif healthy == len(monitored):
        state = "healthy"
    elif healthy or any(m.status == "degraded" for m in monitored):
        state = "degraded"
    elif any(m.status in ("failed", "stale") for m in monitored):
        state = "failed"
    else:
        state = "waiting"
    return SiteHealthOut(
        status=state,
        healthy_modules=healthy,
        monitored_modules=len(monitored),
        modules=modules,
    )
