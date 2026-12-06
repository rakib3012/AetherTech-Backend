"""create products and product_variants tables

Revision ID: 0004_products_and_variants
Revises: 0003_brands_attributes
Create Date: 2026-12-06 07:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_products_and_variants"
down_revision: str | Sequence[str] | None = "0003_brands_attributes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "products",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("slug", sa.String(length=220), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("brand_id", sa.Integer(), nullable=True),
        sa.Column("product_type", sa.String(length=20), nullable=False, server_default="single"),
        sa.Column("price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("offer_price", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("specs", _JSON_TYPE, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("warranty_type", sa.String(length=40), nullable=True),
        sa.Column("warranty_months", sa.Integer(), nullable=True),
        sa.Column("delivery_charge", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column(
            "always_charge_delivery",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("free_delivery", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("always_reserve", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("best_selling_pin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("short_description", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("seo", _JSON_TYPE, nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "product_type IN ('single', 'variable')",
            name="ck_products_type_valid",
        ),
        sa.CheckConstraint("price >= 0", name="ck_products_price_nonneg"),
        sa.CheckConstraint(
            "offer_price IS NULL OR (offer_price >= 0 AND offer_price < price)",
            name="ck_products_offer_price_valid",
        ),
        sa.CheckConstraint(
            "warranty_months IS NULL OR warranty_months >= 0",
            name="ck_products_warranty_months_nonneg",
        ),
        sa.CheckConstraint(
            "delivery_charge IS NULL OR delivery_charge >= 0",
            name="ck_products_delivery_charge_nonneg",
        ),
        sa.CheckConstraint(
            "NOT (always_charge_delivery AND free_delivery)",
            name="ck_products_delivery_flags_exclusive",
        ),
        sa.ForeignKeyConstraint(["brand_id"], ["brands.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["category_id"], ["categories.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_products_slug"), "products", ["slug"], unique=True)
    op.create_index(op.f("ix_products_category_id"), "products", ["category_id"], unique=False)
    op.create_index(op.f("ix_products_brand_id"), "products", ["brand_id"], unique=False)
    op.create_index(op.f("ix_products_product_type"), "products", ["product_type"], unique=False)
    op.create_index(op.f("ix_products_is_active"), "products", ["is_active"], unique=False)
    op.create_index(op.f("ix_products_deleted_at"), "products", ["deleted_at"], unique=False)
    op.create_index(op.f("ix_products_created_at"), "products", ["created_at"], unique=False)

    op.create_table(
        "product_variants",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("sku", sa.String(length=80), nullable=False),
        sa.Column("options", _JSON_TYPE, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("stock", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("track_stock", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("low_stock_alert", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("unit_cost", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("price >= 0", name="ck_product_variants_price_nonneg"),
        sa.CheckConstraint("stock >= 0", name="ck_product_variants_stock_nonneg"),
        sa.CheckConstraint("low_stock_alert >= 0", name="ck_product_variants_low_stock_nonneg"),
        sa.CheckConstraint(
            "unit_cost IS NULL OR unit_cost >= 0",
            name="ck_product_variants_unit_cost_nonneg",
        ),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_product_variants_product_id"),
        "product_variants",
        ["product_id"],
        unique=False,
    )
    op.create_index(op.f("ix_product_variants_sku"), "product_variants", ["sku"], unique=True)
    op.create_index(
        op.f("ix_product_variants_is_active"),
        "product_variants",
        ["is_active"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_product_variants_is_active"), table_name="product_variants")
    op.drop_index(op.f("ix_product_variants_sku"), table_name="product_variants")
    op.drop_index(op.f("ix_product_variants_product_id"), table_name="product_variants")
    op.drop_table("product_variants")

    op.drop_index(op.f("ix_products_created_at"), table_name="products")
    op.drop_index(op.f("ix_products_deleted_at"), table_name="products")
    op.drop_index(op.f("ix_products_is_active"), table_name="products")
    op.drop_index(op.f("ix_products_product_type"), table_name="products")
    op.drop_index(op.f("ix_products_brand_id"), table_name="products")
    op.drop_index(op.f("ix_products_category_id"), table_name="products")
    op.drop_index(op.f("ix_products_slug"), table_name="products")
    op.drop_table("products")
