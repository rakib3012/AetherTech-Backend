"""Order ORM model for guest and registered-customer checkout."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.call_log import CallLog
    from models.consignment import Consignment
    from models.customer import CustomerProfile
    from models.order_history import OrderStatusHistory
    from models.order_item import OrderItem
    from models.order_note import OrderNote
    from models.order_return import OrderReturn
    from models.risk_assessment import RiskAssessment
    from models.user import User


class Order(TimestampMixin, Base):
    """COD order with customer, totals, status, and duplicate references snapshotted."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('Pending', 'Confirmed', 'Hold', 'Cancelled', 'Fake', "
            "'Sent to courier', 'Shipped', 'Delivered', 'Returned')",
            name="ck_orders_status_valid",
        ),
        CheckConstraint("payment_method = 'cod'", name="ck_orders_payment_method_cod"),
        CheckConstraint("length(phone) = 11", name="ck_orders_phone_length"),
        CheckConstraint(
            "delivery_reason IN ('zone_rate', 'product_rate', 'free')",
            name="ck_orders_delivery_reason_valid",
        ),
        CheckConstraint("subtotal >= 0", name="ck_orders_subtotal_nonneg"),
        CheckConstraint(
            "discount >= 0 AND discount <= subtotal",
            name="ck_orders_discount_valid",
        ),
        CheckConstraint("delivery_charge >= 0", name="ck_orders_delivery_nonneg"),
        CheckConstraint(
            "total = subtotal - discount + delivery_charge",
            name="ck_orders_total_consistent",
        ),
        Index("ix_orders_phone_created_at", "phone", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_number: Mapped[str] = mapped_column(String(16), unique=True, index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="Pending", index=True, nullable=False)
    customer_profile_id: Mapped[int] = mapped_column(
        ForeignKey("customer_profiles.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        index=True,
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str] = mapped_column(String(11), index=True, nullable=False)
    district: Mapped[str] = mapped_column(String(120), nullable=False)
    thana: Mapped[str] = mapped_column(String(120), nullable=False)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    offers_opt_in: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    delivery_charge: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    delivery_reason: Mapped[str] = mapped_column(String(20), nullable=False)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    payment_method: Mapped[str] = mapped_column(String(10), default="cod", nullable=False)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    fbp: Mapped[str | None] = mapped_column(String(255), nullable=True)
    fbc: Mapped[str | None] = mapped_column(String(255), nullable=True)
    duplicate_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )

    customer_profile: Mapped[CustomerProfile] = relationship("CustomerProfile")
    user: Mapped[User | None] = relationship("User")
    duplicate_of: Mapped[Order | None] = relationship(
        "Order",
        remote_side="Order.id",
        foreign_keys=[duplicate_of_id],
    )
    items: Mapped[list[OrderItem]] = relationship(
        "OrderItem",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderItem.id.asc()",
    )
    history: Mapped[list[OrderStatusHistory]] = relationship(
        "OrderStatusHistory",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderStatusHistory.id.asc()",
    )
    notes: Mapped[list[OrderNote]] = relationship(
        "OrderNote",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderNote.id.asc()",
    )
    returns: Mapped[list[OrderReturn]] = relationship(
        "OrderReturn",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderReturn.id.asc()",
    )
    risk_assessment: Mapped[RiskAssessment | None] = relationship(
        "RiskAssessment",
        back_populates="order",
        uselist=False,
    )
    call_logs: Mapped[list[CallLog]] = relationship(
        "CallLog",
        back_populates="order",
        order_by="CallLog.called_at.asc()",
    )
    consignment: Mapped[Consignment | None] = relationship(
        "Consignment",
        back_populates="order",
        uselist=False,
    )