"""StockReservation ORM model for soft stock lock holds with TTL expiry."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, utc_now

if TYPE_CHECKING:
    from models.product import Product
    from models.product_variant import ProductVariant


class StockReservation(Base):
    """Soft stock reservation hold per order and variant with TTL expiry."""

    __tablename__ = "stock_reservations"
    __table_args__ = (
        CheckConstraint("qty > 0", name="ck_stock_reservations_qty_pos"),
        UniqueConstraint("order_id", "variant_id", name="uq_stock_reservations_order_variant"),
        Index(
            "ix_stock_reservations_variant_active",
            "variant_id",
            "released_at",
            "expires_at",
        ),
        Index(
            "ix_stock_reservations_phone_product_active",
            "phone",
            "product_id",
            "released_at",
            "expires_at",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", name="fk_stock_reservations_order_id_orders", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    variant_id: Mapped[int] = mapped_column(
        ForeignKey("product_variants.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    phone: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=False,
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    product: Mapped[Product] = relationship("Product")
    variant: Mapped[ProductVariant] = relationship("ProductVariant")
