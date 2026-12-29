"""Async repository for blacklist/whitelist entries, flagged orders, and fake suggestions."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.admin import AdminUser
from models.base import utc_now
from models.blacklist import BlacklistEntry
from models.order import Order
from models.risk_assessment import RiskAssessment


async def get_by_phone(db: AsyncSession, phone: str) -> BlacklistEntry | None:
    """Fetch a blacklist or whitelist entry by normalized 11-digit phone."""
    return await db.scalar(select(BlacklistEntry).where(BlacklistEntry.phone == phone))


async def get_by_id(db: AsyncSession, entry_id: int) -> BlacklistEntry | None:
    """Fetch a blacklist or whitelist entry by primary key."""
    return await db.scalar(select(BlacklistEntry).where(BlacklistEntry.id == entry_id))


async def list_entries(
    db: AsyncSession,
    *,
    is_whitelisted: bool,
    page: int,
    page_size: int,
    search: str | None = None,
) -> tuple[list[tuple[BlacklistEntry, str | None]], int]:
    """Return paginated blacklist or whitelist entries joined with AdminUser.name."""
    base_filter: list[ColumnElement[bool]] = [BlacklistEntry.is_whitelisted.is_(is_whitelisted)]
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        base_filter.append(
            or_(
                BlacklistEntry.phone.ilike(pattern),
                BlacklistEntry.reason.ilike(pattern),
            )
        )

    count_stmt = select(func.count(BlacklistEntry.id)).where(*base_filter)
    total = int((await db.scalar(count_stmt)) or 0)

    stmt = (
        select(BlacklistEntry, AdminUser.name)
        .outerjoin(AdminUser, AdminUser.id == BlacklistEntry.added_by)
        .where(*base_filter)
        .order_by(BlacklistEntry.created_at.desc(), BlacklistEntry.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(stmt)).all()
    return [(row[0], row[1]) for row in rows], total


async def create_or_update_entry(
    db: AsyncSession,
    *,
    phone: str,
    is_whitelisted: bool,
    reason: str,
    added_by: int,
) -> tuple[BlacklistEntry, dict[str, Any] | None]:
    """Upsert a phone entry, returning (entry, previous_state_or_None) for audit logging."""
    existing = await db.scalar(
        select(BlacklistEntry).where(BlacklistEntry.phone == phone).with_for_update()
    )
    if existing is not None:
        previous_state: dict[str, Any] = {
            "id": existing.id,
            "phone": existing.phone,
            "is_whitelisted": existing.is_whitelisted,
            "reason": existing.reason,
            "added_by": existing.added_by,
        }
        existing.is_whitelisted = is_whitelisted
        existing.reason = reason
        existing.added_by = added_by
        existing.updated_at = utc_now()
        await db.flush()
        return existing, previous_state

    entry = BlacklistEntry(
        phone=phone,
        is_whitelisted=is_whitelisted,
        reason=reason,
        added_by=added_by,
    )
    db.add(entry)
    await db.flush()
    return entry, None


async def delete_entry(db: AsyncSession, entry: BlacklistEntry) -> None:
    """Remove a blacklist or whitelist entry within the caller's transaction."""
    await db.delete(entry)
    await db.flush()


async def list_flagged_orders(
    db: AsyncSession,
    *,
    band: str | None,
    page: int,
    page_size: int,
    search: str | None = None,
) -> tuple[list[tuple[Order, RiskAssessment]], int]:
    """Return paginated non-deleted orders joined with RiskAssessment filtered by risk band."""
    filters: list[ColumnElement[bool]] = [Order.deleted_at.is_(None)]
    if band is not None:
        filters.append(RiskAssessment.band == band)
    else:
        filters.append(RiskAssessment.band.in_(("High", "Medium")))

    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                Order.order_number.ilike(pattern),
                Order.name.ilike(pattern),
                Order.phone.ilike(pattern),
            )
        )

    count_stmt = (
        select(func.count(Order.id))
        .join(RiskAssessment, RiskAssessment.order_id == Order.id)
        .where(*filters)
    )
    total = int((await db.scalar(count_stmt)) or 0)

    stmt = (
        select(Order, RiskAssessment)
        .join(RiskAssessment, RiskAssessment.order_id == Order.id)
        .where(*filters)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(stmt)).all()
    return [(row[0], row[1]) for row in rows], total


async def list_fake_blacklist_suggestions(
    db: AsyncSession,
    *,
    min_fake_count: int,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Aggregate phones with >= min_fake_count Fake orders that are not already blacklisted."""
    blacklisted_phones_subq = select(BlacklistEntry.phone).where(
        BlacklistEntry.is_whitelisted.is_(False)
    )
    fake_count_expr = func.count(Order.id)
    last_fake_expr = func.max(Order.created_at)

    agg_stmt = (
        select(
            Order.phone,
            fake_count_expr.label("fake_count"),
            last_fake_expr.label("last_fake_at"),
        )
        .where(
            Order.deleted_at.is_(None),
            Order.status == "Fake",
            ~Order.phone.in_(blacklisted_phones_subq),
        )
        .group_by(Order.phone)
        .having(fake_count_expr >= min_fake_count)
        .order_by(fake_count_expr.desc(), last_fake_expr.desc(), Order.phone.asc())
        .limit(limit)
    )
    agg_rows = (await db.execute(agg_stmt)).all()
    if not agg_rows:
        return []

    phones = [str(row[0]) for row in agg_rows]
    latest_orders_stmt = (
        select(Order.phone, Order.name)
        .where(
            Order.deleted_at.is_(None),
            Order.status == "Fake",
            Order.phone.in_(phones),
        )
        .order_by(Order.created_at.desc(), Order.id.desc())
    )
    latest_name_by_phone: dict[str, str] = {}
    for phone_val, name_val in (await db.execute(latest_orders_stmt)).all():
        latest_name_by_phone.setdefault(str(phone_val), str(name_val))

    suggestions: list[dict[str, Any]] = []
    for phone_val, fake_count_val, last_fake_at_val in agg_rows:
        phone_str = str(phone_val)
        last_fake_dt: datetime = last_fake_at_val
        suggestions.append(
            {
                "phone": phone_str,
                "latest_name": latest_name_by_phone.get(phone_str, ""),
                "fake_count": int(fake_count_val),
                "last_fake_at": last_fake_dt,
            }
        )
    return suggestions
