"""create guest checkout orders, snapshots, idempotency, and order references

Revision ID: 0009_orders_checkout
Revises: 0008_storefront_search
Create Date: 2026-12-10 06:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_orders_checkout"
down_revision: str | Sequence[str] | None = "0008_storefront_search"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_VALID_STATUSES = (
    "'Pending', 'Confirmed', 'Hold', 'Cancelled', 'Fake', "
    "'Sent to courier', 'Shipped', 'Delivered', 'Returned'"
)


def upgrade() -> None:
    op.create_table(
        "customer_profiles",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("phone", sa.String(length=11), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("opt_in", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(phone) = 11", name="ck_customer_profiles_phone_length"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_customer_profiles_phone"), "customer_profiles", ["phone"], unique=True)
    op.create_index(
        op.f("ix_customer_profiles_deleted_at"),
        "customer_profiles",
        ["deleted_at"],
        unique=False,
    )

    op.create_table(
        "orders",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_number", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="Pending"),
        sa.Column("customer_profile_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("phone", sa.String(length=11), nullable=False),
        sa.Column("district", sa.String(length=120), nullable=False),
        sa.Column("thana", sa.String(length=120), nullable=False),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("offers_opt_in", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("subtotal", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("discount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("delivery_charge", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("delivery_reason", sa.String(length=20), nullable=False),
        sa.Column("total", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("payment_method", sa.String(length=10), nullable=False, server_default="cod"),
        sa.Column("duplicate_of_id", sa.Integer(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            f"status IN ({_VALID_STATUSES})",
            name="ck_orders_status_valid",
        ),
        sa.CheckConstraint("payment_method = 'cod'", name="ck_orders_payment_method_cod"),
        sa.CheckConstraint("length(phone) = 11", name="ck_orders_phone_length"),
        sa.CheckConstraint("subtotal >= 0", name="ck_orders_subtotal_nonneg"),
        sa.CheckConstraint(
            "discount >= 0 AND discount <= subtotal",
            name="ck_orders_discount_valid",
        ),
        sa.CheckConstraint("delivery_charge >= 0", name="ck_orders_delivery_nonneg"),
        sa.CheckConstraint(
            "delivery_reason IN ('zone_rate', 'product_rate', 'free')",
            name="ck_orders_delivery_reason_valid",
        ),
        sa.CheckConstraint(
            "total = subtotal - discount + delivery_charge",
            name="ck_orders_total_consistent",
        ),
        sa.ForeignKeyConstraint(
            ["customer_profile_id"],
            ["customer_profiles.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["duplicate_of_id"], ["orders.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_orders_order_number"), "orders", ["order_number"], unique=True)
    op.create_index(op.f("ix_orders_status"), "orders", ["status"], unique=False)
    op.create_index(
        op.f("ix_orders_customer_profile_id"),
        "orders",
        ["customer_profile_id"],
        unique=False,
    )
    op.create_index(op.f("ix_orders_user_id"), "orders", ["user_id"], unique=False)
    op.create_index(op.f("ix_orders_phone"), "orders", ["phone"], unique=False)
    op.create_index(op.f("ix_orders_duplicate_of_id"), "orders", ["duplicate_of_id"], unique=False)
    op.create_index(op.f("ix_orders_deleted_at"), "orders", ["deleted_at"], unique=False)
    op.create_index(op.f("ix_orders_phone_created_at"), "orders", ["phone", "created_at"], unique=False)

    op.create_table(
        "order_items",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("variant_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("sku", sa.String(length=80), nullable=False),
        sa.Column("attributes", _JSON_TYPE, nullable=False),
        sa.Column("price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.CheckConstraint("price >= 0", name="ck_order_items_price_nonneg"),
        sa.CheckConstraint("qty > 0", name="ck_order_items_qty_pos"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["variant_id"], ["product_variants.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_id", "variant_id", name="uq_order_items_order_variant"),
    )
    op.create_index(op.f("ix_order_items_order_id"), "order_items", ["order_id"], unique=False)
    op.create_index(
        op.f("ix_order_items_variant_id"),
        "order_items",
        ["variant_id"],
        unique=False,
    )

    op.create_table(
        "order_status_history",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("admin_id", sa.Integer(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            f"to_status IN ({_VALID_STATUSES})",
            name="ck_order_status_history_to_status_valid",
        ),
        sa.CheckConstraint(
            f"from_status IS NULL OR from_status IN ({_VALID_STATUSES})",
            name="ck_order_status_history_from_status_valid",
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["admin_id"], ["admin_users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_order_status_history_order_id"),
        "order_status_history",
        ["order_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_order_status_history_admin_id"),
        "order_status_history",
        ["admin_id"],
        unique=False,
    )
    op.create_index(
        "ix_order_status_history_order_created",
        "order_status_history",
        ["order_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(length=200), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response", _JSON_TYPE, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_index(
        op.f("ix_idempotency_keys_created_at"),
        "idempotency_keys",
        ["created_at"],
        unique=False,
    )

    op.create_foreign_key(
        "fk_stock_ledger_order_id_orders",
        "stock_ledger",
        "orders",
        ["order_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_stock_reservations_order_id_orders",
        "stock_reservations",
        "orders",
        ["order_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_stock_reservations_order_id_orders",
        "stock_reservations",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_stock_ledger_order_id_orders",
        "stock_ledger",
        type_="foreignkey",
    )

    op.drop_index(op.f("ix_idempotency_keys_created_at"), table_name="idempotency_keys")
    op.drop_table("idempotency_keys")

    op.drop_index("ix_order_status_history_order_created", table_name="order_status_history")
    op.drop_index(op.f("ix_order_status_history_admin_id"), table_name="order_status_history")
    op.drop_index(op.f("ix_order_status_history_order_id"), table_name="order_status_history")
    op.drop_table("order_status_history")

    op.drop_index(op.f("ix_order_items_variant_id"), table_name="order_items")
    op.drop_index(op.f("ix_order_items_order_id"), table_name="order_items")
    op.drop_table("order_items")

    op.drop_index(op.f("ix_orders_phone_created_at"), table_name="orders")
    op.drop_index(op.f("ix_orders_deleted_at"), table_name="orders")
    op.drop_index(op.f("ix_orders_duplicate_of_id"), table_name="orders")
    op.drop_index(op.f("ix_orders_phone"), table_name="orders")
    op.drop_index(op.f("ix_orders_user_id"), table_name="orders")
    op.drop_index(op.f("ix_orders_customer_profile_id"), table_name="orders")
    op.drop_index(op.f("ix_orders_status"), table_name="orders")
    op.drop_index(op.f("ix_orders_order_number"), table_name="orders")
    op.drop_table("orders")

    op.drop_index(op.f("ix_customer_profiles_deleted_at"), table_name="customer_profiles")
    op.drop_index(op.f("ix_customer_profiles_phone"), table_name="customer_profiles")
    op.drop_table("customer_profiles")
