"""
Revision ID: 0010_admin_orders
Revises: 0009_orders_checkout
Create Date: 2026-12-21 10:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_admin_orders"
down_revision: str | Sequence[str] | None = "0009_orders_checkout"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VALID_RETURN_REASONS = "'doa', 'wrong_item', 'changed_mind', 'warranty_claim', 'other'"
_VALID_RETURN_OUTCOMES = "'replaced', 'refunded', 'rejected', 'pending'"


def upgrade() -> None:
    op.add_column("orders", sa.Column("ip", sa.String(length=64), nullable=True))
    op.add_column("orders", sa.Column("user_agent", sa.Text(), nullable=True))

    op.create_table(
        "order_notes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("admin_id", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["admin_id"], ["admin_users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_order_notes_order_id"), "order_notes", ["order_id"], unique=False)
    op.create_index(op.f("ix_order_notes_admin_id"), "order_notes", ["admin_id"], unique=False)
    op.create_index(
        "ix_order_notes_order_created",
        "order_notes",
        ["order_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "order_returns",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("order_item_id", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("created_by", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            f"reason IN ({_VALID_RETURN_REASONS})",
            name="ck_order_returns_reason_valid",
        ),
        sa.CheckConstraint(
            f"outcome IN ({_VALID_RETURN_OUTCOMES})",
            name="ck_order_returns_outcome_valid",
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["order_item_id"], ["order_items.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["admin_users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_order_returns_order_id"), "order_returns", ["order_id"], unique=False
    )
    op.create_index(
        op.f("ix_order_returns_order_item_id"),
        "order_returns",
        ["order_item_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_order_returns_created_by"), "order_returns", ["created_by"], unique=False
    )
    op.create_index(
        "ix_order_returns_order_created",
        "order_returns",
        ["order_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_order_returns_order_created", table_name="order_returns")
    op.drop_index(op.f("ix_order_returns_created_by"), table_name="order_returns")
    op.drop_index(op.f("ix_order_returns_order_item_id"), table_name="order_returns")
    op.drop_index(op.f("ix_order_returns_order_id"), table_name="order_returns")
    op.drop_table("order_returns")

    op.drop_index("ix_order_notes_order_created", table_name="order_notes")
    op.drop_index(op.f("ix_order_notes_admin_id"), table_name="order_notes")
    op.drop_index(op.f("ix_order_notes_order_id"), table_name="order_notes")
    op.drop_table("order_notes")

    op.drop_column("orders", "user_agent")
    op.drop_column("orders", "ip")
