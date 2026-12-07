import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.security import verify_and_upgrade_password
from scripts.migrate_from_v1 import migrate_v1_to_v2

_V1_DDL_STATEMENTS = (
    """
    CREATE TABLE sys_user (
        id INTEGER PRIMARY KEY,
        username VARCHAR(255) NOT NULL UNIQUE,
        password VARCHAR(255) NOT NULL,
        nickname VARCHAR(255) DEFAULT '',
        mobile VARCHAR(20),
        email VARCHAR(254),
        status INTEGER DEFAULT 1,
        dept_id INTEGER DEFAULT 1,
        create_time DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE sys_role (
        id INTEGER PRIMARY KEY,
        code VARCHAR(64) NOT NULL,
        name VARCHAR(128) DEFAULT '',
        status INTEGER DEFAULT 1
    )
    """,
    """
    CREATE TABLE sys_user_roles (
        user_id INTEGER NOT NULL,
        role_id INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE scada_site (
        id INTEGER PRIMARY KEY,
        name VARCHAR(255) NOT NULL UNIQUE,
        contact VARCHAR(255) DEFAULT '',
        mobile VARCHAR(255) DEFAULT '',
        status INTEGER DEFAULT 1,
        longitude FLOAT DEFAULT 114.3,
        latitude FLOAT DEFAULT 30.5,
        create_time DATETIME DEFAULT CURRENT_TIMESTAMP,
        remark VARCHAR(255)
    )
    """,
    """
    CREATE TABLE scada_module (
        id INTEGER PRIMARY KEY,
        name VARCHAR(255) NOT NULL UNIQUE,
        module_number VARCHAR(255) NOT NULL UNIQUE,
        module_secret VARCHAR(255) NOT NULL,
        module_url VARCHAR(255) NOT NULL,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        site_id INTEGER
    )
    """,
    """
    CREATE TABLE scada_variable (
        id INTEGER PRIMARY KEY,
        name VARCHAR(255) NOT NULL,
        type VARCHAR(255) NOT NULL,
        "group" VARCHAR(255) DEFAULT '',
        rw BOOLEAN DEFAULT 0,
        pulse BOOLEAN DEFAULT 0,
        local BOOLEAN DEFAULT 0,
        details VARCHAR(255) DEFAULT '',
        module_id INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE scada_graph (
        id INTEGER PRIMARY KEY,
        name VARCHAR(255) NOT NULL UNIQUE,
        status INTEGER DEFAULT 1,
        data TEXT DEFAULT '{}',
        remark VARCHAR(255),
        "order" INTEGER DEFAULT 1,
        site_id INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE scada_rule (
        id INTEGER PRIMARY KEY,
        variable_id INTEGER NOT NULL,
        name VARCHAR(255) NOT NULL,
        description TEXT DEFAULT '',
        alert_type VARCHAR(255) DEFAULT 'gt',
        alert_level VARCHAR(255) DEFAULT 'warning',
        threshold FLOAT DEFAULT 0.0,
        state INTEGER DEFAULT 1,
        weight FLOAT DEFAULT 1.0,
        duration VARCHAR(20) DEFAULT '0s'
    )
    """,
    """
    CREATE TABLE scada_sitevideosource (
        id INTEGER PRIMARY KEY,
        device_id VARCHAR(255) NOT NULL,
        device_type VARCHAR(255) DEFAULT '',
        channel VARCHAR(255) DEFAULT '1',
        status INTEGER DEFAULT 1,
        site_id INTEGER NOT NULL,
        source_type VARCHAR(100) DEFAULT 'YS'
    )
    """,
)


