"""Async SQLAlchemy 2 repository for push_subscriptions (T29)."""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ROLE_SUPER_ADMIN
from models.admin import AdminUser
from models.base import utc_now
from models.push_subscription import PushSubscription


async def upsert_subscription(
    db: AsyncSession,
    *,
    admin_id: int,
    endpoint: str,
    keys: dict[str, str],
    user_agent: str | None,
) -> PushSubscription:
    """Atomically insert or update an admin push subscription keyed by (admin_id, endpoint)."""
    now_utc = utc_now()
    values: dict[str, Any] = {
        "admin_id": admin_id,
        "endpoint": endpoint,
        "keys": keys,
        "user_agent": user_agent,
        "created_at": now_utc,
        "updated_at": now_utc,
    }
    conflict_set: dict[str, Any] = {
        "keys": keys,
        "user_agent": user_agent,
        "updated_at": now_utc,
    }

    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        await db.execute(
            postgresql_insert(PushSubscription)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["admin_id", "endpoint"],
                set_=conflict_set,
            )
        )
    elif dialect_name == "sqlite":
        await db.execute(
            sqlite_insert(PushSubscription)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["admin_id", "endpoint"],
                set_=conflict_set,
            )
        )
    else:
        existing = await db.scalar(
            select(PushSubscription).where(
                PushSubscription.admin_id == admin_id,
                PushSubscription.endpoint == endpoint,
            )
        )
        if existing is not None:
            existing.keys = keys
            existing.user_agent = user_agent
            existing.updated_at = now_utc
            await db.flush()
            return existing

        record = PushSubscription(
            admin_id=admin_id,
            endpoint=endpoint,
            keys=keys,
            user_agent=user_agent,
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(record)
        await db.flush()
        return record

    await db.flush()
    persisted = await db.scalar(
        select(PushSubscription)
        .where(
            PushSubscription.admin_id == admin_id,
            PushSubscription.endpoint == endpoint,
        )
        .execution_options(populate_existing=True)
    )
    if persisted is None:
        raise RuntimeError("Push subscription upsert did not return a row.")
    return persisted


async def delete_subscription(
    db: AsyncSession,
    *,
    admin_id: int,
    endpoint: str,
) -> int:
    """Delete a single push subscription owned by admin_id."""
    result = cast(
        CursorResult[Any],
        await db.execute(
            delete(PushSubscription).where(
                PushSubscription.admin_id == admin_id,
                PushSubscription.endpoint == endpoint,
            )
        ),
    )
    return int(result.rowcount or 0)


async def delete_subscriptions_by_ids(
    db: AsyncSession,
    ids: list[int],
) -> int:
    """Delete expired or invalid push subscriptions by primary key list."""
    if not ids:
        return 0
    result = cast(
        CursorResult[Any],
        await db.execute(
            delete(PushSubscription).where(PushSubscription.id.in_(ids))
        ),
    )
    return int(result.rowcount or 0)


async def count_admin_subscriptions(
    db: AsyncSession,
    admin_id: int,
) -> int:
    """Return the number of active push subscriptions registered for an admin."""
    total = await db.scalar(
        select(func.count(PushSubscription.id)).where(
            PushSubscription.admin_id == admin_id
        )
    )
    return int(total or 0)


async def list_admin_subscriptions(
    db: AsyncSession,
    admin_id: int,
) -> list[PushSubscription]:
    """List all push subscriptions belonging to a specific admin."""
    rows = await db.scalars(
        select(PushSubscription)
        .where(PushSubscription.admin_id == admin_id)
        .order_by(PushSubscription.id.asc())
    )
    return list(rows.all())


async def list_all_active_admin_subscriptions(
    db: AsyncSession,
) -> list[PushSubscription]:
    """List all push subscriptions belonging to active admin users."""
    rows = await db.scalars(
        select(PushSubscription)
        .join(AdminUser, PushSubscription.admin_id == AdminUser.id)
        .where(AdminUser.is_active.is_(True))
        .order_by(PushSubscription.id.asc())
    )
    return list(rows.all())


async def list_active_super_admin_subscriptions(
    db: AsyncSession,
) -> list[PushSubscription]:
    """List all push subscriptions belonging to active Super Admin users."""
    rows = await db.scalars(
        select(PushSubscription)
        .join(AdminUser, PushSubscription.admin_id == AdminUser.id)
        .where(
            AdminUser.is_active.is_(True),
            AdminUser.role == ROLE_SUPER_ADMIN,
        )
        .order_by(PushSubscription.id.asc())
    )
    return list(rows.all())
