"""add scada_process_graph table

Revision ID: cf534b532817
Revises: d4e9f1a23c05
Create Date: 2026-12-13 21:12:26.605955

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'cf534b532817'
down_revision: str | Sequence[str] | None = 'd4e9f1a23c05'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "scada_process_graph",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("site_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("schema_version", sa.String(length=32), nullable=False, server_default="hetu-svg-v1"),
        sa.Column(
            "data",
            sa.Text(),
            nullable=False,
            server_default='{"schema":"hetu-svg-v1","containers":[],"devices":[],"pipes":[],"groups":[]}',
        ),
        sa.Column("order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("remark", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_scada_process_graph_site_id", "scada_process_graph", ["site_id"], unique=False)
    op.create_index(
        "ix_process_graph_site_order", "scada_process_graph", ["site_id", "order"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_process_graph_site_order", table_name="scada_process_graph")
    op.drop_index("ix_scada_process_graph_site_id", table_name="scada_process_graph")
    op.drop_table("scada_process_graph")
