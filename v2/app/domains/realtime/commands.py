import asyncio
import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.collector.drivers import DataSourceConfig, TagConfig, driver_registry
from app.collector.grm_client import GrmReadItem
from app.domains.realtime.hub import TelemetryPoint, publish_points, realtime_hub
from app.models.existing import ScadaModule, ScadaVariable
from app.models.v2_tables import ScadaCommandAudit

PULSE_PENDING_PREFIX = "scada:pulse:pending:"
PULSE_PENDING_TTL_SECONDS = 60


class GrmGatewayProtocol(Protocol):
    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]: ...
    async def write_single(self, variable_name: str, value: float) -> int: ...


@runtime_checkable
class TagWriter(Protocol):
    async def write_tag(self, tag: TagConfig, value: float) -> int: ...


@runtime_checkable
class TagReader(Protocol):
    async def read_tags(self, tags: list[TagConfig]) -> list[GrmReadItem]: ...


@runtime_checkable
class ClosableGateway(Protocol):
    async def close(self) -> None: ...


def _build_tag_config(variable: ScadaVariable) -> TagConfig:
    return TagConfig(
        variable_id=variable.id,
        name=variable.name,
        address=(variable.address or "").strip() or variable.name,
        rw=bool(variable.rw),
        pulse=bool(variable.pulse),
        meta=dict(variable.meta or {}),
    )


async def _gateway_write(gateway: GrmGatewayProtocol, variable: ScadaVariable, value: float) -> int:
    if isinstance(gateway, TagWriter):
        return int(await gateway.write_tag(_build_tag_config(variable), value))
    return int(await gateway.write_single(variable.name, value))


async def _gateway_read_single(
    gateway: GrmGatewayProtocol, variable: ScadaVariable
) -> list[GrmReadItem]:
    if isinstance(gateway, TagReader):
        return list(await gateway.read_tags([_build_tag_config(variable)]))
    return list(await gateway.read_batch([variable.name]))


async def _gateway_close(gateway: GrmGatewayProtocol) -> None:
    if isinstance(gateway, ClosableGateway):
        await gateway.close()


def build_grm_gateway(module: ScadaModule, redis: Any) -> GrmGatewayProtocol:
    source = DataSourceConfig(
        site_id=module.site_id or 0,
        module_id=module.id,
        name=module.name,
        protocol=driver_registry.infer_protocol(module.module_url, module.protocol),
        module_number=module.module_number,
        module_secret=module.module_secret,
        module_url=module.module_url,
        poll_interval_seconds=int(module.poll_interval_seconds or 5),
        history_push_interval_seconds=int(module.history_push_interval_seconds or 60),
        config=dict(module.config or {}),
    )
    return driver_registry.create(source=source, redis=redis)