async def _seed_v1_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        for ddl in _V1_DDL_STATEMENTS:
            await conn.execute(text(ddl))

        await conn.execute(
            text(
                "INSERT INTO sys_role (id, code, name, status) VALUES "
                "(1, 'ADMIN', '管理员', 1), (2, 'USER', '普通用户', 1)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO sys_user (id, username, password, nickname, status, dept_id) VALUES "
                "(1, 'admin', 'pbkdf2_sha256$oldhash', '超级管理员', 1, 1), "
                "(2, 'ops_lead', 'pbkdf2_sha256$oldhash', '运维主管', 1, 1), "
                "(3, 'viewer', 'pbkdf2_sha256$oldhash', '值班员', 1, 1)"
            )
        )
        await conn.execute(
            text("INSERT INTO sys_user_roles (user_id, role_id) VALUES (1, 1), (2, 1), (3, 2)")
        )
        await conn.execute(
            text(
                "INSERT INTO scada_site (id, name, contact, mobile, status) "
                "VALUES (10, '一厂处理站', '张工', '13800000001', 1)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO scada_module (id, name, module_number, module_secret, module_url, site_id) "
                "VALUES (20, '主控PLC', 'GRM10001', 'sec-123', 'http://yun.example.com', 10)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO scada_variable (id, name, type, \"group\", rw, pulse, local, details, module_id) "
                "VALUES (30, 'DO_1', 'float', '生化池', 0, 0, 0, '溶解氧', 20)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO scada_graph (id, name, status, data, \"order\", site_id) "
                "VALUES (40, '主工艺图', 1, '{\"objects\": []}', 1, 10)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO scada_rule (id, variable_id, name, alert_type, alert_level, threshold) "
                "VALUES (50, '30', '溶氧过低', 'lt', 'critical', 1.5)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO scada_sitevideosource (id, device_id, channel, site_id, source_type) "
                "VALUES (60, 'CAM001', '1', 10, 'YS')"
            )
        )


@pytest.mark.asyncio
async def test_migrate_from_v1_dry_run_and_full_execution() -> None:
    v1_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    v2_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        await _seed_v1_db(v1_engine)

        # 1. dry-run 不写入任何表
        dry_report = await migrate_v1_to_v2(
            v1_engine,
            v2_engine,
            default_password="TempPassword#2026",
            dry_run=True,
        )
        assert dry_report.dry_run is True
        assert dry_report.table_counts["scada_site"] == 1
        assert dry_report.table_counts["scada_module"] == 1
        assert dry_report.table_counts["scada_variable"] == 1
        assert dry_report.migrated_users == 3
        assert set(dry_report.admin_usernames) == {"admin", "ops_lead"}

        # 2. 正式迁移
        report = await migrate_v1_to_v2(
            v1_engine,
            v2_engine,
            default_password="TempPassword#2026",
            dry_run=False,
        )
        assert report.dry_run is False
        assert report.table_counts["scada_graph"] == 1

        async with v2_engine.connect() as conn:
            # 校验 V2 默认列被正确填充且主键 ID 保持一致
            mod = (
                await conn.execute(
                    text("SELECT id, protocol, poll_interval_seconds, enabled FROM scada_module")
                )
            ).one()
            assert mod[0] == 20
            assert mod[1] == "grm"
            assert mod[2] == 5
            assert bool(mod[3]) is True

            # 校验密码统一重置为 Argon2
            pw = (
                await conn.execute(text("SELECT password FROM sys_user WHERE username = 'viewer'"))
            ).scalar_one()
            assert str(pw).startswith("$argon2")
            ok, _ = verify_and_upgrade_password("TempPassword#2026", str(pw))
            assert ok is True

            # 校验 ADMIN 角色精准保留
            admin_uids = {
                int(r[0])
                for r in (
                    await conn.execute(
                        text(
                            "SELECT ur.user_id FROM sys_user_roles ur "
                            "JOIN sys_role r ON r.id = ur.role_id WHERE r.code = 'ADMIN'"
                        )
                    )
                ).all()
            }
            assert admin_uids == {1, 2}

        # 3. 重复迁移默认拒绝覆盖非空目标库
        with pytest.raises(RuntimeError, match="非空"):
            await migrate_v1_to_v2(
                v1_engine,
                v2_engine,
                default_password="TempPassword#2026",
                dry_run=False,
            )
    finally:
        await v1_engine.dispose()
        await v2_engine.dispose()
