"""Consignment ORM model tracking Steadfast courier bookings and COD reconciliation."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.admin import AdminUser
    from models.courier_event import CourierEvent
    from models.order import Order


class Consignment(TimestampMixin, Base):
    """Courier consignment linked 1:1 with a confirmed order."""

    __tablename__ = "consignments"
    __table_args__ = (
        CheckConstraint("cod_amount >= 0", name="ck_consignments_cod_amount_nonneg"),
        CheckConstraint(
            "collected_amount IS NULL OR collected_amount >= 0",
            name="ck_consignments_collected_amount_nonneg",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"),
        unique=True,
        index=True,
        nullable=False,
    )
    courier: Mapped[str] = mapped_column(String(32), default="steadfast", nullable=False)
    consignment_id: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        nullable=False,
    )
    tracking_code: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    raw_status: Mapped[str] = mapped_column(String(64), nullable=False)
    mapped_status: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    cod_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    collected_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )
    reconciled_by_admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    reconciliation_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    order: Mapped[Order] = relationship("Order", back_populates="consignment")
    reconciled_by: Mapped[AdminUser | None] = relationship("AdminUser")
    events: Mapped[list[CourierEvent]] = relationship(
        "CourierEvent",
        back_populates="consignment",
        order_by="CourierEvent.received_at.asc(), CourierEvent.id.asc()",
    )
