"""服务器运维脚本：重置用户密码（Argon2id）并清除登录锁定状态

用法示例：
  # 列出所有用户
  uv --directory backend/v2 run --no-sync python scripts/reset_password.py --list

  # 交互式隐藏输入新密码（推荐，不留命令行历史）
  uv --directory backend/v2 run --no-sync python scripts/reset_password.py --user admin

  # 非交互式重置并吊销旧会话
  uv --directory backend/v2 run --no-sync python scripts/reset_password.py --user admin --password "NewStrongPass!123" --revoke-sessions
"""

import argparse
import asyncio
import getpass
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from redis.asyncio import Redis
from sqlalchemy import or_, select, update

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import hash_password
from app.models.existing import SysUser
from app.models.v2_tables import AuthRefreshSession


async def list_users() -> None:
    async with AsyncSessionLocal() as db:
        users = list((await db.execute(select(SysUser).order_by(SysUser.id))).scalars().all())
    if not users:
        print("数据库中暂无用户。")
        return
    print(f"{'ID':<5} {'USERNAME':<18} {'MOBILE':<15} {'EMAIL':<26} {'HASH'}")
    print("-" * 80)
    for u in users:
        if u.password.startswith("$argon2"):
            hash_kind = "argon2id"
        elif u.password.startswith("pbkdf2_sha256$"):
            hash_kind = "django-pbkdf2"
        elif len(u.password) == 40:
            hash_kind = "legacy-sha1"
        else:
            hash_kind = "unknown"
        print(
            f"{u.id:<5} {u.username:<18} {(u.mobile or '-'):<15} {(u.email or '-'):<26} {hash_kind}"
        )


async def reset_user_password(
    identifier: str,
    new_password: str,
    clear_lock: bool = True,
    revoke_sessions: bool = False,
    allow_weak: bool = False,
) -> bool:
    ident = identifier.strip()
    if not new_password or (not allow_weak and len(new_password) < 6):
        print("错误：新密码长度至少需要 6 位（本地调试可加 --allow-weak）。", file=sys.stderr)
        return False

    async with AsyncSessionLocal() as db:
        user = (
            await db.execute(
                select(SysUser).where(
                    or_(
                        SysUser.username == ident,
                        SysUser.mobile == ident,
                        SysUser.email == ident,
                    )
                )
            )
        ).scalar_one_or_none()

        if user is None:
            print(f"错误：未找到匹配 '{ident}' 的用户（支持账号/手机/邮箱）。", file=sys.stderr)
            return False

        user.password = hash_password(new_password)

        revoked_count = 0
        if revoke_sessions:
            now = datetime.now(UTC)
            res = await db.execute(
                update(AuthRefreshSession)
                .where(
                    AuthRefreshSession.user_id == user.id,
                    AuthRefreshSession.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            revoked_count = int(getattr(res, "rowcount", 0) or 0)

        await db.commit()

    cleared_keys = 0
    if clear_lock:
        try:
            redis = Redis.from_url(settings.redis_url, decode_responses=True)
            targets = {ident.lower(), user.username.lower()}
            if user.mobile:
                targets.add(user.mobile.lower())
            if user.email:
                targets.add(user.email.lower())
            keys_to_del: list[str] = []
            for t in targets:
                keys_to_del.extend(await redis.keys(f"auth:fail:{t}:*"))
                keys_to_del.extend(await redis.keys(f"auth:lock:{t}:*"))
            if keys_to_del:
                cleared_keys = int(await redis.delete(*keys_to_del))
            await redis.aclose()
        except Exception as exc:
            print(f"警告：密码已重置，但清理 Redis 锁定计数失败（{exc}）。")

    print(
        f"✓ 用户 '{user.username}' (id={user.id}) 密码已重置为 Argon2id"
        f"（清理登录锁定键: {cleared_keys}，吊销旧会话: {revoked_count}）。"
    )
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="河图 SCADA 服务器用户密码重置工具")
    parser.add_argument("--list", action="store_true", help="列出所有用户及密码哈希类型")
    parser.add_argument("--user", "-u", type=str, help="目标用户（支持账号 / 手机 / 邮箱）")
    parser.add_argument("--password", "-p", type=str, help="新密码（省略则安全交互输入）")
    parser.add_argument(
        "--keep-lock", action="store_true", help="保留 Redis 登录失败锁定状态（默认自动清除）"
    )
    parser.add_argument(
        "--revoke-sessions", action="store_true", help="同时吊销该用户所有现有 Refresh Token 会话"
    )
    parser.add_argument(
        "--allow-weak", action="store_true", help="允许短密码（仅限本地开发调试）"
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.list:
        asyncio.run(list_users())
        return

    if not args.user:
        print("错误：请指定 --user <账号/手机/邮箱> 或使用 --list 查看用户。", file=sys.stderr)
        sys.exit(1)

    new_password = args.password
    if not new_password:
        p1 = getpass.getpass(f"请输入用户 '{args.user}' 的新密码: ")
        p2 = getpass.getpass("请再次确认新密码: ")
        if p1 != p2:
            print("错误：两次输入的密码不一致。", file=sys.stderr)
            sys.exit(1)
        new_password = p1

    ok = asyncio.run(
        reset_user_password(
            identifier=args.user,
            new_password=new_password,
            clear_lock=not args.keep_lock,
            revoke_sessions=args.revoke_sessions,
            allow_weak=args.allow_weak,
        )
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
