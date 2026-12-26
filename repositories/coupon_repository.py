"""Async repository for Coupon and CouponRedemption persistence queries."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.coupon import Coupon
from models.coupon_redemption import CouponRedemption


async def list_coupons(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[Coupon], int]:
    """Return paginated, filtered coupons and total count."""
    filters = []
    if search:
        term = f"%{search.strip()}%"
        filters.append(or_(Coupon.name.ilike(term), Coupon.code.ilike(term)))
    if is_active is not None:
        filters.append(Coupon.is_active.is_(is_active))

    count_stmt = select(func.count(Coupon.id))
    items_stmt = select(Coupon).order_by(Coupon.id.desc())
    if filters:
        count_stmt = count_stmt.where(*filters)
        items_stmt = items_stmt.where(*filters)

    total = int((await db.scalar(count_stmt)) or 0)
    offset = (page - 1) * page_size
    result = await db.execute(items_stmt.offset(offset).limit(page_size))
    return list(result.scalars().all()), total


async def get_coupon_by_id(
    db: AsyncSession,
    coupon_id: int,
    *,
    for_update: bool = False,
) -> Coupon | None:
    """Fetch a coupon by primary key."""
    stmt = select(Coupon).where(Coupon.id == coupon_id)
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def get_coupon_by_code(
    db: AsyncSession,
    code: str,
    *,
    for_update: bool = False,
) -> Coupon | None:
    """Fetch a coupon by normalized uppercase code."""
    stmt = select(Coupon).where(Coupon.code == code)
    if for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def create_coupon(
    db: AsyncSession,
    *,
    name: str,
    code: str,
    coupon_type: str,
    value: Decimal,
    max_discount: Decimal | None,
    min_order: Decimal,
    usage_limit: int | None,
    expires_at: datetime | None,
    is_active: bool,
) -> Coupon:
    """Insert a new coupon and flush to assign its ID."""
    coupon = Coupon(
        name=name,
        code=code,
        type=coupon_type,
        value=value,
        max_discount=max_discount,
        min_order=min_order,
        usage_limit=usage_limit,
        usage_count=0,
        expires_at=expires_at,
        is_active=is_active,
    )
    db.add(coupon)
    await db.flush()
    return coupon


async def delete_coupon(db: AsyncSession, coupon: Coupon) -> None:
    """Delete a coupon row."""
    await db.delete(coupon)
    await db.flush()


async def create_coupon_redemption(
    db: AsyncSession,
    *,
    coupon_id: int,
    order_id: int,
    phone: str,
    discount_amount: Decimal,
) -> CouponRedemption:
    """Insert a coupon redemption row inside the active checkout transaction."""
    redemption = CouponRedemption(
        coupon_id=coupon_id,
        order_id=order_id,
        phone=phone,
        discount_amount=discount_amount,
    )
    db.add(redemption)
    await db.flush()
    return redemption


async def get_order_coupon_redemption(
    db: AsyncSession,
    order_id: int,
) -> tuple[str, Decimal] | None:
    """Return `(coupon_code, discount_amount)` for an order if a coupon was redeemed."""
    stmt = (
        select(Coupon.code, CouponRedemption.discount_amount)
        .join(Coupon, Coupon.id == CouponRedemption.coupon_id)
        .where(CouponRedemption.order_id == order_id)
        .limit(1)
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        return None
    return str(row[0]), Decimal(row[1])
