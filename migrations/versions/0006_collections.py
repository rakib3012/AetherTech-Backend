"""create collections and collection_products tables

Revision ID: 0006_collections
Revises: 0005_product_images
Create Date: 2026-12-06 08:20:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_collections"
down_revision: str | Sequence[str] | None = "0005_product_images"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "collections",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=140), nullable=False),
        sa.Column("slug", sa.String(length=160), nullable=False),
        sa.Column("banner_url", sa.String(length=500), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("show_on_home", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("home_position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("seo", _JSON_TYPE, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "ends_at IS NULL OR starts_at IS NULL OR ends_at >= starts_at",
            name="ck_collections_date_window_valid",
        ),
        sa.CheckConstraint("home_position >= 0", name="ck_collections_home_position_nonneg"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_collections_slug"), "collections", ["slug"], unique=True)
    op.create_index(op.f("ix_collections_starts_at"), "collections", ["starts_at"], unique=False)
    op.create_index(op.f("ix_collections_ends_at"), "collections", ["ends_at"], unique=False)
    op.create_index(op.f("ix_collections_is_active"), "collections", ["is_active"], unique=False)
    op.create_index(
        op.f("ix_collections_show_on_home"),
        "collections",
        ["show_on_home"],
        unique=False,
    )

    op.create_table(
        "collection_products",
        sa.Column("collection_id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("position >= 0", name="ck_collection_products_position_nonneg"),
        sa.ForeignKeyConstraint(["collection_id"], ["collections.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("collection_id", "product_id"),
    )
    op.create_index(
        "ix_collection_products_collection_position",
        "collection_products",
        ["collection_id", "position"],
        unique=False,
    )
    op.create_index(
        op.f("ix_collection_products_product_id"),
        "collection_products",
        ["product_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_collection_products_product_id"),
        table_name="collection_products",
    )
    op.drop_index(
        "ix_collection_products_collection_position",
        table_name="collection_products",
    )
    op.drop_table("collection_products")

    op.drop_index(op.f("ix_collections_show_on_home"), table_name="collections")
    op.drop_index(op.f("ix_collections_is_active"), table_name="collections")
    op.drop_index(op.f("ix_collections_ends_at"), table_name="collections")
    op.drop_index(op.f("ix_collections_starts_at"), table_name="collections")
    op.drop_index(op.f("ix_collections_slug"), table_name="collections")
    op.drop_table("collections")
