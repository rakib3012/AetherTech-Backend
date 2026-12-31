"""Public product detail and server-recomputed cart validation schemas."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.product import ProductSeoSchema


class PublicProductImage(BaseModel):
    """Image fields needed by the storefront gallery."""

    url: str
    position: int


class PublicProductVariant(BaseModel):
    """Storefront variant without internal stock or cost fields."""

    id: int
    sku: str
    options: dict[str, str]
    price: Decimal
    available_stock: int | None


class PublicProductDetailResponse(BaseModel):
    """Public product detail fields required for product UI and SEO."""

    id: int
    name: str
    slug: str
    product_type: Literal["single", "variable"]
    category_name: str
    brand_name: str | None
    price: Decimal
    offer_price: Decimal | None
    short_description: str | None
    description: str | None
    specs: dict[str, object]
    warranty_type: str | None
    warranty_months: int | None
    delivery_charge: Decimal | None
    always_charge_delivery: bool
    free_delivery: bool
    seo: ProductSeoSchema | None
    images: list[PublicProductImage] = Field(default_factory=list)
    variants: list[PublicProductVariant] = Field(default_factory=list)


class CartValidationItem(BaseModel):
    """A variant and quantity supplied for server-side repricing."""

    model_config = ConfigDict(extra="forbid")

    variant_id: int = Field(ge=1)
    quantity: int = Field(ge=1, le=999)


class CartValidateRequest(BaseModel):
    """Client cart identifiers only; prices and discounts are never accepted."""

    model_config = ConfigDict(extra="forbid")

    delivery_zone: Literal["dhaka", "outside_dhaka"]
    items: list[CartValidationItem] = Field(min_length=1, max_length=100)
    coupon_code: str | None = Field(default=None, max_length=60)

    @field_validator("coupon_code")
    @classmethod
    def clean_coupon_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        return cleaned or None


class CartVariantOption(BaseModel):
    """Selectable sibling variant option for in-cart variant switching."""

    variant_id: int
    sku: str
    options: dict[str, Any]
    in_stock: bool
    available_stock: int | None = None


class CartValidatedItem(BaseModel):
    """One validated cart line with authoritative server pricing."""

    variant_id: int
    product_id: int
    product_name: str
    sku: str
    options: dict[str, str]
    quantity: int
    original_unit_price: Decimal
    unit_price: Decimal
    line_subtotal: Decimal
    line_discount: Decimal
    line_total: Decimal
    available_stock: int | None
    image_url: str | None = None
    available_variants: list[CartVariantOption] = Field(default_factory=list)


class CartValidateResponse(BaseModel):
    """Authoritative cart totals and delivery preview."""

    items: list[CartValidatedItem]
    subtotal: Decimal
    discount: Decimal
    coupon_code: str | None = None
    coupon_discount: Decimal = Decimal("0.00")
    delivery_charge: Decimal
    delivery_reason: Literal["zone_rate", "product_rate", "free"]
    total: Decimal
    free_delivery_threshold: Decimal
    qualifying_subtotal: Decimal
    amount_to_free_delivery: Decimal


class ProductFeedItem(BaseModel):
    """Single active product variant formatted for Google Merchant and Facebook feeds."""

    sku: str
    product_id: int
    variant_id: int
    product_slug: str
    title: str
    description: str
    brand_name: str | None
    category_name: str | None
    image_url: str | None
    price: Decimal
    offer_price: Decimal | None
    currency: str = "BDT"
    availability: Literal["in_stock", "out_of_stock"]
    available_stock: int


class ProductFeedResponse(BaseModel):
    """Public product feed payload for Merchant XML and Facebook CSV generation."""

    items: list[ProductFeedItem]
    generated_at: datetime
