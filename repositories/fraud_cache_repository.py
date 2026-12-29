"""Async SQLAlchemy 2 repository for the database-backed fraud_check_cache table."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.fraud_check_cache import FraudCheckCache


def hash_phone_for_cache(phone: str) -> str:
    """Return the SHA-256 hex digest of a normalized phone number for cache lookup."""
    return hashlib.sha256(phone.strip().encode("utf-8")).hexdigest()


async def get_by_phone_hash(
    db: AsyncSession,
    phone_hash: str,
) -> FraudCheckCache | None:
    """Fetch a cached fraud check row by SHA-256 phone hash."""
    return await db.scalar(
        select(FraudCheckCache).where(FraudCheckCache.phone_hash == phone_hash)
    )


async def upsert_cache(
    db: AsyncSession,
    *,
    phone_hash: str,
    result: dict[str, Any],
    fetched_at: datetime,
) -> FraudCheckCache:
    """Atomically insert or update a fraud_check_cache row within the caller's transaction."""
    values: dict[str, Any] = {
        "phone_hash": phone_hash,
        "result": result,
        "fetched_at": fetched_at,
    }
    conflict_set: dict[str, Any] = {
        "result": result,
        "fetched_at": fetched_at,
    }
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        await db.execute(
            postgresql_insert(FraudCheckCache)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["phone_hash"],
                set_=conflict_set,
            )
        )
    elif dialect_name == "sqlite":
        await db.execute(
            sqlite_insert(FraudCheckCache)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["phone_hash"],
                set_=conflict_set,
            )
        )
    else:
        existing = await get_by_phone_hash(db, phone_hash)
        if existing is not None:
            existing.result = result
            existing.fetched_at = fetched_at
            await db.flush()
            return existing

        entry = FraudCheckCache(
            phone_hash=phone_hash,
            result=result,
            fetched_at=fetched_at,
        )
        db.add(entry)
        await db.flush()
        return entry

    await db.flush()
    persisted = await db.scalar(
        select(FraudCheckCache)
        .where(FraudCheckCache.phone_hash == phone_hash)
        .execution_options(populate_existing=True)
    )
    if persisted is None:
        raise RuntimeError("Fraud check cache upsert did not return a row.")
    return persisted
