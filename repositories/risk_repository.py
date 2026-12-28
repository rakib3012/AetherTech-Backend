"""Async repository for stored risk assessments and order-history risk signal queries."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.base import utc_now
from models.order import Order
from models.order_item import OrderItem
from models.product_variant import ProductVariant
from models.risk_assessment import RiskAssessment


async def get_by_order_id(
    db: AsyncSession,
    order_id: int,
    *,
    for_update: bool = False,
) -> RiskAssessment | None:
    """Fetch the single stored risk assessment for an order."""
    stmt = select(RiskAssessment).where(RiskAssessment.order_id == order_id)
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def create_assessment(
    db: AsyncSession,
    *,
    order_id: int,
    score: int,
    band: str,
    reasons: list[dict[str, Any]],
    external_ratio: Decimal | None,
) -> RiskAssessment:
    """Insert a risk assessment row within the caller's transaction."""
    assessment = RiskAssessment(
        order_id=order_id,
        score=score,
        band=band,
        reasons=reasons,
        external_ratio=external_ratio,
    )
    db.add(assessment)
    await db.flush()
    return assessment


async def update_assessment(
    db: AsyncSession,
    assessment: RiskAssessment,
    *,
    score: int,
    band: str,
    reasons: list[dict[str, Any]],
    external_ratio: Decimal | None,
) -> RiskAssessment:
    """Update an existing risk assessment row within the caller's transaction."""
    assessment.score = score
    assessment.band = band
    assessment.reasons = reasons
    assessment.external_ratio = external_ratio
    assessment.updated_at = utc_now()
    await db.flush()
    return assessment


async def count_orders_by_phone_and_statuses(
    db: AsyncSession,
    *,
    phone: str,
    statuses: Sequence[str],
    exclude_order_id: int | None = None,
) -> int:
    """Count non-deleted orders for a phone matching any of the given statuses."""
    status_list = list(statuses)
    if not status_list:
        return 0
    stmt = select(func.count(Order.id)).where(
        Order.phone == phone,
        Order.deleted_at.is_(None),
        Order.status.in_(status_list),
    )
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    return int((await db.scalar(stmt)) or 0)


async def sum_delivered_total_by_phone(
    db: AsyncSession,
    *,
    phone: str,
    exclude_order_id: int | None = None,
) -> Decimal:
    """Return total BDT spend across non-deleted Delivered orders for a phone."""
    stmt = select(func.coalesce(func.sum(Order.total), Decimal("0.00"))).where(
        Order.phone == phone,
        Order.deleted_at.is_(None),
        Order.status == "Delivered",
    )
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    value = await db.scalar(stmt)
    if value is None:
        return Decimal("0.00")
    return Decimal(value).quantize(Decimal("0.01"))


async def count_distinct_addresses_for_phone_since(
    db: AsyncSession,
    *,
    phone: str,
    since_utc: datetime,
    exclude_order_id: int | None = None,
) -> int:
    """Count distinct normalized (trimmed, lowercased) addresses used by a phone since a time."""
    normalized_expr = func.lower(func.trim(Order.address))
    stmt = select(func.count(func.distinct(normalized_expr))).where(
        Order.phone == phone,
        Order.deleted_at.is_(None),
        Order.created_at >= since_utc,
    )
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    return int((await db.scalar(stmt)) or 0)


async def count_distinct_phones_for_address_since(
    db: AsyncSession,
    *,
    normalized_address: str,
    since_utc: datetime | None = None,
    exclude_order_id: int | None = None,
) -> int:
    """Count distinct phones that have used the same normalized address."""
    cleaned = normalized_address.strip().lower()
    if not cleaned:
        return 0
    stmt = select(func.count(func.distinct(Order.phone))).where(
        func.lower(func.trim(Order.address)) == cleaned,
        Order.deleted_at.is_(None),
    )
    if since_utc is not None:
        stmt = stmt.where(Order.created_at >= since_utc)
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    return int((await db.scalar(stmt)) or 0)


async def count_distinct_phones_for_ip_since(
    db: AsyncSession,
    *,
    ip: str,
    since_utc: datetime,
    exclude_order_id: int | None = None,
) -> int:
    """Count distinct phones placing orders from the same IP since a UTC timestamp."""
    cleaned_ip = ip.strip()
    if not cleaned_ip:
        return 0
    stmt = select(func.count(func.distinct(Order.phone))).where(
        Order.ip == cleaned_ip,
        Order.deleted_at.is_(None),
        Order.created_at >= since_utc,
    )
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    return int((await db.scalar(stmt)) or 0)


async def get_order_product_quantities(
    db: AsyncSession,
    order_id: int,
) -> list[tuple[int, int]]:
    """Return (product_id, total_qty) aggregated across variants for one order."""
    stmt = (
        select(ProductVariant.product_id, func.sum(OrderItem.qty))
        .join(ProductVariant, ProductVariant.id == OrderItem.variant_id)
        .where(OrderItem.order_id == order_id)
        .group_by(ProductVariant.product_id)
    )
    rows = (await db.execute(stmt)).all()
    return [(int(row[0]), int(row[1])) for row in rows]
