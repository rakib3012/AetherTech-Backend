"""Async repository for checkout orders, profiles, idempotency, and duplicate lookups."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.admin import AdminUser
from models.base import utc_now
from models.call_log import CallLog
from models.customer import CustomerProfile
from models.idempotency import IdempotencyKey
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from models.order_note import OrderNote
from models.order_return import OrderReturn
from models.product_variant import ProductVariant
from models.stock_ledger import StockLedger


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
    conflict_set: dict[str, Any] = {
        "name": name,
        "opt_in": opt_in,
        "deleted_at": None,
        "updated_at": now,
    }
    if dialect_name == "postgresql":
        await db.execute(
            postgresql_insert(CustomerProfile)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[CustomerProfile.phone],
                set_=conflict_set,
            )
        )
    elif dialect_name == "sqlite":
        await db.execute(
            sqlite_insert(CustomerProfile)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[CustomerProfile.phone],
                set_=conflict_set,
            )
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


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _apply_admin_order_filters[*Ts](
    stmt: Select[*Ts],
    *,
    status: str | None,
    search: str | None,
    product_id: int | None,
    ids: Sequence[int] | None,
) -> Select[*Ts]:
    stmt = stmt.where(Order.deleted_at.is_(None))
    if status:
        stmt = stmt.where(Order.status == status)
    if ids is not None:
        unique_ids = sorted(set(ids))
        if not unique_ids:
            return stmt.where(Order.id.in_([]))
        stmt = stmt.where(Order.id.in_(unique_ids))
    if product_id is not None:
        product_order_ids = (
            select(OrderItem.order_id)
            .join(ProductVariant, ProductVariant.id == OrderItem.variant_id)
            .where(ProductVariant.product_id == product_id)
        )
        stmt = stmt.where(Order.id.in_(product_order_ids))
    if search:
        pattern = f"%{_escape_like(search.strip())}%"
        stmt = stmt.where(
            or_(
                Order.order_number.ilike(pattern, escape="\\"),
                Order.name.ilike(pattern, escape="\\"),
                Order.phone.ilike(pattern, escape="\\"),
            )
        )
    return stmt


async def list_admin_orders(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    status: str | None = None,
    search: str | None = None,
    product_id: int | None = None,
) -> tuple[list[tuple[Order, int]], int]:
    """Return paginated non-deleted orders with item counts and total count."""
    item_count = (
        select(func.count(OrderItem.id))
        .where(OrderItem.order_id == Order.id)
        .correlate(Order)
        .scalar_subquery()
    )
    stmt = _apply_admin_order_filters(
        select(Order, item_count.label("item_count")).options(
            selectinload(Order.risk_assessment)
        ),
        status=status,
        search=search,
        product_id=product_id,
        ids=None,
    )
    count_stmt = _apply_admin_order_filters(
        select(func.count(Order.id)),
        status=status,
        search=search,
        product_id=product_id,
        ids=None,
    )
    total = int((await db.scalar(count_stmt)) or 0)
    rows = (
        await db.execute(
            stmt.order_by(Order.created_at.desc(), Order.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return [(row[0], int(row[1])) for row in rows], total


async def list_admin_orders_for_export(
    db: AsyncSession,
    *,
    status: str | None = None,
    search: str | None = None,
    product_id: int | None = None,
    ids: Sequence[int] | None = None,
    limit: int = 5000,
) -> list[Order]:
    """Return filtered non-deleted orders for CSV export (bounded)."""
    stmt = _apply_admin_order_filters(
        select(Order),
        status=status,
        search=search,
        product_id=product_id,
        ids=ids,
    )
    scalars = await db.scalars(
        stmt.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit)
    )
    return list(scalars.all())


async def get_order_id_by_number(db: AsyncSession, order_number: str) -> int | None:
    """Return an order id if the order number is already in use."""
    return await db.scalar(select(Order.id).where(Order.order_number == order_number))


async def get_order_by_number_for_tracking(
    db: AsyncSession,
    order_number: str,
) -> Order | None:
    """Fetch a non-deleted order by number with status history and consignment for tracking."""
    return await db.scalar(
        select(Order)
        .options(
            selectinload(Order.history),
            selectinload(Order.consignment),
        )
        .where(
            Order.order_number == order_number,
            Order.deleted_at.is_(None),
        )
    )


async def get_order_by_id(
    db: AsyncSession,
    order_id: int,
    *,
    for_update: bool = False,
    include_deleted: bool = False,
) -> Order | None:
    """Fetch one order, optionally locking it for an admin state transition."""
    stmt = select(Order).where(Order.id == order_id)
    if not include_deleted:
        stmt = stmt.where(Order.deleted_at.is_(None))
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def get_order_items(db: AsyncSession, order_id: int) -> list[OrderItem]:
    """Return the immutable item snapshots for one order."""
    scalars = await db.scalars(
        select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.id.asc())
    )
    return list(scalars.all())


async def get_order_item(db: AsyncSession, *, order_id: int, item_id: int) -> OrderItem | None:
    """Fetch one order item belonging to an order."""
    return await db.scalar(
        select(OrderItem).where(OrderItem.id == item_id, OrderItem.order_id == order_id)
    )


async def get_order_history_rows(
    db: AsyncSession,
    order_id: int,
) -> list[tuple[OrderStatusHistory, str | None]]:
    """Return status history joined with the acting admin's name."""
    rows = (
        await db.execute(
            select(OrderStatusHistory, AdminUser.name)
            .outerjoin(AdminUser, AdminUser.id == OrderStatusHistory.admin_id)
            .where(OrderStatusHistory.order_id == order_id)
            .order_by(OrderStatusHistory.created_at.asc(), OrderStatusHistory.id.asc())
        )
    ).all()
    return [(row[0], row[1]) for row in rows]


