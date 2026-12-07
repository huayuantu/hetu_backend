"""add app_release and app_update_log tables for v2 client updater

Revision ID: d4e9f1a23c05
Revises: c3f8a2e91b04
Create Date: 2026-12-07 14:12:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d4e9f1a23c05"
down_revision: str | Sequence[str] | None = "c3f8a2e91b04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "app_release",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("version", sa.String(length=50), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False, server_default="stable"),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("arch", sa.String(length=16), nullable=False, server_default="x64"),
        sa.Column("download_url", sa.String(length=512), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("release_notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("min_version", sa.String(length=50), nullable=True),
        sa.Column("force_update", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "version", "platform", "arch", "channel", name="uq_app_release_ver_plat_arch_ch"
        ),
    )
    op.create_index("ix_app_release_version", "app_release", ["version"])
    op.create_index("ix_app_release_platform", "app_release", ["platform"])
    op.create_index("ix_app_release_is_active", "app_release", ["is_active"])
    op.create_index(
        "ix_app_release_lookup", "app_release", ["platform", "arch", "channel", "is_active"]
    )

    op.create_table(
        "app_update_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("client_version", sa.String(length=50), nullable=False),
        sa.Column("target_version", sa.String(length=50), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("arch", sa.String(length=16), nullable=False, server_default="x64"),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("client_ip", sa.String(length=64), nullable=True),
        sa.Column("device_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_app_update_log_client_version", "app_update_log", ["client_version"])
    op.create_index("ix_app_update_log_target_version", "app_update_log", ["target_version"])
    op.create_index("ix_app_update_log_status", "app_update_log", ["status"])
    op.create_index("ix_app_update_log_created_at", "app_update_log", ["created_at"])


def downgrade() -> None:
    op.drop_table("app_update_log")
    op.drop_table("app_release")
