"""create brands and attribute_defs tables

Revision ID: 0003_brands_attributes
Revises: 0002_create_categories
Create Date: 2026-12-06 06:30:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_brands_attributes"
down_revision: str | Sequence[str] | None = "0002_create_categories"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "brands",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("slug", sa.String(length=140), nullable=False),
        sa.Column("image_url", sa.String(length=500), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("sort_order >= 0", name="ck_brands_sort_order_nonneg"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_brands_slug"), "brands", ["slug"], unique=True)
    op.create_index(op.f("ix_brands_is_active"), "brands", ["is_active"], unique=False)

    op.create_table(
        "attribute_defs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("type", sa.String(length=20), nullable=False),
        sa.Column("unit", sa.String(length=40), nullable=True),
        sa.Column("options", _JSON_TYPE, nullable=True),
        sa.Column("is_filterable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "type IN ('text', 'number', 'boolean', 'select')",
            name="ck_attribute_defs_type_valid",
        ),
        sa.CheckConstraint("sort_order >= 0", name="ck_attribute_defs_sort_order_nonneg"),
        sa.ForeignKeyConstraint(["category_id"], ["categories.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("category_id", "key", name="uq_attribute_defs_category_key"),
    )
    op.create_index(
        op.f("ix_attribute_defs_category_id"),
        "attribute_defs",
        ["category_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_attribute_defs_is_filterable"),
        "attribute_defs",
        ["is_filterable"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_attribute_defs_is_filterable"), table_name="attribute_defs")
    op.drop_index(op.f("ix_attribute_defs_category_id"), table_name="attribute_defs")
    op.drop_table("attribute_defs")
    op.drop_index(op.f("ix_brands_is_active"), table_name="brands")
    op.drop_index(op.f("ix_brands_slug"), table_name="brands")
    op.drop_table("brands")
