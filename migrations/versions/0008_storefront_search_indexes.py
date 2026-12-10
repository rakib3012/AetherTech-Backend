"""add PostgreSQL full-text and trigram indexes for storefront search

Revision ID: 0008_storefront_search
Revises: 0007_inventory_ledger
Create Date: 2026-12-10 03:55:00+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008_storefront_search"
down_revision: str | Sequence[str] | None = "0007_inventory_ledger"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "CREATE INDEX ix_products_storefront_search "
        "ON products USING GIN "
        "(to_tsvector('simple', coalesce(name, '') || ' ' || coalesce(slug, '') "
        "|| ' ' || coalesce(short_description, '')))"
    )
    op.execute(
        "CREATE INDEX ix_products_name_trgm "
        "ON products USING GIN (name gin_trgm_ops)"
    )
    op.execute(
        "CREATE INDEX ix_products_slug_trgm "
        "ON products USING GIN (slug gin_trgm_ops)"
    )
    op.execute(
        "CREATE INDEX ix_product_variants_sku_trgm "
        "ON product_variants USING GIN (sku gin_trgm_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_product_variants_sku_trgm")
    op.execute("DROP INDEX IF EXISTS ix_products_slug_trgm")
    op.execute("DROP INDEX IF EXISTS ix_products_name_trgm")
    op.execute("DROP INDEX IF EXISTS ix_products_storefront_search")
