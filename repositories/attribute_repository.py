"""Async repository for AttributeDef database queries."""

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.attribute import AttributeDef
from models.category import Category


async def get_attribute_def_by_id(db: AsyncSession, attribute_id: int) -> AttributeDef | None:
    """Fetch an attribute definition by primary key."""
    return await db.scalar(select(AttributeDef).where(AttributeDef.id == attribute_id))


async def get_attribute_def_by_category_and_key(
    db: AsyncSession,
    category_id: int,
    key: str,
) -> AttributeDef | None:
    """Fetch an attribute definition by (category_id, key)."""
    return await db.scalar(
        select(AttributeDef).where(
            AttributeDef.category_id == category_id,
            AttributeDef.key == key,
        )
    )


async def list_attribute_defs(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    category_id: int | None = None,
    category_slug: str | None = None,
    is_filterable: bool | None = None,
    search: str | None = None,
    active_category_only: bool = False,
) -> tuple[list[AttributeDef], int]:
    """Return paginated, filtered attribute definitions and total count."""
    stmt = select(AttributeDef)
    count_stmt = select(func.count(AttributeDef.id))

    if active_category_only or category_slug is not None:
        stmt = stmt.join(Category, AttributeDef.category_id == Category.id)
        count_stmt = count_stmt.join(Category, AttributeDef.category_id == Category.id)
        if active_category_only:
            stmt = stmt.where(Category.is_active.is_(True))
            count_stmt = count_stmt.where(Category.is_active.is_(True))
        if category_slug is not None:
            stmt = stmt.where(Category.slug == category_slug)
            count_stmt = count_stmt.where(Category.slug == category_slug)

    if category_id is not None:
        stmt = stmt.where(AttributeDef.category_id == category_id)
        count_stmt = count_stmt.where(AttributeDef.category_id == category_id)
    if is_filterable is not None:
        stmt = stmt.where(AttributeDef.is_filterable.is_(is_filterable))
        count_stmt = count_stmt.where(AttributeDef.is_filterable.is_(is_filterable))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        search_filter = or_(
            AttributeDef.key.ilike(pattern),
            AttributeDef.label.ilike(pattern),
        )
        stmt = stmt.where(search_filter)
        count_stmt = count_stmt.where(search_filter)

    total = (await db.scalar(count_stmt)) or 0
    scalars = await db.scalars(
        stmt.order_by(
            AttributeDef.sort_order.asc(),
            AttributeDef.label.asc(),
            AttributeDef.id.asc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total


async def list_attribute_defs_for_category(
    db: AsyncSession,
    *,
    category_id: int,
    is_filterable: bool | None = None,
) -> list[AttributeDef]:
    """Return ordered attribute definitions for a single category."""
    stmt = select(AttributeDef).where(AttributeDef.category_id == category_id)
    if is_filterable is not None:
        stmt = stmt.where(AttributeDef.is_filterable.is_(is_filterable))
    scalars = await db.scalars(
        stmt.order_by(
            AttributeDef.sort_order.asc(),
            AttributeDef.label.asc(),
            AttributeDef.id.asc(),
        )
    )
    return list(scalars.all())


async def create_attribute_def(
    db: AsyncSession,
    *,
    category_id: int,
    key: str,
    label: str,
    attr_type: str,
    unit: str | None,
    options: list[str] | None,
    is_filterable: bool,
    sort_order: int,
) -> AttributeDef:
    """Persist a new AttributeDef row and flush to obtain its ID."""
    attribute_def = AttributeDef(
        category_id=category_id,
        key=key,
        label=label,
        type=attr_type,
        unit=unit,
        options=options,
        is_filterable=is_filterable,
        sort_order=sort_order,
    )
    db.add(attribute_def)
    await db.flush()
    return attribute_def


async def delete_attribute_def(db: AsyncSession, attribute_def: AttributeDef) -> None:
    """Delete an AttributeDef row and flush."""
    await db.delete(attribute_def)
    await db.flush()
