"""Async repository for customer user and customer session database queries."""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.customer_session import CustomerSession
from models.user import User


async def get_user_by_id(db: AsyncSession, user_id: int) -> User | None:
    """Fetch an active (non-soft-deleted) customer user by primary key."""
    return await db.scalar(select(User).where(User.id == user_id, User.deleted_at.is_(None)))


async def get_user_by_phone(db: AsyncSession, phone: str) -> User | None:
    """Fetch an active (non-soft-deleted) customer user by normalized 11-digit phone."""
    return await db.scalar(select(User).where(User.phone == phone, User.deleted_at.is_(None)))


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    """Fetch an active (non-soft-deleted) customer user by lowercase email."""
    return await db.scalar(select(User).where(User.email == email, User.deleted_at.is_(None)))


async def create_user(
    db: AsyncSession,
    *,
    name: str,
    phone: str,
    email: str | None,
    password_hash: str,
) -> User:
    """Persist a new customer user and flush to obtain its ID."""
    user = User(
        name=name,
        phone=phone,
        email=email,
        password_hash=password_hash,
    )
    db.add(user)
    await db.flush()
    return user


async def update_user_profile(
    db: AsyncSession,
    *,
    user: User,
    name: str,
    email: str | None,
) -> User:
    """Update editable customer profile fields and flush."""
    user.name = name
    user.email = email
    await db.flush()
    return user


async def create_customer_session(
    db: AsyncSession,
    *,
    user_id: int,
    jti: str,
    expires_at: datetime,
) -> CustomerSession:
    """Persist a newly issued customer session."""
    session = CustomerSession(user_id=user_id, jti=jti, expires_at=expires_at)
    db.add(session)
    await db.flush()
    return session


async def get_customer_session_by_jti(db: AsyncSession, jti: str) -> CustomerSession | None:
    """Fetch a customer session by JWT ID."""
    return await db.scalar(select(CustomerSession).where(CustomerSession.jti == jti))


async def revoke_customer_session(db: AsyncSession, *, jti: str, revoked_at: datetime) -> None:
    """Mark a customer session as revoked."""
    await db.execute(
        update(CustomerSession)
        .where(CustomerSession.jti == jti, CustomerSession.revoked_at.is_(None))
        .values(revoked_at=revoked_at)
    )
