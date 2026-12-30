"""
Revision ID: 0017_consignments_and_events
Revises: 0016_fraud_check_cache
Create Date: 2026-12-30 04:40:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017_consignments_and_events"
down_revision: str | Sequence[str] | None = "0016_fraud_check_cache"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "consignments",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column(
            "courier",
            sa.String(length=32),
            server_default="steadfast",
            nullable=False,
        ),
        sa.Column("consignment_id", sa.String(length=64), nullable=False),
        sa.Column("tracking_code", sa.String(length=128), nullable=True),
        sa.Column("raw_status", sa.String(length=64), nullable=False),
        sa.Column("mapped_status", sa.String(length=32), nullable=True),
        sa.Column("cod_amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("collected_amount", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reconciled_by_admin_id", sa.Integer(), nullable=True),
        sa.Column("reconciliation_note", sa.Text(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("cod_amount >= 0", name="ck_consignments_cod_amount_nonneg"),
        sa.CheckConstraint(
            "collected_amount IS NULL OR collected_amount >= 0",
            name="ck_consignments_collected_amount_nonneg",
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["reconciled_by_admin_id"],
            ["admin_users.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_consignments_order_id"),
        "consignments",
        ["order_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_consignments_consignment_id"),
        "consignments",
        ["consignment_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_consignments_tracking_code"),
        "consignments",
        ["tracking_code"],
        unique=False,
    )
    op.create_index(
        op.f("ix_consignments_mapped_status"),
        "consignments",
        ["mapped_status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_consignments_reconciled_at"),
        "consignments",
        ["reconciled_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_consignments_reconciled_by_admin_id"),
        "consignments",
        ["reconciled_by_admin_id"],
        unique=False,
    )

    op.create_table(
        "courier_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("consignment_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("raw_status", sa.String(length=64), nullable=False),
        sa.Column("mapped_status", sa.String(length=32), nullable=True),
        sa.Column("payload", _JSONType, nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('create', 'webhook', 'poll')",
            name="ck_courier_events_source_valid",
        ),
        sa.ForeignKeyConstraint(["consignment_id"], ["consignments.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_courier_events_consignment_id"),
        "courier_events",
        ["consignment_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_courier_events_received_at"),
        "courier_events",
        ["received_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_courier_events_received_at"), table_name="courier_events")
    op.drop_index(op.f("ix_courier_events_consignment_id"), table_name="courier_events")
    op.drop_table("courier_events")

    op.drop_index(op.f("ix_consignments_reconciled_by_admin_id"), table_name="consignments")
    op.drop_index(op.f("ix_consignments_reconciled_at"), table_name="consignments")
    op.drop_index(op.f("ix_consignments_mapped_status"), table_name="consignments")
    op.drop_index(op.f("ix_consignments_tracking_code"), table_name="consignments")
    op.drop_index(op.f("ix_consignments_consignment_id"), table_name="consignments")
    op.drop_index(op.f("ix_consignments_order_id"), table_name="consignments")
    op.drop_table("consignments")
