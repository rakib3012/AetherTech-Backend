"""Minimal RMA record for an order item (does not change order status)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.admin import AdminUser
    from models.order import Order
    from models.order_item import OrderItem

_VALID_REASONS = (
    "'doa', 'wrong_item', 'changed_mind', 'warranty_claim', 'other'"
)
_VALID_OUTCOMES = "'replaced', 'refunded', 'rejected', 'pending'"


class OrderReturn(TimestampMixin, Base):
    """RMA record for one affected order item; order status is never changed here."""

    __tablename__ = "order_returns"
    __table_args__ = (
        CheckConstraint(
            f"reason IN ({_VALID_REASONS})",
            name="ck_order_returns_reason_valid",
        ),
        CheckConstraint(
            f"outcome IN ({_VALID_OUTCOMES})",
            name="ck_order_returns_outcome_valid",
        ),
        Index("ix_order_returns_order_created", "order_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    order_item_id: Mapped[int] = mapped_column(
        ForeignKey("order_items.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    created_by: Mapped[int] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )

    order: Mapped[Order] = relationship("Order", back_populates="returns")
    order_item: Mapped[OrderItem] = relationship("OrderItem")
    creator: Mapped[AdminUser] = relationship("AdminUser")
