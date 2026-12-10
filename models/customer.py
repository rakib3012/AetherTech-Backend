"""Guest-capable customer profile keyed by normalized phone number."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, TimestampMixin


class CustomerProfile(TimestampMixin, Base):
    """Order-created profile that is independent from registered customer accounts."""

    __tablename__ = "customer_profiles"
    __table_args__ = (
        CheckConstraint("length(phone) = 11", name="ck_customer_profiles_phone_length"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    phone: Mapped[str] = mapped_column(String(11), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    opt_in: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )