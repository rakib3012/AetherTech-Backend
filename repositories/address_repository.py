"""Async repository for customer saved addresses."""

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.address import Address


async def list_addresses_by_user(db: AsyncSession, user_id: int) -> list[Address]:
    """Return all saved addresses for a customer, default first."""
    scalars = await db.scalars(
        select(Address)
        .where(Address.user_id == user_id)
        .order_by(Address.is_default.desc(), Address.id.asc())
    )
    return list(scalars.all())


async def get_address_for_user(
    db: AsyncSession,
    *,
    address_id: int,
    user_id: int,
) -> Address | None:
    """Fetch a saved address strictly scoped to its owning customer."""
    return await db.scalar(
        select(Address).where(Address.id == address_id, Address.user_id == user_id)
    )


async def count_addresses_for_user(db: AsyncSession, user_id: int) -> int:
    """Return the number of saved addresses belonging to a customer."""
    return int(
        (await db.scalar(select(func.count(Address.id)).where(Address.user_id == user_id))) or 0
    )


async def clear_default_addresses(
    db: AsyncSession,
    *,
    user_id: int,
    exclude_id: int | None = None,
) -> None:
    """Clear is_default on all addresses owned by the customer (optionally excluding one)."""
    stmt = (
        update(Address)
        .where(Address.user_id == user_id, Address.is_default.is_(True))
        .values(is_default=False)
    )
    if exclude_id is not None:
        stmt = stmt.where(Address.id != exclude_id)
    await db.execute(stmt)


async def create_address(db: AsyncSession, address: Address) -> Address:
    """Persist a new saved address and flush to populate its primary key."""
    db.add(address)
    await db.flush()
    return address


async def delete_address(db: AsyncSession, address: Address) -> None:
    """Delete a saved address row."""
    await db.delete(address)
    await db.flush()


async def get_most_recent_address_for_user(
    db: AsyncSession,
    *,
    user_id: int,
    exclude_id: int | None = None,
) -> Address | None:
    """Return the most recently created address for a customer."""
    stmt = select(Address).where(Address.user_id == user_id)
    if exclude_id is not None:
        stmt = stmt.where(Address.id != exclude_id)
    stmt = stmt.order_by(Address.created_at.desc(), Address.id.desc()).limit(1)
    return await db.scalar(stmt)
