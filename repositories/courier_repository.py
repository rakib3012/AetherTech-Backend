"""Async repository for courier consignments, events, and COD reconciliation queries."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import Select, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.admin import AdminUser
from models.consignment import Consignment
from models.courier_event import CourierEvent
from models.order import Order

FINAL_ORDER_STATUSES: tuple[str, ...] = ("Delivered", "Returned", "Cancelled", "Fake")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _to_money(value: object) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return Decimal(str(value)).quantize(Decimal("0.01"))


async def get_consignment_by_id(
    db: AsyncSession,
    consignment_id: int,
    *,
    for_update: bool = False,
    load_events: bool = False,
) -> Consignment | None:
    """Fetch a consignment by internal primary key."""
    stmt = select(Consignment).where(Consignment.id == consignment_id)
    if load_events:
        stmt = stmt.options(
            selectinload(Consignment.events),
            selectinload(Consignment.reconciled_by),
        )
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def get_consignment_by_order_id(
    db: AsyncSession,
    order_id: int,
    *,
    for_update: bool = False,
    load_events: bool = False,
) -> Consignment | None:
    """Fetch the consignment linked to an order, if any."""
    stmt = select(Consignment).where(Consignment.order_id == order_id)
    if load_events:
        stmt = stmt.options(
            selectinload(Consignment.events),
            selectinload(Consignment.reconciled_by),
        )
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def get_consignment_by_external_id(
    db: AsyncSession,
    external_consignment_id: str,
    *,
    for_update: bool = False,
) -> Consignment | None:
    """Fetch a consignment by courier-assigned consignment_id."""
    stmt = select(Consignment).where(Consignment.consignment_id == external_consignment_id)
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def get_consignment_by_tracking_code(
    db: AsyncSession,
    tracking_code: str,
    *,
    for_update: bool = False,
) -> Consignment | None:
    """Fetch a consignment by courier tracking code."""
    stmt = select(Consignment).where(Consignment.tracking_code == tracking_code)
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def get_consignment_by_order_number(
    db: AsyncSession,
    order_number: str,
    *,
    for_update: bool = False,
) -> Consignment | None:
    """Fetch a consignment by the linked order's invoice/order_number."""
    stmt = (
        select(Consignment)
        .join(Order, Order.id == Consignment.order_id)
        .where(Order.order_number == order_number, Order.deleted_at.is_(None))
    )
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def create_consignment(db: AsyncSession, consignment: Consignment) -> Consignment:
    """Persist a new consignment and flush its database id."""
    db.add(consignment)
    await db.flush()
    return consignment


async def create_courier_event(db: AsyncSession, event: CourierEvent) -> CourierEvent:
    """Persist a new courier event and flush its database id."""
    db.add(event)
    await db.flush()
    return event


async def list_events_for_consignment(
    db: AsyncSession,
    consignment_id: int,
) -> list[CourierEvent]:
    """Return all recorded courier events for a consignment in chronological order."""
    scalars = await db.scalars(
        select(CourierEvent)
        .where(CourierEvent.consignment_id == consignment_id)
        .order_by(CourierEvent.received_at.asc(), CourierEvent.id.asc())
    )
    return list(scalars.all())


async def list_active_consignments(
    db: AsyncSession,
    *,
    limit: int = 200,
) -> list[Consignment]:
    """Return consignments whose linked orders are not yet in a final status."""
    scalars = await db.scalars(
        select(Consignment)
        .join(Order, Order.id == Consignment.order_id)
        .where(
            Order.deleted_at.is_(None),
            Order.status.notin_(FINAL_ORDER_STATUSES),
        )
        .order_by(Consignment.last_synced_at.asc().nullsfirst(), Consignment.id.asc())
        .limit(limit)
    )
    return list(scalars.all())


def _apply_consignment_filters[*Ts](
    stmt: Select[*Ts],
    *,
    status_filter: str | None,
    reconciled_filter: str | None,
    search: str | None,
) -> Select[*Ts]:
    stmt = stmt.where(Order.deleted_at.is_(None))
    if status_filter:
        stmt = stmt.where(Consignment.mapped_status == status_filter)
    if reconciled_filter == "reconciled":
        stmt = stmt.where(Consignment.reconciled_at.is_not(None))
    elif reconciled_filter == "unreconciled":
        stmt = stmt.where(Consignment.reconciled_at.is_(None))
    elif reconciled_filter == "discrepancy":
        stmt = stmt.where(
            Consignment.reconciled_at.is_not(None),
            Consignment.collected_amount.is_not(None),
            Consignment.collected_amount != Consignment.cod_amount,
        )
    if search and search.strip():
        pattern = f"%{_escape_like(search.strip())}%"
        stmt = stmt.where(
            or_(
                Order.order_number.ilike(pattern, escape="\\"),
                Order.name.ilike(pattern, escape="\\"),
                Order.phone.ilike(pattern, escape="\\"),
                Consignment.consignment_id.ilike(pattern, escape="\\"),
                Consignment.tracking_code.ilike(pattern, escape="\\"),
            )
        )
    return stmt


async def list_consignments(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    status_filter: str | None = None,
    reconciled_filter: str | None = None,
    search: str | None = None,
) -> tuple[list[tuple[Consignment, Order, str | None]], int, dict[str, Decimal | int]]:
    """Return paginated consignments joined with orders/admins plus COD summary aggregates."""
    base_stmt = _apply_consignment_filters(
        select(Consignment, Order, AdminUser.name)
        .join(Order, Order.id == Consignment.order_id)
        .outerjoin(AdminUser, AdminUser.id == Consignment.reconciled_by_admin_id),
        status_filter=status_filter,
        reconciled_filter=reconciled_filter,
        search=search,
    )

    agg_stmt = _apply_consignment_filters(
        select(
            func.count(Consignment.id).label("total"),
            func.coalesce(func.sum(Consignment.cod_amount), 0).label("total_cod"),
            func.coalesce(func.sum(Consignment.collected_amount), 0).label("total_collected"),
            func.coalesce(
                func.sum(
                    case(
                        (Consignment.reconciled_at.is_(None), Consignment.cod_amount),
                        else_=0,
                    )
                ),
                0,
            ).label("pending_cod"),
            func.coalesce(
                func.sum(case((Consignment.reconciled_at.is_(None), 1), else_=0)),
                0,
            ).label("unreconciled_count"),
            func.coalesce(
                func.sum(case((Consignment.reconciled_at.is_not(None), 1), else_=0)),
                0,
            ).label("reconciled_count"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (Consignment.reconciled_at.is_not(None))
                            & (Consignment.collected_amount.is_not(None))
                            & (Consignment.collected_amount != Consignment.cod_amount),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("discrepancy_count"),
        )
        .select_from(Consignment)
        .join(Order, Order.id == Consignment.order_id),
        status_filter=status_filter,
        reconciled_filter=reconciled_filter,
        search=search,
    )
    agg_row = (await db.execute(agg_stmt)).one()
    total = int(agg_row.total or 0)
    summary: dict[str, Decimal | int] = {
        "total_cod_amount": _to_money(agg_row.total_cod),
        "total_collected_amount": _to_money(agg_row.total_collected),
        "pending_cod_amount": _to_money(agg_row.pending_cod),
        "unreconciled_count": int(agg_row.unreconciled_count or 0),
        "reconciled_count": int(agg_row.reconciled_count or 0),
        "discrepancy_count": int(agg_row.discrepancy_count or 0),
    }

    rows = (
        await db.execute(
            base_stmt.order_by(Consignment.created_at.desc(), Consignment.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return [(row[0], row[1], row[2]) for row in rows], total, summary
