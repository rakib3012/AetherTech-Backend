"""
Revision ID: 0018_incomplete_orders
Revises: 0017_consignments_and_events
Create Date: 2026-12-30 09:40:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018_incomplete_orders"
down_revision: str | Sequence[str] | None = "0017_consignments_and_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "incomplete_orders",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=True),
        sa.Column("district", sa.String(length=120), nullable=True),
        sa.Column("thana", sa.String(length=120), nullable=True),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("cart", _JSONType, nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("converted_order_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["converted_order_id"],
            ["orders.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "session_id",
            "phone",
            name="uq_incomplete_orders_session_phone",
        ),
    )
    op.create_index(
        op.f("ix_incomplete_orders_phone"),
        "incomplete_orders",
        ["phone"],
        unique=False,
    )
    op.create_index(
        op.f("ix_incomplete_orders_last_seen_at"),
        "incomplete_orders",
        ["last_seen_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_incomplete_orders_converted_order_id"),
        "incomplete_orders",
        ["converted_order_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_incomplete_orders_converted_order_id"),
        table_name="incomplete_orders",
    )
    op.drop_index(
        op.f("ix_incomplete_orders_last_seen_at"),
        table_name="incomplete_orders",
    )
    op.drop_index(
        op.f("ix_incomplete_orders_phone"),
        table_name="incomplete_orders",
    )
    op.drop_table("incomplete_orders")
