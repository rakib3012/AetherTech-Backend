"""Async pytest fixtures and test factories for backend auth and RBAC suites."""

import os
from collections.abc import AsyncGenerator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

# Set isolated test environment before importing application settings/database.
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("JWT_CUSTOMER_SECRET", "test-customer-secret-key-min-32-chars")
os.environ.setdefault("JWT_ADMIN_SECRET", "test-admin-secret-key-min-32-chars-ok")
os.environ.setdefault("CSRF_SECRET", "test-csrf-secret-key-min-32-chars-only")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("COOKIE_DOMAIN", "")
os.environ.setdefault("COOKIE_SECURE", "false")
os.environ.setdefault("SEED_ON_STARTUP", "false")
os.environ["FIRST_SUPER_ADMIN_EMAIL"] = ""
os.environ["FIRST_SUPER_ADMIN_PASSWORD"] = ""

from core.config import Settings, get_settings  # noqa: E402
from core.constants import ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN  # noqa: E402
from core.database import get_db  # noqa: E402
from core.security import hash_password, rate_limiter  # noqa: E402
from main import create_app  # noqa: E402
from models import Base  # noqa: E402
from models.admin import AdminUser  # noqa: E402
from models.user import User  # noqa: E402
from services import auth_service, settings_service  # noqa: E402


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """Use asyncio backend for anyio async tests."""
    return "asyncio"


def _build_test_engine() -> AsyncEngine:
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if test_db_url:
        if test_db_url.startswith("postgresql+psycopg2://"):
            test_db_url = test_db_url.replace(
                "postgresql+psycopg2://", "postgresql+asyncpg://", 1
            )
        elif test_db_url.startswith("postgresql://"):
            test_db_url = test_db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return create_async_engine(test_db_url, pool_pre_ping=True)

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: object, _record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


@pytest.fixture()
async def db_session() -> AsyncGenerator[AsyncSession]:
    """Provide an isolated clean async database session per test."""
    engine = _build_test_engine()
    async with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    testing_session_local = async_sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    async with testing_session_local() as db:
        await auth_service.seed_rbac_and_super_admin(db, get_settings())
        yield db

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture()
def test_settings() -> Settings:
    """Provide deterministic settings for tests."""
    get_settings.cache_clear()
    return get_settings()


@pytest.fixture()
async def client(
    db_session: AsyncSession,
    test_settings: Settings,
) -> AsyncGenerator[AsyncClient]:
    """Create an async httpx client wired to the test AsyncSession and settings."""
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: test_settings
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
    app.dependency_overrides.clear()
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()


async def make_customer(
    db: AsyncSession,
    *,
    name: str = "Test Customer",
    phone: str = "01711111111",
    email: str | None = "customer@example.com",
    password: str = "StrongPass123!",
    is_active: bool = True,
) -> User:
    """Create and persist a customer user for async tests."""
    user = User(
        name=name,
        phone=phone,
        email=email,
        password_hash=hash_password(password),
        is_active=is_active,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def make_admin(
    db: AsyncSession,
    *,
    name: str = "Staff User",
    email: str = "staff@aethertech.local",
    password: str = "AdminPass123!",
    role: str = ROLE_ADMIN,
    is_active: bool = True,
) -> AdminUser:
    """Create and persist an admin user for async tests."""
    admin = AdminUser(
        name=name,
        email=email,
        password_hash=hash_password(password),
        role=role,
        is_active=is_active,
    )
    db.add(admin)
    await db.commit()
    await db.refresh(admin)
    return admin


__all__ = [
    "ROLE_ADMIN",
    "ROLE_OPERATOR",
    "ROLE_SUPER_ADMIN",
    "make_admin",
    "make_customer",
]
