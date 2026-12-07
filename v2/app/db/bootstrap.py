"""V2 数据库完整表结构幂等引导模块（支持新建逻辑库 hetu_v2 一键初始化）"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# 导入全部 ORM 模型以注册到 Base.metadata
from app.models import existing as _existing_models  # noqa: F401
from app.models import v2_tables as _v2_models  # noqa: F401
from app.models.base import Base

_CREATE_SYS_ROLE_SQL = """
CREATE TABLE IF NOT EXISTS sys_role (
    id INTEGER PRIMARY KEY,
    code VARCHAR(64) NOT NULL UNIQUE,
    name VARCHAR(128) NOT NULL DEFAULT '',
    status INTEGER NOT NULL DEFAULT 1
)
"""

_CREATE_SYS_USER_ROLES_SQL = """
CREATE TABLE IF NOT EXISTS sys_user_roles (
    user_id INTEGER NOT NULL REFERENCES sys_user(id) ON DELETE CASCADE,
    role_id INTEGER NOT NULL REFERENCES sys_role(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, role_id)
)
"""


async def ensure_v2_schema(engine: AsyncEngine) -> None:
    """幂等创建 V2 全部业务表与两角色权限表（ADMIN / READONLY）"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(_CREATE_SYS_ROLE_SQL))
        await conn.execute(text(_CREATE_SYS_USER_ROLES_SQL))

        existing_codes = {
            str(row[0]).upper()
            for row in (await conn.execute(text("SELECT code FROM sys_role"))).all()
            if row[0]
        }
        if "ADMIN" not in existing_codes:
            await conn.execute(
                text(
                    "INSERT INTO sys_role (id, code, name, status) "
                    "VALUES (1, 'ADMIN', '系统管理员', 1)"
                )
            )
        if "READONLY" not in existing_codes:
            await conn.execute(
                text(
                    "INSERT INTO sys_role (id, code, name, status) "
                    "VALUES (2, 'READONLY', '只读值班员', 1)"
                )
            )
