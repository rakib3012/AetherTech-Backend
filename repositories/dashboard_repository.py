"""Async repository for Admin Dashboard order aggregate queries (T14)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.order import Order

_MONEY_QUANTUM = Decimal("0.01")


async def get_order_status_aggregates(
    db: AsyncSession,
    *,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> dict[str, tuple[int, Decimal]]:
    """Return {status: (count, total_sum)} for non-deleted orders in [start_utc, end_utc)."""
    stmt = (
        select(
            Order.status,
            func.count(Order.id),
            func.coalesce(func.sum(Order.total), 0),
        )
        .where(Order.deleted_at.is_(None))
        .group_by(Order.status)
    )
    if start_utc is not None:
        stmt = stmt.where(Order.created_at >= start_utc)
    if end_utc is not None:
        stmt = stmt.where(Order.created_at < end_utc)

    result = await db.execute(stmt)
    aggregates: dict[str, tuple[int, Decimal]] = {}
    for status_name, count_val, total_val in result.all():
        aggregates[str(status_name)] = (
            int(count_val or 0),
            Decimal(str(total_val or 0)).quantize(_MONEY_QUANTUM),
        )
    return aggregates
