"""create stock_ledger, stock_reservations, and settings tables

Revision ID: 0007_inventory_ledger
Revises: 0006_collections
Create Date: 2026-12-08 06:30:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_inventory_ledger"
down_revision: str | Sequence[str] | None = "0006_collections"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "stock_ledger",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("variant_id", sa.Integer(), nullable=False),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=40), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        # FK constraint to orders.id is deferred to T10 migration when orders table is created.
        sa.Column("order_id", sa.Integer(), nullable=True),
        sa.Column("approval_id", sa.Integer(), nullable=True),
        sa.Column("admin_id", sa.Integer(), nullable=True),
        sa.Column("stock_after", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("delta != 0", name="ck_stock_ledger_delta_nonzero"),
        sa.CheckConstraint(
            "reason IN ("
            "'initial_stock', 'stock_in', 'bulk_stock_in', 'adjustment', 'damage', "
            "'order_confirm', 'order_cancel_restore', 'order_fake_restore', 'return_restock'"
            ")",
            name="ck_stock_ledger_reason_valid",
        ),
        sa.CheckConstraint("stock_after >= 0", name="ck_stock_ledger_stock_after_nonneg"),
        sa.ForeignKeyConstraint(["admin_id"], ["admin_users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["variant_id"], ["product_variants.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_stock_ledger_variant_id"), "stock_ledger", ["variant_id"], unique=False)
    op.create_index(op.f("ix_stock_ledger_reason"), "stock_ledger", ["reason"], unique=False)
    op.create_index(op.f("ix_stock_ledger_order_id"), "stock_ledger", ["order_id"], unique=False)
    op.create_index(
        op.f("ix_stock_ledger_approval_id"),
        "stock_ledger",
        ["approval_id"],
        unique=False,
    )
    op.create_index(op.f("ix_stock_ledger_admin_id"), "stock_ledger", ["admin_id"], unique=False)
    op.create_index(op.f("ix_stock_ledger_created_at"), "stock_ledger", ["created_at"], unique=False)
    op.create_index(
        "uq_stock_ledger_order_variant_confirm",
        "stock_ledger",
        ["order_id", "variant_id"],
        unique=True,
        postgresql_where=sa.text("order_id IS NOT NULL AND reason = 'order_confirm'"),
        sqlite_where=sa.text("order_id IS NOT NULL AND reason = 'order_confirm'"),
    )
    op.create_index(
        "uq_stock_ledger_order_variant_restore",
        "stock_ledger",
        ["order_id", "variant_id"],
        unique=True,
        postgresql_where=sa.text(
            "order_id IS NOT NULL AND reason IN ('order_cancel_restore', 'order_fake_restore')"
        ),
        sqlite_where=sa.text(
            "order_id IS NOT NULL AND reason IN ('order_cancel_restore', 'order_fake_restore')"
        ),
    )
    op.create_index(
        "uq_stock_ledger_return_approval",
        "stock_ledger",
        ["order_id", "variant_id", "approval_id"],
        unique=True,
        postgresql_where=sa.text("approval_id IS NOT NULL AND reason = 'return_restock'"),
        sqlite_where=sa.text("approval_id IS NOT NULL AND reason = 'return_restock'"),
    )

    op.create_table(
        "stock_reservations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        # FK constraint to orders.id is deferred to T10 migration when orders table is created.
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("variant_id", sa.Integer(), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("qty > 0", name="ck_stock_reservations_qty_pos"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["variant_id"], ["product_variants.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_id", "variant_id", name="uq_stock_reservations_order_variant"),
    )
    op.create_index(
        op.f("ix_stock_reservations_order_id"),
        "stock_reservations",
        ["order_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_stock_reservations_product_id"),
        "stock_reservations",
        ["product_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_stock_reservations_variant_id"),
        "stock_reservations",
        ["variant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_stock_reservations_phone"),
        "stock_reservations",
        ["phone"],
        unique=False,
    )
    op.create_index(
        op.f("ix_stock_reservations_expires_at"),
        "stock_reservations",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_stock_reservations_released_at"),
        "stock_reservations",
        ["released_at"],
        unique=False,
    )
    op.create_index(
        "ix_stock_reservations_variant_active",
        "stock_reservations",
        ["variant_id", "released_at", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_stock_reservations_phone_product_active",
        "stock_reservations",
        ["phone", "product_id", "released_at", "expires_at"],
        unique=False,
    )

    op.create_table(
        "settings",
        sa.Column("key", sa.String(length=100), nullable=False),
        sa.Column("value", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )

    dialect_name = op.get_context().dialect.name
    if dialect_name == "postgresql":
        op.execute(
            sa.text(
                "INSERT INTO settings (key, value, created_at, updated_at) "
                "VALUES "
                "('soft_lock_reserve_window_minutes', CAST('120' AS jsonb), NOW(), NOW()), "
                "('soft_lock_low_stock_threshold', CAST('3' AS jsonb), NOW(), NOW()) "
                "ON CONFLICT (key) DO NOTHING"
            )
        )
    else:
        op.execute(
            sa.text(
                "INSERT OR IGNORE INTO settings (key, value, created_at, updated_at) "
                "VALUES "
                "('soft_lock_reserve_window_minutes', '120', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "('soft_lock_low_stock_threshold', '3', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )


def downgrade() -> None:
    op.drop_table("settings")

    op.drop_index("ix_stock_reservations_phone_product_active", table_name="stock_reservations")
    op.drop_index("ix_stock_reservations_variant_active", table_name="stock_reservations")
    op.drop_index(op.f("ix_stock_reservations_released_at"), table_name="stock_reservations")
    op.drop_index(op.f("ix_stock_reservations_expires_at"), table_name="stock_reservations")
    op.drop_index(op.f("ix_stock_reservations_phone"), table_name="stock_reservations")
    op.drop_index(op.f("ix_stock_reservations_variant_id"), table_name="stock_reservations")
    op.drop_index(op.f("ix_stock_reservations_product_id"), table_name="stock_reservations")
    op.drop_index(op.f("ix_stock_reservations_order_id"), table_name="stock_reservations")
    op.drop_table("stock_reservations")

    op.drop_index("uq_stock_ledger_return_approval", table_name="stock_ledger")
    op.drop_index("uq_stock_ledger_order_variant_restore", table_name="stock_ledger")
    op.drop_index("uq_stock_ledger_order_variant_confirm", table_name="stock_ledger")
    op.drop_index(op.f("ix_stock_ledger_created_at"), table_name="stock_ledger")
    op.drop_index(op.f("ix_stock_ledger_admin_id"), table_name="stock_ledger")
    op.drop_index(op.f("ix_stock_ledger_approval_id"), table_name="stock_ledger")
    op.drop_index(op.f("ix_stock_ledger_order_id"), table_name="stock_ledger")
    op.drop_index(op.f("ix_stock_ledger_reason"), table_name="stock_ledger")
    op.drop_index(op.f("ix_stock_ledger_variant_id"), table_name="stock_ledger")
    op.drop_table("stock_ledger")
