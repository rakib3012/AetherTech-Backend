"""SQLAlchemy 2.0 asynchronous database engine and session dependency."""

from collections.abc import AsyncGenerator
from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from core.config import get_settings


@lru_cache
def get_engine() -> AsyncEngine:
    """Create and cache the async SQLAlchemy engine using asyncpg."""
    settings = get_settings()
    return create_async_engine(
        settings.async_database_url,
        pool_pre_ping=True,
    )


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return a configured async_sessionmaker bound to the active AsyncEngine."""
    return async_sessionmaker(
        bind=get_engine(),
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        class_=AsyncSession,
    )


async def get_db() -> AsyncGenerator[AsyncSession]:
    """Yield an async database session and close it after the request."""
    session_factory = get_session_factory()
    async with session_factory() as db:
        yield db
