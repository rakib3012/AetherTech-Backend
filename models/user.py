"""Customer user ORM model."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from core.constants import TRUST_LEVEL_NEW
from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.address import Address
    from models.customer_session import CustomerSession


class User(TimestampMixin, Base):
    """Registered storefront customer account (separate from admin_users)."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("length(phone) = 11", name="ck_users_phone_length"),
        CheckConstraint(
            "trust_level IN ('New', 'Trusted', 'VIP', 'Flagged')",
            name="ck_users_trust_level_valid",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str] = mapped_column(String(11), unique=True, index=True, nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), unique=True, index=True, nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    trust_level: Mapped[str] = mapped_column(
        String(20),
        default=TRUST_LEVEL_NEW,
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )

    sessions: Mapped[list[CustomerSession]] = relationship(
        "CustomerSession",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    addresses: Mapped[list[Address]] = relationship(
        "Address",
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="Address.id.asc()",
    )
