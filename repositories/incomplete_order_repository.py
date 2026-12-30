"""Async SQLAlchemy 2 repository for incomplete_orders (T24)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.incomplete_order import IncompleteOrder


async def get_by_session_and_phone(
    db: AsyncSession,
    *,
    session_id: str,
    phone: str,
) -> IncompleteOrder | None:
    """Fetch an incomplete order by its unique (session_id, phone) key."""
    return await db.scalar(
        select(IncompleteOrder).where(
            IncompleteOrder.session_id == session_id,
            IncompleteOrder.phone == phone,
        )
    )


async def upsert_incomplete_order(
    db: AsyncSession,
    *,
    session_id: str,
    phone: str,
    name: str | None,
    district: str | None,
    thana: str | None,
    address: str | None,
    cart_json: list[dict[str, Any]],
    now_utc: datetime,
) -> IncompleteOrder:
    """Atomically insert or update an unconverted incomplete checkout record.

    Uses ON CONFLICT (session_id, phone) DO UPDATE ... WHERE converted_order_id IS NULL
    so an already-converted record is never re-opened by a stale capture request.
    """
    values: dict[str, Any] = {
        "session_id": session_id,
        "phone": phone,
        "name": name,
        "district": district,
        "thana": thana,
        "address": address,
        "cart": cart_json,
        "last_seen_at": now_utc,
        "created_at": now_utc,
    }
    conflict_set: dict[str, Any] = {
        "name": name,
        "district": district,
        "thana": thana,
        "address": address,
        "cart": cart_json,
        "last_seen_at": now_utc,
    }
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        await db.execute(
            postgresql_insert(IncompleteOrder)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["session_id", "phone"],
                set_=conflict_set,
                where=IncompleteOrder.converted_order_id.is_(None),
            )
        )
    elif dialect_name == "sqlite":
        await db.execute(
            sqlite_insert(IncompleteOrder)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["session_id", "phone"],
                set_=conflict_set,
                where=IncompleteOrder.converted_order_id.is_(None),
            )
        )
    else:
        existing = await get_by_session_and_phone(db, session_id=session_id, phone=phone)
        if existing is not None:
            if existing.converted_order_id is None:
                existing.name = name
                existing.district = district
                existing.thana = thana
                existing.address = address
                existing.cart = cart_json
                existing.last_seen_at = now_utc
                await db.flush()
            return existing

        record = IncompleteOrder(
            session_id=session_id,
            phone=phone,
            name=name,
            district=district,
            thana=thana,
            address=address,
            cart=cart_json,
            last_seen_at=now_utc,
            created_at=now_utc,
        )
        db.add(record)
        await db.flush()
        return record

    await db.flush()
    persisted = await db.scalar(
        select(IncompleteOrder)
        .where(
            IncompleteOrder.session_id == session_id,
            IncompleteOrder.phone == phone,
        )
        .execution_options(populate_existing=True)
    )
    if persisted is None:
        raise RuntimeError("Incomplete order upsert did not return a row.")
    return persisted


async def mark_converted_for_phone(
    db: AsyncSession,
    *,
    phone: str,
    order_id: int,
) -> int:
    """Mark all unconverted incomplete checkout rows for this phone as converted."""
    result = cast(
        CursorResult[Any],
        await db.execute(
            update(IncompleteOrder)
            .where(
                IncompleteOrder.phone == phone,
                IncompleteOrder.converted_order_id.is_(None),
            )
            .values(converted_order_id=order_id)
        ),
    )
    return int(result.rowcount or 0)


async def delete_expired_unconverted(
    db: AsyncSession,
    *,
    cutoff_utc: datetime,
) -> int:
    """Delete unconverted incomplete checkout rows older than cutoff_utc."""
    result = cast(
        CursorResult[Any],
        await db.execute(
            delete(IncompleteOrder).where(
                IncompleteOrder.converted_order_id.is_(None),
                IncompleteOrder.last_seen_at < cutoff_utc,
            )
        ),
    )
    return int(result.rowcount or 0)


async def list_unconverted_incomplete_orders(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None,
    cutoff_utc: datetime,
) -> tuple[list[IncompleteOrder], int]:
    """Return paginated unconverted incomplete checkouts within the retention window."""
    conditions = [
        IncompleteOrder.converted_order_id.is_(None),
        IncompleteOrder.last_seen_at >= cutoff_utc,
    ]
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        conditions.append(
            or_(
                IncompleteOrder.phone.ilike(pattern),
                IncompleteOrder.name.ilike(pattern),
                IncompleteOrder.district.ilike(pattern),
                IncompleteOrder.thana.ilike(pattern),
            )
        )

    total = (
        await db.scalar(select(func.count(IncompleteOrder.id)).where(*conditions))
    ) or 0
    rows = await db.scalars(
        select(IncompleteOrder)
        .where(*conditions)
        .order_by(IncompleteOrder.last_seen_at.desc(), IncompleteOrder.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(rows.all()), int(total)
