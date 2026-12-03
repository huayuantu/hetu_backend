"""add multi protocol fields to module and variable

Revision ID: 9b2e5a1d4f01
Revises: 4cd367018000
Create Date: 2026-12-03 15:48:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "9b2e5a1d4f01"
down_revision: str | Sequence[str] | None = "4cd367018000"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "scada_module",
        sa.Column("protocol", sa.String(length=32), nullable=False, server_default="grm"),
    )
    op.add_column(
        "scada_module",
        sa.Column("config", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "scada_module",
        sa.Column("poll_interval_seconds", sa.Integer(), nullable=False, server_default="5"),
    )
    op.add_column(
        "scada_module",
        sa.Column(
            "history_push_interval_seconds", sa.Integer(), nullable=False, server_default="60"
        ),
    )
    op.add_column(
        "scada_module",
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )

    op.add_column(
        "scada_variable",
        sa.Column("address", sa.String(length=255), nullable=False, server_default=""),
    )
    op.add_column(
        "scada_variable",
        sa.Column("meta", sa.JSON(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("scada_variable", "meta")
    op.drop_column("scada_variable", "address")
    op.drop_column("scada_module", "enabled")
    op.drop_column("scada_module", "history_push_interval_seconds")
    op.drop_column("scada_module", "poll_interval_seconds")
    op.drop_column("scada_module", "config")
    op.drop_column("scada_module", "protocol")
