"""add portal_demo_lead table

Revision ID: e7a2c91b4f08
Revises: cf534b532817
Create Date: 2026-12-14 19:21:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7a2c91b4f08"
down_revision: str | Sequence[str] | None = "cf534b532817"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "portal_demo_lead",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("org_name", sa.String(length=128), nullable=False),
        sa.Column("contact", sa.String(length=128), nullable=False),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "source_host",
            sa.String(length=128),
            nullable=False,
            server_default="hetu.xinhong.tech",
        ),
        sa.Column("client_ip", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=256), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="new"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_portal_demo_lead_status", "portal_demo_lead", ["status"], unique=False)
    op.create_index(
        "ix_portal_demo_lead_created_at", "portal_demo_lead", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_portal_demo_lead_created_at", table_name="portal_demo_lead")
    op.drop_index("ix_portal_demo_lead_status", table_name="portal_demo_lead")
    op.drop_table("portal_demo_lead")
