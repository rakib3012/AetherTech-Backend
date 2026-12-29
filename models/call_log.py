"""Call confirmation log ORM model for high-value and staff verification calls."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, utc_now

if TYPE_CHECKING:
    from models.admin import AdminUser
    from models.order import Order


class CallLog(Base):
    """One immutable confirmation call log entry recorded by staff on an order."""

    __tablename__ = "call_logs"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('confirmed', 'no_answer', 'unreachable', "
            "'callback_requested', 'cancelled_by_customer', 'wrong_number')",
            name="ck_call_logs_outcome_valid",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    called_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        index=True,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    order: Mapped[Order] = relationship("Order", back_populates="call_logs")
    admin: Mapped[AdminUser] = relationship("AdminUser")
