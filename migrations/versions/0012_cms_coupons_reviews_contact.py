"""
Revision ID: 0012_cms_coupons_reviews
Revises: 0011_customer_addresses
Create Date: 2026-12-26 06:00:00+00:00
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_cms_coupons_reviews"
down_revision: str | Sequence[str] | None = "0011_customer_addresses"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

_DEFAULT_PAGES: tuple[tuple[str, str], ...] = (
    ("about", "About Us"),
    ("contact", "Contact Us"),
    ("faq", "Frequently Asked Questions"),
    ("return-policy", "Return Policy"),
    ("warranty-policy", "Warranty Policy"),
    ("terms", "Terms & Conditions"),
    ("privacy", "Privacy Policy"),
)


def upgrade() -> None:
    op.create_table(
        "banners",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("subtitle", sa.String(length=300), nullable=True),
        sa.Column("image_url", sa.String(length=500), nullable=False),
        sa.Column("link_url", sa.String(length=500), nullable=True),
        sa.Column("placement", sa.String(length=20), nullable=False, server_default="hero"),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("placement IN ('hero', 'promo')", name="ck_banners_placement_valid"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_banners_placement"), "banners", ["placement"], unique=False)
    op.create_index(op.f("ix_banners_is_active"), "banners", ["is_active"], unique=False)

    op.create_table(
        "pages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("seo", _JSONType, nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_pages_slug"), "pages", ["slug"], unique=True)
    op.create_index(op.f("ix_pages_is_active"), "pages", ["is_active"], unique=False)

    op.create_table(
        "faqs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("question", sa.String(length=300), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("category", sa.String(length=100), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_faqs_category"), "faqs", ["category"], unique=False)
    op.create_index(op.f("ix_faqs_is_active"), "faqs", ["is_active"], unique=False)

    op.create_table(
        "reviews",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("rating >= 1 AND rating <= 5", name="ck_reviews_rating_range"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_reviews_product_id"), "reviews", ["product_id"], unique=False)
    op.create_index(op.f("ix_reviews_order_id"), "reviews", ["order_id"], unique=False)
    op.create_index(op.f("ix_reviews_is_active"), "reviews", ["is_active"], unique=False)

    op.create_table(
        "coupons",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("code", sa.String(length=60), nullable=False),
        sa.Column("type", sa.String(length=20), nullable=False),
        sa.Column("value", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("max_discount", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column(
            "min_order",
            sa.Numeric(precision=12, scale=2),
            nullable=False,
            server_default="0.00",
        ),
        sa.Column("usage_limit", sa.Integer(), nullable=True),
        sa.Column("usage_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("type IN ('fixed', 'percent')", name="ck_coupons_type_valid"),
        sa.CheckConstraint("value > 0", name="ck_coupons_value_positive"),
        sa.CheckConstraint(
            "max_discount IS NULL OR max_discount >= 0",
            name="ck_coupons_max_discount_nonneg",
        ),
        sa.CheckConstraint("min_order >= 0", name="ck_coupons_min_order_nonneg"),
        sa.CheckConstraint(
            "usage_limit IS NULL OR usage_limit >= 1",
            name="ck_coupons_usage_limit_positive",
        ),
        sa.CheckConstraint("usage_count >= 0", name="ck_coupons_usage_count_nonneg"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_coupons_code"), "coupons", ["code"], unique=True)
    op.create_index(op.f("ix_coupons_expires_at"), "coupons", ["expires_at"], unique=False)
    op.create_index(op.f("ix_coupons_is_active"), "coupons", ["is_active"], unique=False)

    op.create_table(
        "coupon_redemptions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("coupon_id", sa.Integer(), nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column("discount_amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "discount_amount >= 0",
            name="ck_coupon_redemptions_discount_nonneg",
        ),
        sa.ForeignKeyConstraint(["coupon_id"], ["coupons.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "coupon_id",
            "order_id",
            name="uq_coupon_redemptions_coupon_order",
        ),
    )
    op.create_index(
        op.f("ix_coupon_redemptions_coupon_id"),
        "coupon_redemptions",
        ["coupon_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_coupon_redemptions_order_id"),
        "coupon_redemptions",
        ["order_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_coupon_redemptions_phone"),
        "coupon_redemptions",
        ["phone"],
        unique=False,
    )

    op.create_table(
        "contact_messages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="new"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('new', 'handled')",
            name="ck_contact_messages_status_valid",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_contact_messages_phone"),
        "contact_messages",
        ["phone"],
        unique=False,
    )
    op.create_index(
        op.f("ix_contact_messages_status"),
        "contact_messages",
        ["status"],
        unique=False,
    )

    now = datetime.now(UTC)
    pages_table = sa.table(
        "pages",
        sa.column("slug", sa.String(length=120)),
        sa.column("title", sa.String(length=200)),
        sa.column("content", sa.Text()),
        sa.column("is_active", sa.Boolean()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(
        pages_table,
        [
            {
                "slug": slug,
                "title": title,
                "content": "",
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            }
            for slug, title in _DEFAULT_PAGES
        ],
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_contact_messages_status"), table_name="contact_messages")
    op.drop_index(op.f("ix_contact_messages_phone"), table_name="contact_messages")
    op.drop_table("contact_messages")

    op.drop_index(op.f("ix_coupon_redemptions_phone"), table_name="coupon_redemptions")
    op.drop_index(op.f("ix_coupon_redemptions_order_id"), table_name="coupon_redemptions")
    op.drop_index(op.f("ix_coupon_redemptions_coupon_id"), table_name="coupon_redemptions")
    op.drop_table("coupon_redemptions")

    op.drop_index(op.f("ix_coupons_is_active"), table_name="coupons")
    op.drop_index(op.f("ix_coupons_expires_at"), table_name="coupons")
    op.drop_index(op.f("ix_coupons_code"), table_name="coupons")
    op.drop_table("coupons")

    op.drop_index(op.f("ix_reviews_is_active"), table_name="reviews")
    op.drop_index(op.f("ix_reviews_order_id"), table_name="reviews")
    op.drop_index(op.f("ix_reviews_product_id"), table_name="reviews")
    op.drop_table("reviews")

    op.drop_index(op.f("ix_faqs_is_active"), table_name="faqs")
    op.drop_index(op.f("ix_faqs_category"), table_name="faqs")
    op.drop_table("faqs")

    op.drop_index(op.f("ix_pages_is_active"), table_name="pages")
    op.drop_index(op.f("ix_pages_slug"), table_name="pages")
    op.drop_table("pages")

    op.drop_index(op.f("ix_banners_is_active"), table_name="banners")
    op.drop_index(op.f("ix_banners_placement"), table_name="banners")
    op.drop_table("banners")
