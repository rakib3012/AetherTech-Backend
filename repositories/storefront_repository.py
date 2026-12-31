"""Public catalog and cart-validation database queries."""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.product import Product
from models.product_variant import ProductVariant


async def get_active_product_by_slug(db: AsyncSession, slug: str) -> Product | None:
    """Load an active, non-deleted storefront product and its public relationships."""
    return await db.scalar(
        select(Product)
        .options(
            selectinload(Product.category),
            selectinload(Product.brand),
            selectinload(Product.images),
            selectinload(Product.variants.and_(ProductVariant.is_active.is_(True))),
        )
        .where(
            Product.slug == slug,
            Product.is_active.is_(True),
            Product.deleted_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )


async def get_active_cart_variants(
    db: AsyncSession,
    variant_ids: Sequence[int],
) -> list[ProductVariant]:
    """Load requested variants only when both the variant and parent product are public."""
    if not variant_ids:
        return []
    scalars = await db.scalars(
        select(ProductVariant)
        .join(Product, Product.id == ProductVariant.product_id)
        .options(selectinload(ProductVariant.product))
        .where(
            ProductVariant.id.in_(set(variant_ids)),
            ProductVariant.is_active.is_(True),
            Product.is_active.is_(True),
            Product.deleted_at.is_(None),
        )
        .order_by(ProductVariant.id.asc())
    )
    return list(scalars.all())


async def list_active_feed_products(db: AsyncSession) -> list[Product]:
    """Load all active, non-deleted products with active variants, brand, category, and images."""
    scalars = await db.scalars(
        select(Product)
        .options(
            selectinload(Product.category),
            selectinload(Product.brand),
            selectinload(Product.images),
            selectinload(Product.variants.and_(ProductVariant.is_active.is_(True))),
        )
        .where(
            Product.is_active.is_(True),
            Product.deleted_at.is_(None),
        )
        .order_by(Product.id.asc())
        .execution_options(populate_existing=True)
    )
    return list(scalars.all())
