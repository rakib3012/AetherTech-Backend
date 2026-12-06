"""Product ORM model with JSONB specs, delivery flags, SEO, and soft delete."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from models.brand import Brand
    from models.category import Category
    from models.product_image import ProductImage
    from models.product_variant import ProductVariant

_JSONType = JSON().with_variant(JSONB(), "postgresql")


class Product(TimestampMixin, Base):
    """Catalog product with category-validated JSONB specs and variant children."""

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint(
            "product_type IN ('single', 'variable')",
            name="ck_products_type_valid",
        ),
        CheckConstraint("price >= 0", name="ck_products_price_nonneg"),
        CheckConstraint(
            "offer_price IS NULL OR (offer_price >= 0 AND offer_price < price)",
            name="ck_products_offer_price_valid",
        ),
        CheckConstraint(
            "warranty_months IS NULL OR warranty_months >= 0",
            name="ck_products_warranty_months_nonneg",
        ),
        CheckConstraint(
            "delivery_charge IS NULL OR delivery_charge >= 0",
            name="ck_products_delivery_charge_nonneg",
        ),
        CheckConstraint(
            "NOT (always_charge_delivery AND free_delivery)",
            name="ck_products_delivery_flags_exclusive",
        ),
        Index("ix_products_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(220), unique=True, index=True, nullable=False)
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    brand_id: Mapped[int | None] = mapped_column(
        ForeignKey("brands.id", ondelete="RESTRICT"),
        index=True,
        nullable=True,
    )
    product_type: Mapped[str] = mapped_column(
        String(20),
        default="single",
        index=True,
        nullable=False,
    )
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    offer_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    specs: Mapped[dict[str, Any]] = mapped_column(_JSONType, default=dict, nullable=False)
    warranty_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    warranty_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivery_charge: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    always_charge_delivery: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    free_delivery: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    always_reserve: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    best_selling_pin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    short_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    seo: Mapped[dict[str, Any] | None] = mapped_column(_JSONType, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=True,
    )

    category: Mapped[Category] = relationship("Category")
    brand: Mapped[Brand | None] = relationship("Brand")
    variants: Mapped[list[ProductVariant]] = relationship(
        "ProductVariant",
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductVariant.id.asc()",
    )
    images: Mapped[list[ProductImage]] = relationship(
        "ProductImage",
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductImage.position.asc(), ProductImage.id.asc()",
    )