async def get_order_notes_rows(
    db: AsyncSession,
    order_id: int,
) -> list[tuple[OrderNote, str]]:
    """Return internal order notes joined with author names."""
    rows = (
        await db.execute(
            select(OrderNote, AdminUser.name)
            .join(AdminUser, AdminUser.id == OrderNote.admin_id)
            .where(OrderNote.order_id == order_id)
            .order_by(OrderNote.created_at.asc(), OrderNote.id.asc())
        )
    ).all()
    return [(row[0], str(row[1])) for row in rows]


async def get_order_returns_rows(
    db: AsyncSession,
    order_id: int,
) -> list[tuple[OrderReturn, str, OrderItem]]:
    """Return RMA records with creator names and affected order item snapshots."""
    rows = (
        await db.execute(
            select(OrderReturn, AdminUser.name, OrderItem)
            .join(AdminUser, AdminUser.id == OrderReturn.created_by)
            .join(OrderItem, OrderItem.id == OrderReturn.order_item_id)
            .where(OrderReturn.order_id == order_id)
            .order_by(OrderReturn.created_at.asc(), OrderReturn.id.asc())
        )
    ).all()
    return [(row[0], str(row[1]), row[2]) for row in rows]


async def get_order_return(
    db: AsyncSession,
    *,
    order_id: int,
    return_id: int,
    for_update: bool = False,
) -> OrderReturn | None:
    """Fetch one RMA record belonging to an order."""
    stmt = select(OrderReturn).where(
        OrderReturn.id == return_id,
        OrderReturn.order_id == order_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def create_order_note(db: AsyncSession, note: OrderNote) -> OrderNote:
    """Persist an internal order note."""
    db.add(note)
    await db.flush()
    return note


async def create_order_return(db: AsyncSession, record: OrderReturn) -> OrderReturn:
    """Persist a minimal RMA record."""
    db.add(record)
    await db.flush()
    return record


async def add_call_log(
    db: AsyncSession,
    *,
    order_id: int,
    admin_id: int,
    outcome: str,
    note: str | None,
    called_at: datetime | None = None,
) -> CallLog:
    """Persist an order confirmation call log within the caller's transaction."""
    record = CallLog(
        order_id=order_id,
        admin_id=admin_id,
        outcome=outcome,
        note=note,
        called_at=called_at or utc_now(),
    )
    db.add(record)
    await db.flush()
    return record


async def get_order_call_logs_rows(
    db: AsyncSession,
    order_id: int,
) -> list[tuple[CallLog, str]]:
    """Return confirmation call logs joined with acting staff names in chronological order."""
    rows = (
        await db.execute(
            select(CallLog, AdminUser.name)
            .join(AdminUser, AdminUser.id == CallLog.admin_id)
            .where(CallLog.order_id == order_id)
            .order_by(CallLog.called_at.asc(), CallLog.id.asc())
        )
    ).all()
    return [(row[0], str(row[1])) for row in rows]


async def count_call_logs(db: AsyncSession, order_id: int) -> int:
    """Return the number of confirmation call logs recorded for an order."""
    count = await db.scalar(
        select(func.count(CallLog.id)).where(CallLog.order_id == order_id)
    )
    return int(count or 0)


async def get_restocked_approval_ids(
    db: AsyncSession,
    *,
    order_id: int,
    approval_ids: Sequence[int],
) -> set[int]:
    """Return RMA ids whose return restock ledger entry already exists."""
    if not approval_ids:
        return set()
    scalars = await db.scalars(
        select(StockLedger.approval_id).where(
            StockLedger.order_id == order_id,
            StockLedger.reason == "return_restock",
            StockLedger.approval_id.in_(list(approval_ids)),
        )
    )
    return {int(value) for value in scalars.all() if value is not None}


async def list_customer_orders(
    db: AsyncSession,
    *,
    user_id: int,
    page: int,
    page_size: int,
) -> tuple[list[tuple[Order, int]], int]:
    """Return paginated non-deleted orders strictly owned by a logged-in customer."""
    item_count = (
        select(func.count(OrderItem.id))
        .where(OrderItem.order_id == Order.id)
        .correlate(Order)
        .scalar_subquery()
    )
    base_filter = (Order.user_id == user_id, Order.deleted_at.is_(None))
    total = int((await db.scalar(select(func.count(Order.id)).where(*base_filter))) or 0)
    rows = (
        await db.execute(
            select(Order, item_count.label("item_count"))
            .where(*base_filter)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return [(row[0], int(row[1])) for row in rows], total


async def get_customer_order_by_number(
    db: AsyncSession,
    *,
    user_id: int,
    order_number: str,
    for_update: bool = False,
) -> Order | None:
    """Fetch a non-deleted order strictly scoped to its owning logged-in customer."""
    stmt = select(Order).where(
        Order.user_id == user_id,
        Order.order_number == order_number,
        Order.deleted_at.is_(None),
    )
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def get_order_history_entries(
    db: AsyncSession,
    order_id: int,
) -> list[OrderStatusHistory]:
    """Return status history entries for an order in chronological order."""
    scalars = await db.scalars(
        select(OrderStatusHistory)
        .where(OrderStatusHistory.order_id == order_id)
        .order_by(OrderStatusHistory.created_at.asc(), OrderStatusHistory.id.asc())
    )
    return list(scalars.all())


async def get_cancel_requested_order_ids(
    db: AsyncSession,
    order_ids: Sequence[int],
    *,
    note_prefix: str = "Customer cancel request",
) -> set[int]:
    """Return order ids that have a customer-authored cancel request in status history."""
    unique_ids = sorted(set(order_ids))
    if not unique_ids:
        return set()
    pattern = f"{_escape_like(note_prefix)}%"
    scalars = await db.scalars(
        select(OrderStatusHistory.order_id)
        .where(
            OrderStatusHistory.order_id.in_(unique_ids),
            OrderStatusHistory.admin_id.is_(None),
            OrderStatusHistory.note.like(pattern, escape="\\"),
        )
        .distinct()
    )
    return {int(order_id) for order_id in scalars.all()}


async def get_order_numbers_by_ids(
    db: AsyncSession,
    order_ids: Sequence[int],
) -> dict[int, str]:
    """Batch-fetch {order_id: order_number} for the given order IDs (including soft-deleted)."""
    unique_ids = sorted(set(order_ids))
    if not unique_ids:
        return {}
    rows = (
        await db.execute(
            select(Order.id, Order.order_number).where(Order.id.in_(unique_ids))
        )
    ).all()
    return {int(row[0]): str(row[1]) for row in rows}


async def list_linked_duplicates_for_order(
    db: AsyncSession,
    order_id: int,
) -> list[Order]:
    """Return non-deleted duplicate orders linked to the given original order."""
    scalars = await db.scalars(
        select(Order)
        .where(
            Order.duplicate_of_id == order_id,
            Order.deleted_at.is_(None),
        )
        .order_by(Order.created_at.desc(), Order.id.desc())
    )
    return list(scalars.all())


async def get_phone_order_status_counts(
    db: AsyncSession,
    phone: str,
) -> dict[str, int]:
    """Return {status: count} across all non-deleted orders for a normalized phone."""
    rows = (
        await db.execute(
            select(Order.status, func.count(Order.id))
            .where(Order.phone == phone, Order.deleted_at.is_(None))
            .group_by(Order.status)
        )
    ).all()
    return {str(row[0]): int(row[1] or 0) for row in rows}
