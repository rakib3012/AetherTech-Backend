"""Async repository for Product and ProductVariant database queries."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import String, cast, exists, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.collection import Collection, CollectionProduct
from models.product import Product
from models.product_image import ProductImage
from models.product_variant import ProductVariant
from repositories import inventory_repository


def _storefront_search_filter(db: AsyncSession, query: str) -> Any:
    """Build PostgreSQL full-text/trigram search, with a SQLite test fallback."""
    if db.get_bind().dialect.name == "postgresql":
        search_vector = _storefront_search_vector()
        search_query = func.plainto_tsquery(literal_column("'simple'"), query)
        return or_(
            search_vector.op("@@")(search_query),
            Product.name.op("%")(query),
            Product.slug.op("%")(query),
            Product.variants.any(ProductVariant.sku.op("%")(query)),
        )
    pattern = f"%{query}%"
    return or_(
        Product.name.ilike(pattern),
        Product.slug.ilike(pattern),
        Product.variants.any(ProductVariant.sku.ilike(pattern)),
    )


def _storefront_search_order(db: AsyncSession, query: str) -> Any | None:
    if db.get_bind().dialect.name != "postgresql":
        return None
    search_vector = _storefront_search_vector()
    search_query = func.plainto_tsquery(literal_column("'simple'"), query)
    return (
        func.ts_rank(search_vector, search_query)
        + func.greatest(
            func.similarity(Product.name, query),
            func.similarity(Product.slug, query),
        )
    ).desc()


def _storefront_search_vector() -> Any:
    search_text = (
        func.coalesce(Product.name, literal_column("''"))
        + literal_column("' '")
        + func.coalesce(Product.slug, literal_column("''"))
        + literal_column("' '")
        + func.coalesce(Product.short_description, literal_column("''"))
    )
    return func.to_tsvector(literal_column("'simple'"), search_text)


async def list_storefront_products(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
    price_min: Decimal | None = None,
    price_max: Decimal | None = None,
    specs: Sequence[tuple[str, str]] = (),
    in_stock: bool | None = None,
    offer: bool | None = None,
    collection_id: int | None = None,
    sort: str = "newest",
) -> tuple[list[Product], int]:
    """Return paginated active, non-deleted products with public filters applied."""
    filters: list[Any] = [
        Product.is_active.is_(True),
        Product.deleted_at.is_(None),
        exists(
            select(1).where(
                ProductVariant.product_id == Product.id,
                ProductVariant.is_active.is_(True),
            )
        ),
    ]
    if category_id is not None:
        filters.append(Product.category_id == category_id)
    if brand_id is not None:
        filters.append(Product.brand_id == brand_id)

    effective_price = func.coalesce(Product.offer_price, Product.price)
    if price_min is not None:
        filters.append(effective_price >= price_min)
    if price_max is not None:
        filters.append(effective_price <= price_max)

    for key, value in specs:
        string_value = cast(Product.specs[key].as_string(), String) == value
        if value.lower() in {"true", "false"}:
            boolean_value = Product.specs[key].as_boolean().is_(value.lower() == "true")
            filters.append(or_(string_value, boolean_value))
        else:
            filters.append(string_value)

    if in_stock is not None:
        reservations = inventory_repository.active_reserved_qty_subquery(db)
        available = ProductVariant.stock - func.coalesce(reservations.c.reserved_qty, 0)
        variant_in_stock = exists(
            select(1)
            .select_from(ProductVariant)
            .outerjoin(reservations, reservations.c.variant_id == ProductVariant.id)
            .where(
                ProductVariant.product_id == Product.id,
                ProductVariant.is_active.is_(True),
                or_(ProductVariant.track_stock.is_(False), available > 0),
            )
        )
        filters.append(variant_in_stock if in_stock else ~variant_in_stock)

    if offer is True:
        filters.extend(
            [Product.offer_price.is_not(None), Product.offer_price < Product.price]
        )
    elif offer is False:
        filters.append(or_(Product.offer_price.is_(None), Product.offer_price >= Product.price))

    if collection_id is not None:
        now_expr = inventory_repository.db_utc_now_expr(db)
        filters.append(
            exists(
                select(1)
                .select_from(CollectionProduct)
                .join(Collection, Collection.id == CollectionProduct.collection_id)
                .where(
                    CollectionProduct.product_id == Product.id,
                    Collection.id == collection_id,
                    Collection.is_active.is_(True),
                    or_(Collection.starts_at.is_(None), Collection.starts_at <= now_expr),
                    or_(Collection.ends_at.is_(None), Collection.ends_at >= now_expr),
                )
            )
        )

    clean_search = search.strip() if search and search.strip() else None
    if clean_search:
        filters.append(_storefront_search_filter(db, clean_search))

    total = (await db.scalar(select(func.count(Product.id)).where(*filters))) or 0
    stmt = (
        select(Product)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .where(*filters)
    )

    search_order = (
        _storefront_search_order(db, clean_search) if clean_search is not None else None
    )
    if search_order is not None:
        stmt = stmt.order_by(search_order)

    if sort == "price_asc":
        stmt = stmt.order_by(effective_price.asc(), Product.id.asc())
    elif sort == "price_desc":
        stmt = stmt.order_by(effective_price.desc(), Product.id.desc())
    elif sort == "popular":
        stmt = stmt.order_by(
            Product.best_selling_pin.desc(),
            Product.created_at.desc(),
            Product.id.desc(),
        )
    else:
        stmt = stmt.order_by(Product.created_at.desc(), Product.id.desc())

    scalars = await db.scalars(
        stmt.offset((page - 1) * page_size).limit(page_size)
    )
    return list(scalars.all()), total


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
