"""Async repository for Product and ProductVariant database queries."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.product import Product
from models.product_image import ProductImage
from models.product_variant import ProductVariant


async def get_product_by_id(db: AsyncSession, product_id: int) -> Product | None:
    """Fetch a non-deleted product by primary key with variants and images eager-loaded."""
    return await db.scalar(
        select(Product)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .execution_options(populate_existing=True)
        .where(Product.id == product_id, Product.deleted_at.is_(None))
    )


async def count_variants_for_product(db: AsyncSession, product_id: int) -> int:
    """Return the persisted number of variants belonging to a product."""
    return (
        await db.scalar(
            select(func.count(ProductVariant.id)).where(ProductVariant.product_id == product_id)
        )
        or 0
    )


async def get_product_by_slug(
    db: AsyncSession,
    slug: str,
    *,
    include_deleted: bool = False,
) -> Product | None:
    """Fetch a product by unique slug."""
    stmt = (
        select(Product)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .where(Product.slug == slug)
    )
    if not include_deleted:
        stmt = stmt.where(Product.deleted_at.is_(None))
    return await db.scalar(stmt)


async def list_products(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
    is_active: bool | None = None,
    product_type: str | None = None,
) -> tuple[list[Product], int]:
    """Return paginated, filtered non-deleted products with variants and total count."""
    stmt = select(Product).where(Product.deleted_at.is_(None))
    count_stmt = select(func.count(Product.id)).where(Product.deleted_at.is_(None))

    if category_id is not None:
        stmt = stmt.where(Product.category_id == category_id)
        count_stmt = count_stmt.where(Product.category_id == category_id)
    if brand_id is not None:
        stmt = stmt.where(Product.brand_id == brand_id)
        count_stmt = count_stmt.where(Product.brand_id == brand_id)
    if is_active is not None:
        stmt = stmt.where(Product.is_active.is_(is_active))
        count_stmt = count_stmt.where(Product.is_active.is_(is_active))
    if product_type is not None:
        stmt = stmt.where(Product.product_type == product_type)
        count_stmt = count_stmt.where(Product.product_type == product_type)
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        search_filter = or_(
            Product.name.ilike(pattern),
            Product.slug.ilike(pattern),
            Product.variants.any(ProductVariant.sku.ilike(pattern)),
        )
        stmt = stmt.where(search_filter)
        count_stmt = count_stmt.where(search_filter)

    total = (await db.scalar(count_stmt)) or 0
    scalars = await db.scalars(
        stmt.options(selectinload(Product.variants), selectinload(Product.images))
        .order_by(Product.created_at.desc(), Product.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total


async def create_product(
    db: AsyncSession,
    *,
    name: str,
    slug: str,
    category_id: int,
    brand_id: int | None,
    product_type: str,
    price: Decimal,
    offer_price: Decimal | None,
    specs: dict[str, Any],
    warranty_type: str | None,
    warranty_months: int | None,
    delivery_charge: Decimal | None,
    always_charge_delivery: bool,
    free_delivery: bool,
    always_reserve: bool,
    best_selling_pin: bool,
    short_description: str | None,
    description: str | None,
    seo: dict[str, Any] | None,
    is_active: bool,
    variants_data: list[dict[str, Any]],
) -> Product:
    """Persist a new Product with its initial ProductVariant rows and flush."""
    product = Product(
        name=name,
        slug=slug,
        category_id=category_id,
        brand_id=brand_id,
        product_type=product_type,
        price=price,
        offer_price=offer_price,
        specs=specs,
        warranty_type=warranty_type,
        warranty_months=warranty_months,
        delivery_charge=delivery_charge,
        always_charge_delivery=always_charge_delivery,
        free_delivery=free_delivery,
        always_reserve=always_reserve,
        best_selling_pin=best_selling_pin,
        short_description=short_description,
        description=description,
        seo=seo,
        is_active=is_active,
        variants=[ProductVariant(**variant_fields) for variant_fields in variants_data],
        images=[],
    )
    db.add(product)
    await db.flush()
    return product


async def get_variant_by_id(
    db: AsyncSession,
    variant_id: int,
    *,
    product_id: int | None = None,
) -> ProductVariant | None:
    """Fetch a variant by ID, optionally scoped to a parent product ID."""
    stmt = select(ProductVariant).where(ProductVariant.id == variant_id)
    if product_id is not None:
        stmt = stmt.where(ProductVariant.product_id == product_id)
    return await db.scalar(stmt)


async def get_variant_by_sku(db: AsyncSession, sku: str) -> ProductVariant | None:
    """Fetch a variant by unique SKU."""
    return await db.scalar(select(ProductVariant).where(ProductVariant.sku == sku))


async def get_variants_by_skus(
    db: AsyncSession,
    skus: Sequence[str],
) -> list[ProductVariant]:
    """Fetch any existing variants matching the given SKUs."""
    if not skus:
        return []
    scalars = await db.scalars(select(ProductVariant).where(ProductVariant.sku.in_(skus)))
    return list(scalars.all())


async def create_variant(
    db: AsyncSession,
    *,
    product_id: int,
    sku: str,
    options: dict[str, Any],
    price: Decimal,
    stock: int,
    track_stock: bool,
    low_stock_alert: int,
    unit_cost: Decimal | None,
    is_active: bool,
) -> ProductVariant:
    """Persist a new ProductVariant row and flush to obtain its ID."""
    variant = ProductVariant(
        product_id=product_id,
        sku=sku,
        options=options,
        price=price,
        stock=stock,
        track_stock=track_stock,
        low_stock_alert=low_stock_alert,
        unit_cost=unit_cost,
        is_active=is_active,
    )
    db.add(variant)
    await db.flush()
    return variant


async def delete_variant(db: AsyncSession, variant: ProductVariant) -> None:
    """Delete a ProductVariant row and flush."""
    await db.delete(variant)
    await db.flush()


async def get_product_image_by_id(
    db: AsyncSession,
    image_id: int,
    *,
    product_id: int | None = None,
) -> ProductImage | None:
    """Fetch a product image by ID, optionally scoped to a parent product ID."""
    stmt = select(ProductImage).where(ProductImage.id == image_id)
    if product_id is not None:
        stmt = stmt.where(ProductImage.product_id == product_id)
    return await db.scalar(stmt)


async def list_product_images(db: AsyncSession, product_id: int) -> list[ProductImage]:
    """Return ordered ProductImage rows for a product."""
    scalars = await db.scalars(
        select(ProductImage)
        .where(ProductImage.product_id == product_id)
        .order_by(ProductImage.position.asc(), ProductImage.id.asc())
    )
    return list(scalars.all())


async def get_next_image_position(db: AsyncSession, product_id: int) -> int:
    """Return the next zero-based image position for a product."""
    max_position = await db.scalar(
        select(func.max(ProductImage.position)).where(ProductImage.product_id == product_id)
    )
    return 0 if max_position is None else int(max_position) + 1


async def create_product_image(
    db: AsyncSession,
    *,
    product_id: int,
    url: str,
    storage_key: str,
    position: int,
) -> ProductImage:
    """Persist a new ProductImage row and flush to obtain its ID."""
    image = ProductImage(
        product_id=product_id,
        url=url,
        storage_key=storage_key,
        position=position,
    )
    db.add(image)
    await db.flush()
    return image


async def delete_product_image(db: AsyncSession, image: ProductImage) -> None:
    """Delete a ProductImage row and flush."""
    await db.delete(image)
    await db.flush()