class CommandService:
    """Two-way RPC 控制指令闭环服务（支持电平回读确认、脉冲自动归零与崩溃恢复兜底）"""

    def __init__(
        self,
        db: AsyncSession,
        redis: Any,
        gateway_factory: Callable[[ScadaModule, Any], GrmGatewayProtocol] = build_grm_gateway,
        pulse_seconds: float = 2.0,
    ) -> None:
        self._db = db
        self._redis = redis
        self._gateway_factory = gateway_factory
        self._pulse_seconds = pulse_seconds

    @staticmethod
    def _pulse_key(variable_id: int) -> str:
        return f"{PULSE_PENDING_PREFIX}{variable_id}"

    async def execute_command(
        self,
        site_id: int,
        variable_id: int,
        target_value: float,
        operator_id: int,
    ) -> ScadaCommandAudit:
        stmt = (
            select(ScadaVariable, ScadaModule)
            .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
            .where(ScadaVariable.id == variable_id, ScadaModule.site_id == site_id)
        )
        row = (await self._db.execute(stmt)).first()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Variable not found in this site",
            )
        variable, module = row
        if not variable.rw:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Variable is read-only",
            )

        if variable.pulse:
            return await self._execute_pulse(site_id, variable, module, operator_id)
        return await self._execute_level(site_id, variable, module, target_value, operator_id)

    async def _execute_level(
        self,
        site_id: int,
        variable: ScadaVariable,
        module: ScadaModule,
        target_value: float,
        operator_id: int,
    ) -> ScadaCommandAudit:
        command_id = uuid.uuid4().hex
        audit = ScadaCommandAudit(
            command_id=command_id,
            site_id=site_id,
            variable_id=variable.id,
            operator_id=operator_id,
            target_value=target_value,
            status="PENDING",
        )
        self._db.add(audit)
        await self._db.commit()

        gateway: GrmGatewayProtocol = self._gateway_factory(module, self._redis)
        try:
            err = await _gateway_write(gateway, variable, target_value)
            if err != 0:
                raise RuntimeError(f"Protocol write returned error code {err}")

            read_items = await _gateway_read_single(gateway, variable)
            actual = read_items[0].value if read_items else target_value
            now_ts = int(time.time())
            confirmed_pt = TelemetryPoint(id=variable.id, v=actual, ts=now_ts, q="good")
            changed = await publish_points(
                self._redis,
                site_id=site_id,
                points=[confirmed_pt],
            )
            await realtime_hub.broadcast_delta(site_id, changed or [confirmed_pt])

            audit.actual_value = actual
            audit.status = "CONFIRMED"
            audit.finished_at = datetime.now(UTC)
            await self._db.commit()
            await self._db.refresh(audit)

            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "command_status",
                    "commandId": command_id,
                    "siteId": site_id,
                    "variableId": variable.id,
                    "mode": "level",
                    "status": "CONFIRMED",
                    "actualValue": actual,
                },
            )
            return audit
        except PermissionError as exc:
            audit.status = "FAILED"
            audit.error_msg = str(exc)
            audit.finished_at = datetime.now(UTC)
            await self._db.commit()
            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "command_status",
                    "commandId": command_id,
                    "siteId": site_id,
                    "variableId": variable.id,
                    "mode": "level",
                    "status": "FAILED",
                    "error": str(exc),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except Exception as exc:
            audit.status = "FAILED"
            audit.error_msg = str(exc)
            audit.finished_at = datetime.now(UTC)
            await self._db.commit()
            await self._db.refresh(audit)
            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "command_status",
                    "commandId": command_id,
                    "siteId": site_id,
                    "variableId": variable.id,
                    "mode": "level",
                    "status": "FAILED",
                    "error": str(exc),
                },
            )
            return audit
        finally:
            await _gateway_close(gateway)

    async def _execute_pulse(
        self,
        site_id: int,
        variable: ScadaVariable,
        module: ScadaModule,
        operator_id: int,
    ) -> ScadaCommandAudit:
        pulse_key = self._pulse_key(variable.id)
        pending_payload = json.dumps(
            {
                "site_id": site_id,
                "module_id": module.id,
                "variable_id": variable.id,
                "variable_name": variable.name,
            }
        )
        acquired = await self._redis.set(
            pulse_key, pending_payload, nx=True, ex=PULSE_PENDING_TTL_SECONDS
        )
        if not acquired:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Pulse command already in progress for this variable",
            )

        command_id = uuid.uuid4().hex
        audit = ScadaCommandAudit(
            command_id=command_id,
            site_id=site_id,
            variable_id=variable.id,
            operator_id=operator_id,
            target_value=1.0,
            status="PULSING",
        )
        self._db.add(audit)
        await self._db.commit()

        await realtime_hub.broadcast_event(
            site_id,
            {
                "type": "command_status",
                "commandId": command_id,
                "siteId": site_id,
                "variableId": variable.id,
                "mode": "pulse",
                "status": "PULSING",
            },
        )

        gateway: GrmGatewayProtocol = self._gateway_factory(module, self._redis)
        try:
            err_on = await _gateway_write(gateway, variable, 1.0)
            if err_on != 0:
                raise RuntimeError(f"Protocol pulse set(1) failed with code {err_on}")

            await asyncio.sleep(self._pulse_seconds)

            err_off = await _gateway_write(gateway, variable, 0.0)
            if err_off != 0:
                raise RuntimeError(f"Protocol pulse reset(0) failed with code {err_off}")

            audit.actual_value = 0.0
            audit.status = "CONFIRMED"
            audit.finished_at = datetime.now(UTC)
            await self._db.commit()
            await self._db.refresh(audit)

            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "command_status",
                    "commandId": command_id,
                    "siteId": site_id,
                    "variableId": variable.id,
                    "mode": "pulse",
                    "status": "CONFIRMED",
                    "actualValue": 0.0,
                },
            )
            return audit
        except PermissionError as exc:
            audit.status = "FAILED"
            audit.error_msg = str(exc)
            audit.finished_at = datetime.now(UTC)
            await self._db.commit()
            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "command_status",
                    "commandId": command_id,
                    "siteId": site_id,
                    "variableId": variable.id,
                    "mode": "pulse",
                    "status": "FAILED",
                    "error": str(exc),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except Exception as exc:
            audit.status = "FAILED"
            audit.error_msg = str(exc)
            audit.finished_at = datetime.now(UTC)
            await self._db.commit()
            await self._db.refresh(audit)
            await realtime_hub.broadcast_event(
                site_id,
                {
                    "type": "command_status",
                    "commandId": command_id,
                    "siteId": site_id,
                    "variableId": variable.id,
                    "mode": "pulse",
                    "status": "FAILED",
                    "error": str(exc),
                },
            )
            return audit
        finally:
            await _gateway_close(gateway)
            await self._redis.delete(pulse_key)

    async def recover_pending_pulses(self) -> list[int]:
        """服务启动崩溃兜底：扫描 Redis 残留的未归零脉冲点位并补发 0"""
        recovered_ids: list[int] = []
        keys = await self._redis.keys(f"{PULSE_PENDING_PREFIX}*")
        for key in keys:
            raw = await self._redis.get(key)
            if not raw:
                continue
            info = json.loads(raw)
            module_res = await self._db.execute(
                select(ScadaModule).where(ScadaModule.id == int(info["module_id"]))
            )
            module = module_res.scalar_one_or_none()
            if module is None:
                await self._redis.delete(key)
                continue
            var_res = await self._db.execute(
                select(ScadaVariable).where(ScadaVariable.id == int(info["variable_id"]))
            )
            variable = var_res.scalar_one_or_none()
            gateway: GrmGatewayProtocol = self._gateway_factory(module, self._redis)
            try:
                if variable is not None:
                    await _gateway_write(gateway, variable, 0.0)
                else:
                    await gateway.write_single(str(info["variable_name"]), 0.0)
            finally:
                await _gateway_close(gateway)
            await self._redis.delete(key)
            recovered_ids.append(int(info["variable_id"]))
        return recovered_ids
