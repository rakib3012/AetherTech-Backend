"""Async repository for Category database queries."""

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.category import Category


async def get_category_by_id(db: AsyncSession, category_id: int) -> Category | None:
    """Fetch a category by primary key."""
    return await db.scalar(select(Category).where(Category.id == category_id))


async def get_category_by_slug(
    db: AsyncSession,
    slug: str,
    *,
    active_only: bool = False,
) -> Category | None:
    """Fetch a category by unique slug."""
    stmt = select(Category).where(Category.slug == slug)
    if active_only:
        stmt = stmt.where(Category.is_active.is_(True))
    return await db.scalar(stmt)


async def list_categories(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    parent_id: int | None = None,
    is_active: bool | None = None,
) -> tuple[list[Category], int]:
    """Return paginated, filtered categories and total count."""
    stmt = select(Category)
    count_stmt = select(func.count(Category.id))

    if parent_id is not None:
        stmt = stmt.where(Category.parent_id == parent_id)
        count_stmt = count_stmt.where(Category.parent_id == parent_id)
    if is_active is not None:
        stmt = stmt.where(Category.is_active.is_(is_active))
        count_stmt = count_stmt.where(Category.is_active.is_(is_active))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        search_filter = or_(
            Category.name.ilike(pattern),
            Category.slug.ilike(pattern),
        )
        stmt = stmt.where(search_filter)
        count_stmt = count_stmt.where(search_filter)

    total = (await db.scalar(count_stmt)) or 0
    scalars = await db.scalars(
        stmt.order_by(Category.sort_order.asc(), Category.name.asc(), Category.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total


async def list_active_categories(db: AsyncSession) -> list[Category]:
    """Return all active categories ordered by sort_order and name."""
    scalars = await db.scalars(
        select(Category)
        .where(Category.is_active.is_(True))
        .order_by(Category.sort_order.asc(), Category.name.asc(), Category.id.asc())
    )
    return list(scalars.all())


async def has_children(db: AsyncSession, category_id: int) -> bool:
    """Return True if any category references category_id as its parent."""
    child_id = await db.scalar(
        select(Category.id).where(Category.parent_id == category_id).limit(1)
    )
    return child_id is not None


async def create_category(
    db: AsyncSession,
    *,
    parent_id: int | None,
    name: str,
    slug: str,
    image_url: str | None,
    is_active: bool,
    sort_order: int,
) -> Category:
    """Persist a new Category row and flush to obtain its ID."""
    category = Category(
        parent_id=parent_id,
        name=name,
        slug=slug,
        image_url=image_url,
        is_active=is_active,
        sort_order=sort_order,
    )
    db.add(category)
    await db.flush()
    return category


async def delete_category(db: AsyncSession, category: Category) -> None:
    """Delete a Category row and flush."""
    await db.delete(category)
    await db.flush()
