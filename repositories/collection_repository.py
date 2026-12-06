"""Async repository for Collection, CollectionProduct, and automatic product group queries."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.collection import Collection, CollectionProduct
from models.product import Product


def _visible_collection_filters(now: datetime) -> tuple[Any, ...]:
    has_active_product = exists(
        select(1)
        .select_from(CollectionProduct)
        .join(Product, Product.id == CollectionProduct.product_id)
        .where(
            CollectionProduct.collection_id == Collection.id,
            Product.is_active.is_(True),
            Product.deleted_at.is_(None),
        )
    )
    return (
        Collection.is_active.is_(True),
        or_(Collection.starts_at.is_(None), Collection.starts_at <= now),
        or_(Collection.ends_at.is_(None), Collection.ends_at >= now),
        has_active_product,
    )


async def get_collection_by_id(db: AsyncSession, collection_id: int) -> Collection | None:
    """Fetch a collection by primary key."""
    return await db.scalar(select(Collection).where(Collection.id == collection_id))


async def get_collection_by_slug(db: AsyncSession, slug: str) -> Collection | None:
    """Fetch a collection by unique slug."""
    return await db.scalar(select(Collection).where(Collection.slug == slug))


async def count_collection_products(
    db: AsyncSession,
    collection_id: int,
    *,
    active_only: bool = False,
) -> int:
    """Count non-deleted products linked to a collection."""
    stmt = (
        select(func.count(Product.id))
        .select_from(CollectionProduct)
        .join(Product, Product.id == CollectionProduct.product_id)
        .where(
            CollectionProduct.collection_id == collection_id,
            Product.deleted_at.is_(None),
        )
    )
    if active_only:
        stmt = stmt.where(Product.is_active.is_(True))
    return (await db.scalar(stmt)) or 0


async def list_admin_collections(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    is_active: bool | None = None,
    show_on_home: bool | None = None,
) -> tuple[list[tuple[Collection, int]], int]:
    """Return paginated, filtered collections with non-deleted product counts."""
    stmt = (
        select(Collection, func.count(Product.id).label("product_count"))
        .outerjoin(CollectionProduct, CollectionProduct.collection_id == Collection.id)
        .outerjoin(
            Product,
            and_(Product.id == CollectionProduct.product_id, Product.deleted_at.is_(None)),
        )
        .group_by(Collection.id)
    )
    count_stmt = select(func.count(Collection.id))

    if is_active is not None:
        stmt = stmt.where(Collection.is_active.is_(is_active))
        count_stmt = count_stmt.where(Collection.is_active.is_(is_active))
    if show_on_home is not None:
        stmt = stmt.where(Collection.show_on_home.is_(show_on_home))
        count_stmt = count_stmt.where(Collection.show_on_home.is_(show_on_home))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        search_filter = or_(
            Collection.name.ilike(pattern),
            Collection.slug.ilike(pattern),
        )
        stmt = stmt.where(search_filter)
        count_stmt = count_stmt.where(search_filter)

    total = (await db.scalar(count_stmt)) or 0
    result = await db.execute(
        stmt.order_by(
            Collection.home_position.asc(),
            Collection.created_at.desc(),
            Collection.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = [(row[0], int(row[1])) for row in result.all()]
    return rows, total


async def create_collection(
    db: AsyncSession,
    *,
    name: str,
    slug: str,
    banner_url: str | None,
    description: str | None,
    starts_at: datetime | None,
    ends_at: datetime | None,
    is_active: bool,
    show_on_home: bool,
    home_position: int,
    seo: dict[str, Any] | None,
) -> Collection:
    """Persist a new Collection row and flush to obtain its ID."""
    collection = Collection(
        name=name,
        slug=slug,
        banner_url=banner_url,
        description=description,
        starts_at=starts_at,
        ends_at=ends_at,
        is_active=is_active,
        show_on_home=show_on_home,
        home_position=home_position,
        seo=seo,
    )
    db.add(collection)
    await db.flush()
    return collection


async def delete_collection(db: AsyncSession, collection: Collection) -> None:
    """Delete a Collection row and flush."""
    await db.delete(collection)
    await db.flush()


async def get_products_by_ids(db: AsyncSession, product_ids: Sequence[int]) -> list[Product]:
    """Fetch non-deleted products matching the given IDs."""
    if not product_ids:
        return []
    scalars = await db.scalars(
        select(Product)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .where(Product.id.in_(product_ids), Product.deleted_at.is_(None))
    )
    return list(scalars.all())


async def list_collection_products(
    db: AsyncSession,
    collection_id: int,
    *,
    active_only: bool = False,
) -> list[tuple[Product, int]]:
    """Return ordered (Product, position) pairs for a collection."""
    stmt = (
        select(Product, CollectionProduct.position)
        .join(CollectionProduct, CollectionProduct.product_id == Product.id)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .where(
            CollectionProduct.collection_id == collection_id,
            Product.deleted_at.is_(None),
        )
    )
    if active_only:
        stmt = stmt.where(Product.is_active.is_(True))
    stmt = stmt.order_by(
        CollectionProduct.position.asc(),
        Product.created_at.desc(),
        Product.id.desc(),
    )
    result = await db.execute(stmt)
    return [(row[0], int(row[1])) for row in result.all()]


async def replace_collection_products(
    db: AsyncSession,
    collection_id: int,
    ordered_product_ids: Sequence[int],
) -> None:
    """Replace all collection_products rows for a collection preserving manual order."""
    await db.execute(
        delete(CollectionProduct).where(CollectionProduct.collection_id == collection_id)
    )
    await db.flush()
    for position, product_id in enumerate(ordered_product_ids):
        db.add(
            CollectionProduct(
                collection_id=collection_id,
                product_id=product_id,
                position=position,
            )
        )
    await db.flush()


async def list_visible_collections(
    db: AsyncSession,
    *,
    now: datetime,
    home_only: bool = False,
    limit: int | None = None,
) -> list[tuple[Collection, int]]:
    """Return active, in-window collections that contain at least one active product."""
    stmt = (
        select(Collection, func.count(Product.id).label("product_count"))
        .join(CollectionProduct, CollectionProduct.collection_id == Collection.id)
        .join(
            Product,
            and_(
                Product.id == CollectionProduct.product_id,
                Product.is_active.is_(True),
                Product.deleted_at.is_(None),
            ),
        )
        .where(
            Collection.is_active.is_(True),
            or_(Collection.starts_at.is_(None), Collection.starts_at <= now),
            or_(Collection.ends_at.is_(None), Collection.ends_at >= now),
        )
        .group_by(Collection.id)
        .having(func.count(Product.id) > 0)
    )
    if home_only:
        stmt = stmt.where(Collection.show_on_home.is_(True))
    stmt = stmt.order_by(
        Collection.home_position.asc(),
        Collection.created_at.desc(),
        Collection.id.desc(),
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    result = await db.execute(stmt)
    return [(row[0], int(row[1])) for row in result.all()]


async def get_visible_collection_by_slug(
    db: AsyncSession,
    *,
    slug: str,
    now: datetime,
) -> Collection | None:
    """Return an active, in-window collection by slug if it has at least one active product."""
    return await db.scalar(
        select(Collection).where(
            Collection.slug == slug,
            *_visible_collection_filters(now),
        )
    )


async def list_offer_products(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
) -> tuple[list[Product], int]:
    """Return paginated active non-deleted products with a valid offer price."""
    filters = (
        Product.is_active.is_(True),
        Product.deleted_at.is_(None),
        Product.offer_price.is_not(None),
        Product.offer_price < Product.price,
    )
    total = (await db.scalar(select(func.count(Product.id)).where(*filters))) or 0
    scalars = await db.scalars(
        select(Product)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .where(*filters)
        .order_by(Product.created_at.desc(), Product.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total


async def list_new_arrival_products(
    db: AsyncSession,
    *,
    cutoff: datetime,
    page: int,
    page_size: int,
) -> tuple[list[Product], int]:
    """Return paginated active non-deleted products created on or after cutoff."""
    filters = (
        Product.is_active.is_(True),
        Product.deleted_at.is_(None),
        Product.created_at >= cutoff,
    )
    total = (await db.scalar(select(func.count(Product.id)).where(*filters))) or 0
    scalars = await db.scalars(
        select(Product)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .where(*filters)
        .order_by(Product.created_at.desc(), Product.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total


async def list_best_selling_rank_rows(
    db: AsyncSession,
    *,
    pinned_only: bool = False,
) -> list[tuple[int, bool, datetime]]:
    """Return lightweight (id, best_selling_pin, created_at) rows for active products."""
    stmt = select(Product.id, Product.best_selling_pin, Product.created_at).where(
        Product.is_active.is_(True),
        Product.deleted_at.is_(None),
    )
    if pinned_only:
        stmt = stmt.where(Product.best_selling_pin.is_(True))
    stmt = stmt.order_by(
        Product.best_selling_pin.desc(),
        Product.created_at.desc(),
        Product.id.desc(),
    )
    result = await db.execute(stmt)
    return [(int(row[0]), bool(row[1]), row[2]) for row in result.all()]


async def list_active_products_by_ids(
    db: AsyncSession,
    product_ids: Sequence[int],
) -> list[Product]:
    """Fetch active non-deleted products with variants/images preserving product_ids order."""
    if not product_ids:
        return []
    scalars = await db.scalars(
        select(Product)
        .options(selectinload(Product.variants), selectinload(Product.images))
        .where(
            Product.id.in_(product_ids),
            Product.is_active.is_(True),
            Product.deleted_at.is_(None),
        )
    )
    products_by_id = {product.id: product for product in scalars.all()}
    return [products_by_id[pid] for pid in product_ids if pid in products_by_id]
