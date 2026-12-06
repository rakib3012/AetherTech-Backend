"""Async repository for Brand database queries."""

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.brand import Brand


async def get_brand_by_id(db: AsyncSession, brand_id: int) -> Brand | None:
    """Fetch a brand by primary key."""
    return await db.scalar(select(Brand).where(Brand.id == brand_id))


async def get_brand_by_slug(
    db: AsyncSession,
    slug: str,
    *,
    active_only: bool = False,
) -> Brand | None:
    """Fetch a brand by unique slug."""
    stmt = select(Brand).where(Brand.slug == slug)
    if active_only:
        stmt = stmt.where(Brand.is_active.is_(True))
    return await db.scalar(stmt)


async def list_brands(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Brand], int]:
    """Return paginated, filtered brands and total count."""
    stmt = select(Brand)
    count_stmt = select(func.count(Brand.id))

    if is_active is not None:
        stmt = stmt.where(Brand.is_active.is_(is_active))
        count_stmt = count_stmt.where(Brand.is_active.is_(is_active))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        search_filter = or_(
            Brand.name.ilike(pattern),
            Brand.slug.ilike(pattern),
        )
        stmt = stmt.where(search_filter)
        count_stmt = count_stmt.where(search_filter)

    total = (await db.scalar(count_stmt)) or 0
    scalars = await db.scalars(
        stmt.order_by(Brand.sort_order.asc(), Brand.name.asc(), Brand.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total


async def create_brand(
    db: AsyncSession,
    *,
    name: str,
    slug: str,
    image_url: str | None,
    is_active: bool,
    sort_order: int,
) -> Brand:
    """Persist a new Brand row and flush to obtain its ID."""
    brand = Brand(
        name=name,
        slug=slug,
        image_url=image_url,
        is_active=is_active,
        sort_order=sort_order,
    )
    db.add(brand)
    await db.flush()
    return brand


async def delete_brand(db: AsyncSession, brand: Brand) -> None:
    """Delete a Brand row and flush."""
    await db.delete(brand)
    await db.flush()
