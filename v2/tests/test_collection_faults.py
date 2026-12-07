from typing import Any

import httpx
import pytest

from app.collector.faults import (
    CollectionFault,
    classify_collection_error,
    register_protocol_classifier,
)
from app.collector.grm_client import GrmError, GrmReadItem
from app.collector.health import module_health_key, summarize_module_health
from app.collector.runner import MetricsRegistry, ModuleTarget, poll_module_once


class _FailingReader:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def read_batch(self, _names: list[str]) -> list[GrmReadItem]:
        raise self._exc


class _PartialReader:
    async def read_batch(self, _names: list[str]) -> list[GrmReadItem]:
        return [
            GrmReadItem(name="P1", value=12.5, error_code=0),
            GrmReadItem(name="P2", value=None, error_code=4),
        ]


class _HealthyReader:
    async def read_batch(self, _names: list[str]) -> list[GrmReadItem]:
        return [
            GrmReadItem(name="P1", value=12.5, error_code=0),
            GrmReadItem(name="P2", value=6.8, error_code=0),
        ]


def test_classify_grm_and_generic_errors() -> None:
    offline = classify_collection_error("grm", GrmError(9, "该设备没有登录信息"))
    assert offline.category == "device_offline"
    assert offline.protocol_code == "GRM:9"

    auth = classify_collection_error("grm", GrmError(2, "密码错误"))
    assert auth.category == "auth_failed"
    assert auth.protocol_code == "GRM:2"

    timeout = classify_collection_error("modbus_tcp", httpx.ReadTimeout("read timed out"))
    assert timeout.category == "timeout"

    net = classify_collection_error("opcua", ConnectionRefusedError("connection refused"))
    assert net.category == "network"

    cfg = classify_collection_error("http_json", ValueError("missing endpoint url"))
    assert cfg.category == "config_error"


def test_extensible_protocol_classifier_registration() -> None:
    class _FakeModbusError(Exception):
        pass

    def _modbus_classifier(exc: Exception) -> CollectionFault | None:
        if isinstance(exc, _FakeModbusError):
            return CollectionFault(
                category="protocol_error",
                summary="Modbus 寄存器地址非法",
                suggestion="请检查从站寄存器起始地址",
                detail=str(exc),
                protocol_code="MODBUS:0x02",
            )
        return None

    register_protocol_classifier("modbus_test", _modbus_classifier)
    fault = classify_collection_error("modbus_test", _FakeModbusError("illegal data address"))
    assert fault.category == "protocol_error"
    assert fault.protocol_code == "MODBUS:0x02"


@pytest.mark.asyncio
async def test_poll_records_fault_increments_and_clears_on_recovery(fake_redis: Any) -> None:
    target = ModuleTarget(
        site_id=1,
        module_id=10,
        module_number="54513650108",
        module_secret="sec",
        module_url="http://grm.example",
        variables=((101, "P1"), (102, "P2")),
        protocol="grm",
        configuration_version="v1",
    )
    metrics = MetricsRegistry()

    # 1. 连续两次离线失败，计数递增为 2
    ok1, _ = await poll_module_once(
        target, _FailingReader(GrmError(9, "设备离线")), fake_redis, metrics, now_ts=1000
    )
    ok2, _ = await poll_module_once(
        target, _FailingReader(GrmError(9, "设备离线")), fake_redis, metrics, now_ts=1005
    )
    assert ok1 is False and ok2 is False

    report = await fake_redis.hgetall(module_health_key(1, 10))
    summary = summarize_module_health(
        module_id=10,
        name="主控PLC",
        protocol="grm",
        enabled=True,
        point_count=2,
        interval_seconds=5,
        report=report,
        now=1006,
        configuration_version="v1",
    )
    assert summary.status == "failed"
    assert summary.last_error is not None
    assert summary.last_error.category == "device_offline"
    assert summary.last_error.consecutive_failures == 2
    assert summary.last_error.protocol_code == "GRM:9"

    # 2. 部分点位恢复 -> degraded + partial_failure
    ok3, _ = await poll_module_once(target, _PartialReader(), fake_redis, metrics, now_ts=1010)
    assert ok3 is True
    report_partial = await fake_redis.hgetall(module_health_key(1, 10))
    summary_partial = summarize_module_health(
        module_id=10,
        name="主控PLC",
        protocol="grm",
        enabled=True,
        point_count=2,
        interval_seconds=5,
        report=report_partial,
        now=1011,
        configuration_version="v1",
    )
    assert summary_partial.status == "degraded"
    assert summary_partial.last_error is not None
    assert summary_partial.last_error.category == "partial_failure"
    assert "P2" in (summary_partial.last_error.detail or "")

    # 3. 全部恢复健康 -> last_error 自动清空
    ok4, _ = await poll_module_once(target, _HealthyReader(), fake_redis, metrics, now_ts=1015)
    assert ok4 is True
    report_ok = await fake_redis.hgetall(module_health_key(1, 10))
    summary_ok = summarize_module_health(
        module_id=10,
        name="主控PLC",
        protocol="grm",
        enabled=True,
        point_count=2,
        interval_seconds=5,
        report=report_ok,
        now=1016,
        configuration_version="v1",
    )
    assert summary_ok.status == "healthy"
    assert summary_ok.last_error is None
