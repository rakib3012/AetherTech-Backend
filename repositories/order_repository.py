"""Async repository for checkout orders, profiles, idempotency, and duplicate lookups."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.base import utc_now
from models.customer import CustomerProfile
from models.idempotency import IdempotencyKey
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from models.product_variant import ProductVariant


async def get_idempotency_key(db: AsyncSession, key: str) -> IdempotencyKey | None:
    """Fetch a previously committed idempotency record."""
    return await db.get(IdempotencyKey, key)


async def create_idempotency_key(
    db: AsyncSession,
    *,
    key: str,
    request_hash: str,
) -> IdempotencyKey:
    """Insert a unique idempotency record inside the checkout transaction."""
    record = IdempotencyKey(key=key, request_hash=request_hash, response=None)
    db.add(record)
    await db.flush()
    return record


async def list_orders_for_phone_products(
    db: AsyncSession,
    *,
    phone: str,
    product_ids: Sequence[int],
    statuses: Sequence[str] | None = None,
    created_after: datetime | None = None,
) -> list[tuple[Order, int]]:
    """Return matching orders and product IDs, newest first."""
    unique_ids = sorted(set(product_ids))
    if not unique_ids:
        return []

    stmt = (
        select(Order, ProductVariant.product_id)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(ProductVariant, ProductVariant.id == OrderItem.variant_id)
        .where(
            Order.phone == phone,
            Order.deleted_at.is_(None),
            ProductVariant.product_id.in_(unique_ids),
        )
        .order_by(Order.created_at.desc(), Order.id.desc())
    )
    if statuses is not None:
        stmt = stmt.where(Order.status.in_(list(statuses)))
    if created_after is not None:
        stmt = stmt.where(Order.created_at >= created_after)

    rows = (await db.execute(stmt)).all()
    return [(row[0], int(row[1])) for row in rows]


async def upsert_customer_profile(
    db: AsyncSession,
    *,
    phone: str,
    name: str,
    opt_in: bool,
) -> CustomerProfile:
    """Create or refresh a guest-capable customer profile by normalized phone."""
    now = utc_now()
    values: dict[str, Any] = {
        "phone": phone,
        "name": name,
        "opt_in": opt_in,
        "deleted_at": None,
        "created_at": now,
        "updated_at": now,
    }
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        statement = postgresql_insert(CustomerProfile).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[CustomerProfile.phone],
            set_={
                "name": name,
                "opt_in": opt_in,
                "deleted_at": None,
                "updated_at": now,
            },
        )
    elif dialect_name == "sqlite":
        statement = sqlite_insert(CustomerProfile).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[CustomerProfile.phone],
            set_={
                "name": name,
                "opt_in": opt_in,
                "deleted_at": None,
                "updated_at": now,
            },
        )
    else:
        profile = await db.scalar(
            select(CustomerProfile).where(CustomerProfile.phone == phone).with_for_update()
        )
        if profile is not None:
            profile.name = name
            profile.opt_in = opt_in
            profile.deleted_at = None
            await db.flush()
            return profile
        profile = CustomerProfile(phone=phone, name=name, opt_in=opt_in)
        db.add(profile)
        await db.flush()
        return profile

    await db.execute(statement)
    profile = await db.scalar(
        select(CustomerProfile)
        .where(CustomerProfile.phone == phone)
        .execution_options(populate_existing=True)
    )
    if profile is None:
        raise RuntimeError("Customer profile upsert did not return a row.")
    return profile


async def create_order(db: AsyncSession, order: Order) -> Order:
    """Persist an Order and flush its database identifier."""
    db.add(order)
    await db.flush()
    return order


async def create_order_item(db: AsyncSession, item: OrderItem) -> OrderItem:
    """Persist one checkout-time order item snapshot."""
    db.add(item)
    await db.flush()
    return item


async def create_status_history(
    db: AsyncSession,
    history: OrderStatusHistory,
) -> OrderStatusHistory:
    """Persist an order status history entry."""
    db.add(history)
    await db.flush()
    return history
