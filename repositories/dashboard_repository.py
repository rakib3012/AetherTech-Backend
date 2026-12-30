"""Async repository for Admin Dashboard order aggregate, action queue, and risk alert queries."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.blacklist import BlacklistEntry
from models.order import Order
from models.risk_assessment import RiskAssessment

_MONEY_QUANTUM = Decimal("0.01")
_ACTIONABLE_PENDING_STATUSES: tuple[str, ...] = ("Pending", "Hold")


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


async def get_pending_over_cutoff(
    db: AsyncSession,
    *,
    cutoff_utc: datetime,
    limit: int = 10,
) -> tuple[int, list[Order]]:
    """Return (total_count, oldest_orders) for non-deleted Pending orders at/before cutoff_utc."""
    base_filter = (
        Order.deleted_at.is_(None),
        Order.status == "Pending",
        Order.created_at <= cutoff_utc,
    )
    total = int((await db.scalar(select(func.count(Order.id)).where(*base_filter))) or 0)
    orders = list(
        (
            await db.scalars(
                select(Order)
                .options(selectinload(Order.risk_assessment))
                .where(*base_filter)
                .order_by(Order.created_at.asc(), Order.id.asc())
                .limit(limit)
            )
        ).all()
    )
    return total, orders


async def get_high_value_pending_orders(
    db: AsyncSession,
    *,
    min_total: Decimal,
    limit: int = 10,
) -> tuple[int, list[Order]]:
    """Return (total_count, top_orders) for non-deleted Pending/Hold orders >= min_total."""
    base_filter = (
        Order.deleted_at.is_(None),
        Order.status.in_(_ACTIONABLE_PENDING_STATUSES),
        Order.total >= min_total,
    )
    total = int((await db.scalar(select(func.count(Order.id)).where(*base_filter))) or 0)
    orders = list(
        (
            await db.scalars(
                select(Order)
                .options(selectinload(Order.risk_assessment))
                .where(*base_filter)
                .order_by(Order.total.desc(), Order.created_at.asc(), Order.id.asc())
                .limit(limit)
            )
        ).all()
    )
    return total, orders


async def get_risk_alert_counts(
    db: AsyncSession,
    *,
    min_fake_count: int = 2,
) -> tuple[int, int, int]:
    """Return (high_risk_pending, duplicate_pending, fake_suggestions)."""
    high_risk_pending = int(
        (
            await db.scalar(
                select(func.count(Order.id))
                .join(RiskAssessment, RiskAssessment.order_id == Order.id)
                .where(
                    Order.deleted_at.is_(None),
                    Order.status.in_(_ACTIONABLE_PENDING_STATUSES),
                    RiskAssessment.band == "High",
                )
            )
        )
        or 0
    )

    duplicate_pending = int(
        (
            await db.scalar(
                select(func.count(Order.id)).where(
                    Order.deleted_at.is_(None),
                    Order.status.in_(_ACTIONABLE_PENDING_STATUSES),
                    Order.duplicate_of_id.is_not(None),
                )
            )
        )
        or 0
    )

    blacklisted_phones_subq = select(BlacklistEntry.phone).where(
        BlacklistEntry.is_whitelisted.is_(False)
    )
    fake_phones_subq = (
        select(Order.phone)
        .where(
            Order.deleted_at.is_(None),
            Order.status == "Fake",
            ~Order.phone.in_(blacklisted_phones_subq),
        )
        .group_by(Order.phone)
        .having(func.count(Order.id) >= min_fake_count)
        .subquery()
    )
    fake_suggestions_count = int(
        (await db.scalar(select(func.count()).select_from(fake_phones_subq))) or 0
    )

    return (
        high_risk_pending,
        duplicate_pending,
        fake_suggestions_count,
    )
