"""add manual operation ledger tables (scada_manual_entry & audit)

Revision ID: c3f8a2e91b04
Revises: 9b2e5a1d4f01
Create Date: 2026-12-03 16:28:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c3f8a2e91b04"
down_revision: str | None = "9b2e5a1d4f01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "scada_manual_entry",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("site_id", sa.Integer(), nullable=False),
        sa.Column(
            "variable_id",
            sa.Integer(),
            sa.ForeignKey("scada_variable.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("entry_date", sa.Date(), nullable=False),
        sa.Column("shift", sa.String(length=16), nullable=False, server_default="daily"),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("text_value", sa.Text(), nullable=False, server_default=""),
        sa.Column("operator_id", sa.Integer(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "site_id", "variable_id", "entry_date", "shift", name="uq_manual_entry_cell"
        ),
    )
    op.create_index("ix_manual_entry_site_id", "scada_manual_entry", ["site_id"])
    op.create_index("ix_manual_entry_variable_id", "scada_manual_entry", ["variable_id"])
    op.create_index("ix_manual_entry_site_date", "scada_manual_entry", ["site_id", "entry_date"])
    op.create_index("ix_manual_entry_var_date", "scada_manual_entry", ["variable_id", "entry_date"])

    op.create_table(
        "scada_manual_entry_audit",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("site_id", sa.Integer(), nullable=False),
        sa.Column("variable_id", sa.Integer(), nullable=False),
        sa.Column("entry_date", sa.Date(), nullable=False),
        sa.Column("shift", sa.String(length=16), nullable=False, server_default="daily"),
        sa.Column("old_value", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("new_value", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("reason", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("operator_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_manual_audit_site_id", "scada_manual_entry_audit", ["site_id"])
    op.create_index("ix_manual_audit_variable_id", "scada_manual_entry_audit", ["variable_id"])
    op.create_index(
        "ix_manual_audit_site_created", "scada_manual_entry_audit", ["site_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("scada_manual_entry_audit")
    op.drop_table("scada_manual_entry")
