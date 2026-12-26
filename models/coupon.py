"""Coupon ORM model for fixed and percentage cart/checkout discounts."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, TimestampMixin


class Coupon(TimestampMixin, Base):
    """Discount coupon with minimum order, cap, usage limit, and expiry controls."""

    __tablename__ = "coupons"
    __table_args__ = (
        CheckConstraint("type IN ('fixed', 'percent')", name="ck_coupons_type_valid"),
        CheckConstraint("value > 0", name="ck_coupons_value_positive"),
        CheckConstraint(
            "max_discount IS NULL OR max_discount >= 0",
            name="ck_coupons_max_discount_nonneg",
        ),
        CheckConstraint("min_order >= 0", name="ck_coupons_min_order_nonneg"),
        CheckConstraint(
            "usage_limit IS NULL OR usage_limit >= 1",
            name="ck_coupons_usage_limit_positive",
        ),
        CheckConstraint("usage_count >= 0", name="ck_coupons_usage_count_nonneg"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    code: Mapped[str] = mapped_column(String(60), unique=True, index=True, nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    max_discount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    min_order: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    usage_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    usage_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
