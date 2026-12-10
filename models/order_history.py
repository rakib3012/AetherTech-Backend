 
"""Order status history model for the placed-order timeline."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, utc_now

if TYPE_CHECKING:
    from models.admin import AdminUser
    from models.order import Order

_VALID_STATUSES = (
    "'Pending', 'Confirmed', 'Hold', 'Cancelled', 'Fake', "
    "'Sent to courier', 'Shipped', 'Delivered', 'Returned'"
)


class OrderStatusHistory(Base):
    """One immutable order state transition, including the initial placement."""

    __tablename__ = "order_status_history"
    __table_args__ = (
        CheckConstraint(
            f"to_status IN ({_VALID_STATUSES})",
            name="ck_order_status_history_to_status_valid",
        ),
        CheckConstraint(
            f"from_status IS NULL OR from_status IN ({_VALID_STATUSES})",
            name="ck_order_status_history_from_status_valid",
        ),
        Index("ix_order_status_history_order_created", "order_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"),
        index=True,
        nullable=True,
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    order: Mapped[Order] = relationship("Order", back_populates="history")
    admin: Mapped[AdminUser | None] = relationship("AdminUser")