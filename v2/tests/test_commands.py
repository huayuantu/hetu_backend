import asyncio
import json
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.collector.grm_client import GrmReadItem
from app.domains.realtime.commands import PULSE_PENDING_PREFIX, CommandService
from app.domains.realtime.hub import read_snapshot
from app.models.existing import ScadaModule, ScadaSite, ScadaVariable


class FakeGrmGateway:
    def __init__(self, fail_write: bool = False) -> None:
        self.writes: list[tuple[str, float]] = []
        self.reads: list[list[str]] = []
        self.fail_write = fail_write

    async def write_single(self, variable_name: str, value: float) -> int:
        self.writes.append((variable_name, value))
        return 500 if self.fail_write else 0

    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        self.reads.append(variable_names)
        last_val = self.writes[-1][1] if self.writes else 0.0
        return [GrmReadItem(name=n, value=last_val, error_code=0) for n in variable_names]


async def _seed_scada(db: AsyncSession) -> tuple[ScadaVariable, ScadaVariable, ScadaVariable]:
    site = ScadaSite(id=1, name="1号养殖污水站", status=1)
    module = ScadaModule(
        id=10,
        name="主站PLC",
        module_number="M010",
        module_secret="sec",
        module_url="http://yunplc.com",
        site_id=1,
    )
    level_var = ScadaVariable(
        id=101, name="BLOWER_FREQ", type="FLOAT", rw=True, pulse=False, module_id=10
    )
    pulse_var = ScadaVariable(
        id=102, name="PUMP_START_BTN", type="BOOL", rw=True, pulse=True, module_id=10
    )
    ro_var = ScadaVariable(
        id=103, name="OUTLET_COD", type="FLOAT", rw=False, pulse=False, module_id=10
    )
    db.add_all([site, module, level_var, pulse_var, ro_var])
    await db.commit()
    return level_var, pulse_var, ro_var


@pytest.mark.asyncio
async def test_level_command_writes_reads_back_and_updates_redis(
    test_db: AsyncSession,
    fake_redis: Any,
) -> None:
    level_var, _, _ = await _seed_scada(test_db)
    gw = FakeGrmGateway()
    svc = CommandService(db=test_db, redis=fake_redis, gateway_factory=lambda _m, _r: gw)

    audit = await svc.execute_command(
        site_id=1, variable_id=level_var.id, target_value=48.5, operator_id=1
    )
    assert audit.status == "CONFIRMED"
    assert audit.actual_value == 48.5
    assert gw.writes == [("BLOWER_FREQ", 48.5)]
    assert gw.reads == [["BLOWER_FREQ"]]

    snap = await read_snapshot(fake_redis, site_id=1, variable_ids=[level_var.id])
    assert snap[0]["v"] == 48.5
    assert snap[0]["q"] == "good"


@pytest.mark.asyncio
async def test_pulse_command_auto_resets_and_rejects_concurrent_duplicate(
    test_db: AsyncSession,
    fake_redis: Any,
) -> None:
    _, pulse_var, _ = await _seed_scada(test_db)
    gw = FakeGrmGateway()
    svc = CommandService(
        db=test_db,
        redis=fake_redis,
        gateway_factory=lambda _m, _r: gw,
        pulse_seconds=0.08,
    )

    task = asyncio.create_task(
        svc.execute_command(site_id=1, variable_id=pulse_var.id, target_value=1.0, operator_id=1)
    )
    await asyncio.sleep(0.02)

    # Concurrent duplicate pulse must be rejected with 409
    with pytest.raises(HTTPException) as exc_info:
        await svc.execute_command(
            site_id=1, variable_id=pulse_var.id, target_value=1.0, operator_id=1
        )
    assert exc_info.value.status_code == 409

    audit = await task
    assert audit.status == "CONFIRMED"
    assert gw.writes == [("PUMP_START_BTN", 1.0), ("PUMP_START_BTN", 0.0)]
    assert await fake_redis.get(f"{PULSE_PENDING_PREFIX}{pulse_var.id}") is None


@pytest.mark.asyncio
async def test_recover_pending_pulses_resets_leftover_coils_on_startup(
    test_db: AsyncSession,
    fake_redis: Any,
) -> None:
    _, pulse_var, _ = await _seed_scada(test_db)
    await fake_redis.set(
        f"{PULSE_PENDING_PREFIX}{pulse_var.id}",
        json.dumps(
            {
                "site_id": 1,
                "module_id": 10,
                "variable_id": pulse_var.id,
                "variable_name": pulse_var.name,
            }
        ),
    )

    gw = FakeGrmGateway()
    svc = CommandService(db=test_db, redis=fake_redis, gateway_factory=lambda _m, _r: gw)
    recovered = await svc.recover_pending_pulses()

    assert recovered == [pulse_var.id]
    assert gw.writes == [("PUMP_START_BTN", 0.0)]
    assert await fake_redis.get(f"{PULSE_PENDING_PREFIX}{pulse_var.id}") is None


@pytest.mark.asyncio
async def test_readonly_variable_rejected_and_write_error_marks_failed(
    test_db: AsyncSession,
    fake_redis: Any,
) -> None:
    level_var, _, ro_var = await _seed_scada(test_db)
    gw = FakeGrmGateway(fail_write=True)
    svc = CommandService(db=test_db, redis=fake_redis, gateway_factory=lambda _m, _r: gw)

    with pytest.raises(HTTPException) as exc_info:
        await svc.execute_command(
            site_id=1, variable_id=ro_var.id, target_value=10.0, operator_id=1
        )
    assert exc_info.value.status_code == 403

    failed = await svc.execute_command(
        site_id=1, variable_id=level_var.id, target_value=30.0, operator_id=1
    )
    assert failed.status == "FAILED"
    assert failed.error_msg is not None
