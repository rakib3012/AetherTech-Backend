"""
Revision ID: 0014_call_logs
Revises: 0013_risk_assessments
Create Date: 2026-12-29 04:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_call_logs"
down_revision: str | Sequence[str] | None = "0013_risk_assessments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "call_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("admin_id", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("called_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('confirmed', 'no_answer', 'unreachable', "
            "'callback_requested', 'cancelled_by_customer', 'wrong_number')",
            name="ck_call_logs_outcome_valid",
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["admin_id"], ["admin_users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_call_logs_order_id"),
        "call_logs",
        ["order_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_call_logs_admin_id"),
        "call_logs",
        ["admin_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_call_logs_called_at"),
        "call_logs",
        ["called_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_call_logs_called_at"), table_name="call_logs")
    op.drop_index(op.f("ix_call_logs_admin_id"), table_name="call_logs")
    op.drop_index(op.f("ix_call_logs_order_id"), table_name="call_logs")
    op.drop_table("call_logs")
