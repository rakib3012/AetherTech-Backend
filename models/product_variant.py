"""ProductVariant ORM model for SKU-level pricing, options, stock, and unit cost."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Integer,
    Numeric,
    String,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.product import Product

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class ProductVariant(TimestampMixin, Base):
    """Sellable SKU variant belonging to a Product."""

    __tablename__ = "product_variants"
    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_product_variants_price_nonneg"),
        CheckConstraint("stock >= 0", name="ck_product_variants_stock_nonneg"),
        CheckConstraint("low_stock_alert >= 0", name="ck_product_variants_low_stock_nonneg"),
        CheckConstraint(
            "unit_cost IS NULL OR unit_cost >= 0",
            name="ck_product_variants_unit_cost_nonneg",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    sku: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    options: Mapped[dict[str, Any]] = mapped_column(_JSONType, default=dict, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    stock: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    track_stock: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    low_stock_alert: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)

    product: Mapped[Product] = relationship("Product", back_populates="variants")
