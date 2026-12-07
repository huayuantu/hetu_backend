"""V1 -> V2 SCADA 配置与用户骨架精确迁移工具（支持同实例双逻辑库 hetu -> hetu_v2）

用法示例：
  # 1. 先预演校验（零写入）
  uv run python scripts/migrate_from_v1.py \
      --v1-dsn postgresql+asyncpg://hetu:hetu@localhost:5432/hetu \
      --v2-dsn postgresql+asyncpg://hetu:hetu@localhost:5432/hetu_v2 \
      --dry-run

  # 2. 正式执行迁移并统一重置初始密码
  uv run python scripts/migrate_from_v1.py \
      --v1-dsn postgresql+asyncpg://hetu:hetu@localhost:5432/hetu \
      --v2-dsn postgresql+asyncpg://hetu:hetu@localhost:5432/hetu_v2 \
      --default-password 'HetuV2#ChangeMe2026'
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

_V2_ROOT = str(Path(__file__).resolve().parents[1])
if _V2_ROOT not in sys.path:
    sys.path.insert(0, _V2_ROOT)

from app.core.security import hash_password  # noqa: E402
from app.db.bootstrap import ensure_v2_schema  # noqa: E402

ADMIN_ROLE_CODES = frozenset({"ADMIN", "SUPER_ADMIN", "WRITE"})

CORE_SCADA_TABLES: tuple[str, ...] = (
    "scada_site",
    "scada_module",
    "scada_variable",
    "scada_graph",
    "scada_rule",
    "scada_sitevideosource",
)


@dataclass
class MigrationReport:
    dry_run: bool
    table_counts: dict[str, int] = field(default_factory=dict)
    migrated_users: int = 0
    admin_usernames: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def normalize_async_dsn(raw_dsn: str) -> str:
    dsn = raw_dsn.strip()
    if dsn.startswith("postgres://"):
        return dsn.replace("postgres://", "postgresql+asyncpg://", 1)
    if dsn.startswith("postgresql://"):
        return dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    return dsn


async def _table_exists(conn: AsyncConnection, table_name: str) -> bool:
    dialect = conn.dialect.name
    if dialect == "sqlite":
        row = (
            await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"),
                {"t": table_name},
            )
        ).first()
        return row is not None
    row = (
        await conn.execute(
            text("SELECT to_regclass(:t)"),
            {"t": f"public.{table_name}"},
        )
    ).first()
    return row is not None and row[0] is not None


async def _fetch_rows(
    conn: AsyncConnection, table_name: str, columns: tuple[str, ...]
) -> list[dict[str, Any]]:
    col_sql = ", ".join(f'"{c}"' for c in columns)
    rows = (await conn.execute(text(f'SELECT {col_sql} FROM "{table_name}" ORDER BY id'))).mappings().all()
    return [dict(r) for r in rows]


async def _insert_rows(
    conn: AsyncConnection,
    table_name: str,
    columns: tuple[str, ...],
    rows: list[dict[str, Any]],
) -> None:
    if not rows:
        return
    col_sql = ", ".join(f'"{c}"' for c in columns)
    param_sql = ", ".join(f":{c}" for c in columns)
    stmt = text(f'INSERT INTO "{table_name}" ({col_sql}) VALUES ({param_sql})')
    await conn.execute(stmt, rows)


async def _reset_pg_sequence(conn: AsyncConnection, table_name: str) -> None:
    if conn.dialect.name != "postgresql":
        return
    await conn.execute(
        text(
            f"SELECT setval(pg_get_serial_sequence('{table_name}', 'id'), "
            f"COALESCE((SELECT MAX(id) FROM \"{table_name}\"), 1), "
            f"(SELECT COUNT(*) > 0 FROM \"{table_name}\"))"
        )
    )


async def _fetch_v1_admin_user_ids(conn: AsyncConnection) -> set[int]:
    try:
        if not (await _table_exists(conn, "sys_role") and await _table_exists(conn, "sys_user_roles")):
            return set()
        rows = (
            await conn.execute(
                text(
                    "SELECT ur.user_id, r.code FROM sys_user_roles ur "
                    "JOIN sys_role r ON ur.role_id = r.id"
                )
            )
        ).all()
        return {
            int(row[0])
            for row in rows
            if row[1] and str(row[1]).strip().upper() in ADMIN_ROLE_CODES
        }
    except SQLAlchemyError:
        return set()


async def migrate_v1_to_v2(
    v1_engine: AsyncEngine,
    v2_engine: AsyncEngine,
    *,
    default_password: str,
    dry_run: bool = False,
    include_dashboard_cards: bool = True,
    truncate_target: bool = False,
) -> MigrationReport:
    """从 V1 逻辑库只读导出 SCADA 配置与账号骨架，写入 V2 逻辑库并校验"""
    report = MigrationReport(dry_run=dry_run)

    # 1. 从 V1 只读拉取并预校验
    async with v1_engine.connect() as v1_conn:
        sites = await _fetch_rows(
            v1_conn,
            "scada_site",
            ("id", "name", "contact", "mobile", "status", "longitude", "latitude", "create_time", "remark"),
        )
        modules_raw = await _fetch_rows(
            v1_conn,
            "scada_module",
            ("id", "name", "module_number", "module_secret", "module_url", "updated_at", "site_id"),
        )
        variables_raw = await _fetch_rows(
            v1_conn,
            "scada_variable",
            ("id", "name", "type", "group", "rw", "pulse", "local", "details", "module_id"),
        )
        graphs = await _fetch_rows(
            v1_conn,
            "scada_graph",
            ("id", "name", "status", "data", "remark", "order", "site_id"),
        )
        rules = await _fetch_rows(
            v1_conn,
            "scada_rule",
            ("id", "variable_id", "name", "description", "alert_type", "alert_level", "threshold", "state", "weight", "duration"),
        )
        videos = await _fetch_rows(
            v1_conn,
            "scada_sitevideosource",
            ("id", "device_id", "device_type", "channel", "status", "site_id", "source_type"),
        )

        dashboard_cards: list[dict[str, Any]] = []
        if include_dashboard_cards and await _table_exists(v1_conn, "scada_dashboardcard"):
            dashboard_cards = await _fetch_rows(
                v1_conn,
                "scada_dashboardcard",
                (
                    "id",
                    "site_id",
                    "variable_id",
                    "variable_name",
                    "title",
                    "card_type",
                    "config",
                    "position",
                    "layout",
                    "created_at",
                    "updated_at",
                ),
            )

        users_raw = await _fetch_rows(
            v1_conn,
            "sys_user",
            ("id", "username", "nickname", "mobile", "email", "status", "dept_id", "create_time"),
        )
        v1_admin_ids = await _fetch_v1_admin_user_ids(v1_conn)

    # 2. 数据质量预校验
    for m in modules_raw:
        if not str(m.get("module_number") or "").strip():
            report.errors.append(f"scada_module id={m['id']} 缺少 module_number")
        if not str(m.get("module_secret") or "").strip():
            report.warnings.append(f"scada_module id={m['id']} ({m['name']}) 缺少 module_secret")
        if not str(m.get("module_url") or "").strip():
            report.warnings.append(f"scada_module id={m['id']} ({m['name']}) 缺少 module_url")

    for g in graphs:
        raw_json = g.get("data") or "{}"
        try:
            json.loads(raw_json)
        except (TypeError, ValueError):
            report.errors.append(f"scada_graph id={g['id']} ({g['name']}) 的 data 不是合法 JSON")

    report.table_counts = {
        "scada_site": len(sites),
        "scada_module": len(modules_raw),
        "scada_variable": len(variables_raw),
        "scada_graph": len(graphs),
        "scada_rule": len(rules),
        "scada_sitevideosource": len(videos),
        "scada_dashboardcard": len(dashboard_cards),
    }
    report.migrated_users = len(users_raw)

    admin_ids: set[int] = set()
    for u in users_raw:
        uid = int(u["id"])
        uname = str(u["username"])
        if uname.lower() == "admin" or uid in v1_admin_ids:
            admin_ids.add(uid)
            report.admin_usernames.append(uname)

    if report.errors:
        raise ValueError("迁移预校验失败:\n- " + "\n- ".join(report.errors))

    if dry_run:
        return report

    # 3. 补齐 V2 增量列默认值并重置密码为 Argon2
    modules = [
        {
            **m,
            "protocol": "grm",
            "config": json.dumps({}),
            "poll_interval_seconds": 5,
            "history_push_interval_seconds": 60,
            "enabled": True,
        }
        for m in modules_raw
    ]
    variables = [
        {
            **v,
            "address": "",
            "meta": json.dumps({}),
        }
        for v in variables_raw
    ]
    serialized_cards = [
        {
            **c,
            "config": json.dumps(c["config"]) if isinstance(c.get("config"), (dict, list)) else (c.get("config") or "{}"),
            "layout": json.dumps(c["layout"]) if isinstance(c.get("layout"), (dict, list)) else c.get("layout"),
        }
        for c in dashboard_cards
    ]

    argon_hash = hash_password(default_password)
    users = [{**u, "password": argon_hash} for u in users_raw]

    # 4. 初始化 V2 Schema 并执行事务写入
    await ensure_v2_schema(v2_engine)

    tables_to_check = [*CORE_SCADA_TABLES, "sys_user"]
    async with v2_engine.begin() as v2_conn:
        if truncate_target:
            for tbl in (
                "sys_user_roles",
                "scada_dashboardcard",
                "scada_sitevideosource",
                "scada_rule",
                "scada_graph",
                "scada_variable",
                "scada_module",
                "scada_site",
                "sys_user",
            ):
                if await _table_exists(v2_conn, tbl):
                    await v2_conn.execute(text(f'DELETE FROM "{tbl}"'))
        else:
            for tbl in tables_to_check:
                count = int((await v2_conn.execute(text(f'SELECT COUNT(*) FROM "{tbl}"'))).scalar_one())
                if count > 0:
                    raise RuntimeError(
                        f"目标 V2 库表 {tbl} 非空（已有 {count} 行），为防覆盖请先确认或显式传入 --truncate-target"
                    )

        await _insert_rows(
            v2_conn,
            "scada_site",
            ("id", "name", "contact", "mobile", "status", "longitude", "latitude", "create_time", "remark"),
            sites,
        )
        await _insert_rows(
            v2_conn,
            "scada_module",
            (
                "id",
                "name",
                "module_number",
                "module_secret",
                "module_url",
                "protocol",
                "config",
                "poll_interval_seconds",
                "history_push_interval_seconds",
                "enabled",
                "updated_at",
                "site_id",
            ),
            modules,
        )
        await _insert_rows(
            v2_conn,
            "scada_variable",
            ("id", "name", "type", "group", "rw", "pulse", "local", "details", "address", "meta", "module_id"),
            variables,
        )
        await _insert_rows(
            v2_conn,
            "scada_graph",
            ("id", "name", "status", "data", "remark", "order", "site_id"),
            graphs,
        )
        await _insert_rows(
            v2_conn,
            "scada_rule",
            ("id", "variable_id", "name", "description", "alert_type", "alert_level", "threshold", "state", "weight", "duration"),
            rules,
        )
        await _insert_rows(
            v2_conn,
            "scada_sitevideosource",
            ("id", "device_id", "device_type", "channel", "status", "site_id", "source_type"),
            videos,
        )
        if serialized_cards:
            await _insert_rows(
                v2_conn,
                "scada_dashboardcard",
                (
                    "id",
                    "site_id",
                    "variable_id",
                    "variable_name",
                    "title",
                    "card_type",
                    "config",
                    "position",
                    "layout",
                    "created_at",
                    "updated_at",
                ),
                serialized_cards,
            )

        await _insert_rows(
            v2_conn,
            "sys_user",
            ("id", "username", "password", "nickname", "mobile", "email", "status", "dept_id", "create_time"),
            users,
        )

        # 绑定管理员角色
        admin_role_id = (
            await v2_conn.execute(text("SELECT id FROM sys_role WHERE UPPER(code) = 'ADMIN' LIMIT 1"))
        ).scalar_one_or_none()
        if admin_role_id is not None and admin_ids:
            await v2_conn.execute(
                text("INSERT INTO sys_user_roles (user_id, role_id) VALUES (:uid, :rid)"),
                [{"uid": uid, "rid": int(admin_role_id)} for uid in sorted(admin_ids)],
            )

        # 重置 PostgreSQL 自增序列
        for tbl in (*CORE_SCADA_TABLES, "scada_dashboardcard", "sys_user"):
            await _reset_pg_sequence(v2_conn, tbl)

    return report


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hetu SCADA V1 -> V2 SCADA 配置与账号迁移工具")
    parser.add_argument("--v1-dsn", required=True, help="V1 源数据库连接串（只读）")
    parser.add_argument("--v2-dsn", required=True, help="V2 目标逻辑库连接串（如 hetu_v2）")
    parser.add_argument(
        "--default-password",
        default="",
        help="迁移后所有账号统一重置的初始密码（留空则自动生成强随机密码并打印）",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅做连接与数据完整性预演，不写入 V2 库")
    parser.add_argument(
        "--skip-dashboard-cards",
        action="store_true",
        help="跳过 scada_dashboardcard 表迁移",
    )
    parser.add_argument(
        "--truncate-target",
        action="store_true",
        help="若目标表非空则先清空再导入（谨慎使用）",
    )
    return parser.parse_args()


async def _main() -> None:
    args = _parse_args()
    password = args.default_password.strip() or f"HetuV2#{secrets.token_urlsafe(10)}"
    generated = not bool(args.default_password.strip())

    v1_engine = create_async_engine(normalize_async_dsn(args.v1_dsn))
    v2_engine = create_async_engine(normalize_async_dsn(args.v2_dsn))
    try:
        report = await migrate_v1_to_v2(
            v1_engine,
            v2_engine,
            default_password=password,
            dry_run=args.dry_run,
            include_dashboard_cards=not args.skip_dashboard_cards,
            truncate_target=args.truncate_target,
        )
    finally:
        await v1_engine.dispose()
        await v2_engine.dispose()

    mode_label = "DRY-RUN 预演完成（未写入目标库）" if report.dry_run else "迁移完成"
    print(f"=== Hetu SCADA V1 -> V2 {mode_label} ===")
    for tbl, cnt in report.table_counts.items():
        print(f"  - {tbl}: {cnt} 行")
    print(f"  - sys_user: {report.migrated_users} 个账号 (管理员: {', '.join(report.admin_usernames) or '无'})")
    if not report.dry_run and generated:
        print(f"  - 已自动生成统一初始密码（请妥善保存并通知用户改密）: {password}")
    if report.warnings:
        print("警告:")
        for w in report.warnings:
            print(f"  ! {w}")


if __name__ == "__main__":
    asyncio.run(_main())
