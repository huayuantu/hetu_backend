from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.domains.analytics.router import AnalyticsQueryIn, query_analytics_range
from app.domains.ledger.router import (
    LedgerBatchUpsertIn,
    LedgerCellUpsertIn,
    batch_upsert_ledger,
    get_ledger_sheet,
    init_default_ledger_columns,
    list_ledger_audits,
)
from app.models.base import Base
from app.models.existing import ScadaSite, SysUser


class _DummyProm:
    async def query_range(
        self, query: str, start: int, end: int, step: int
    ) -> list[dict[str, Any]]:
        _ = (query, start, end, step)
        raise AssertionError("Manual local variable should not query Prometheus")


@pytest.mark.asyncio
async def test_ledger_upsert_history_lock_audit_and_analytics() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as db:
        user = SysUser(
            id=1,
            username="admin",
            password="x",
            nickname="管理员",
            status=1,
        )
        site = ScadaSite(id=10, name="测试站点", status=1)
        db.add_all([user, site])
        await db.commit()

        # 1. 初始化默认台账列
        cols = await init_default_ledger_columns(site_id=10, _admin=user, db=db)
        assert len(cols) == 9
        elec_col = next(c for c in cols if c.entry_mode == "meter")

        today = date.today()
        old_day = today - timedelta(days=5)
        last_month_day = date(today.year, today.month, 1) - timedelta(days=1)

        # 2. 近 3 天正常录入成功
        res_ok = await batch_upsert_ledger(
            site_id=10,
            payload=LedgerBatchUpsertIn(
                cells=[
                    LedgerCellUpsertIn(
                        variable_id=elec_col.id,
                        entry_date=today,
                        shift="daily",
                        value=12800.0,
                    )
                ]
            ),
            user=user,
            db=db,
        )
        assert res_ok.saved == 1

        # 3. 未来日期直接被 400 硬拦截（即使解锁也不能填未来）
        with pytest.raises(HTTPException) as future_exc:
            await batch_upsert_ledger(
                site_id=10,
                payload=LedgerBatchUpsertIn(
                    cells=[
                        LedgerCellUpsertIn(
                            variable_id=elec_col.id,
                            entry_date=today + timedelta(days=1),
                            shift="daily",
                            value=13000.0,
                        )
                    ],
                    unlock_history=True,
                ),
                user=user,
                db=db,
            )
        assert future_exc.value.status_code == 400

        # 4. 超过 3 天的历史行未解锁时被 403 拦截
        with pytest.raises(HTTPException) as exc_info:
            await batch_upsert_ledger(
                site_id=10,
                payload=LedgerBatchUpsertIn(
                    cells=[
                        LedgerCellUpsertIn(
                            variable_id=elec_col.id,
                            entry_date=old_day,
                            shift="daily",
                            value=12000.0,
                        )
                    ],
                    unlock_history=False,
                ),
                user=user,
                db=db,
            )
        assert exc_info.value.status_code == 403

        # 4. 解锁后录入上月末基准底数 + 历史修订，写入留痕审计
        res_unlock = await batch_upsert_ledger(
            site_id=10,
            payload=LedgerBatchUpsertIn(
                cells=[
                    LedgerCellUpsertIn(
                        variable_id=elec_col.id,
                        entry_date=last_month_day,
                        shift="daily",
                        value=12100.0,
                    ),
                    LedgerCellUpsertIn(
                        variable_id=elec_col.id,
                        entry_date=old_day,
                        shift="daily",
                        value=12500.0,
                    ),
                ],
                unlock_history=True,
                reason="补录上月底数与历史更正",
            ),
            user=user,
            db=db,
        )
        assert res_unlock.saved == 2
        assert res_unlock.audited == 2

        # 5. 查询当月台账：返回上月基准底数与当月单元格
        sheet = await get_ledger_sheet(
            site_id=10,
            _user=user,
            db=db,
            month=today.strftime("%Y-%m"),
            shift_mode="daily",
        )
        assert sheet.prev_meter_values.get(str(elec_col.id)) == pytest.approx(12100.0)
        assert any(e.entry_date == today.isoformat() and e.value == 12800.0 for e in sheet.entries)

        audits = await list_ledger_audits(site_id=10, _user=user, db=db, limit=20)
        assert len(audits) == 2
        assert audits[0].reason == "补录上月底数与历史更正"

        # 6. 数据分析统一查询自动走 PostgreSQL 而不查 Prometheus
        start_ts = int(
            datetime(today.year, today.month, 1, 0, 0, tzinfo=UTC).timestamp() - 86400 * 10
        )
        end_ts = int(datetime.now(UTC).timestamp() + 86400)
        series = await query_analytics_range(
            site_id=10,
            payload=AnalyticsQueryIn(
                variable_ids=[elec_col.id],
                start_time=start_ts,
                end_time=end_ts,
                step=3600,
            ),
            _user=user,
            db=db,
            prom=_DummyProm(),
        )
        assert len(series) == 1
        assert series[0].summary.sample_count >= 2
        assert series[0].summary.latest == pytest.approx(12800.0)

    await engine.dispose()
