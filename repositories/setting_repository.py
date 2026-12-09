"""Async repository for key-value Setting database queries."""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.setting import Setting


async def get_setting(db: AsyncSession, key: str) -> Setting | None:
    """Fetch a setting row by key."""
    return await db.scalar(select(Setting).where(Setting.key == key))


async def get_settings_map(db: AsyncSession, keys: Sequence[str]) -> dict[str, Any]:
    """Fetch setting values keyed by setting name for the given keys."""
    if not keys:
        return {}
    scalars = await db.scalars(select(Setting).where(Setting.key.in_(keys)))
    return {setting.key: setting.value for setting in scalars.all()}


async def upsert_setting(db: AsyncSession, *, key: str, value: Any) -> Setting:
    """Create or update a setting row and flush."""
    setting = await get_setting(db, key)
    if setting is None:
        setting = Setting(key=key, value=value)
        db.add(setting)
    else:
        setting.value = value
    await db.flush()
    return setting


async def ensure_default_settings(db: AsyncSession, defaults: Mapping[str, Any]) -> None:
    """Insert missing default settings without overwriting existing configured values."""
    if not defaults:
        return
    existing_keys = set(
        (await db.scalars(select(Setting.key).where(Setting.key.in_(list(defaults.keys()))))).all()
    )
    for key, value in defaults.items():
        if key not in existing_keys:
            db.add(Setting(key=key, value=value))
    await db.flush()
