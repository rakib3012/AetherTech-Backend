"""Pydantic v2 schemas for Product admin CRUD endpoints."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.product_variant import ProductVariantCreateRequest, ProductVariantResponse

ProductType = Literal["single", "variable"]


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class ProductSeoSchema(BaseModel):
    """Optional SEO metadata stored in products.seo JSONB."""

    title: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=320)
    canonical_url: str | None = Field(default=None, max_length=500)
    og_image_url: str | None = Field(default=None, max_length=500)

    @field_validator("title", "description", "canonical_url", "og_image_url")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)


class ProductCreateRequest(BaseModel):
    """Create product payload with at least one variant."""

    name: str = Field(..., min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=1, max_length=220)
    category_id: int = Field(..., ge=1)
    brand_id: int | None = Field(default=None, ge=1)
    product_type: ProductType = "single"
    price: Decimal = Field(..., ge=Decimal("0"), max_digits=12, decimal_places=2)
    offer_price: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    specs: dict[str, Any] = Field(default_factory=dict)
    warranty_type: str | None = Field(default=None, max_length=40)
    warranty_months: int | None = Field(default=None, ge=0)
    delivery_charge: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    always_charge_delivery: bool = False
    free_delivery: bool = False
    always_reserve: bool = False
    best_selling_pin: bool = False
    short_description: str | None = None
    description: str | None = None
    seo: ProductSeoSchema | None = None
    is_active: bool = True
    variants: list[ProductVariantCreateRequest] = Field(..., min_length=1)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Product name must be at least 2 characters long.")
        return cleaned

    @field_validator("slug", "warranty_type", "short_description", "description")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @model_validator(mode="after")
    def validate_business_invariants(self) -> ProductCreateRequest:
        if self.offer_price is not None and self.offer_price >= self.price:
            raise ValueError("offer_price must be strictly less than price.")
        if self.always_charge_delivery and self.free_delivery:
            raise ValueError("always_charge_delivery and free_delivery cannot both be true.")
        if self.product_type == "single" and len(self.variants) != 1:
            raise ValueError("A single product must have exactly 1 variant.")
        seen_skus: set[str] = set()
        for variant in self.variants:
            if variant.sku in seen_skus:
                raise ValueError(f"Duplicate SKU '{variant.sku}' in request variants.")
            seen_skus.add(variant.sku)
        return self


class ProductUpdateRequest(BaseModel):
    """Partial update product payload (variants managed via dedicated variant endpoints)."""

    name: str | None = Field(default=None, min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=1, max_length=220)
    category_id: int | None = Field(default=None, ge=1)
    brand_id: int | None = Field(default=None, ge=1)
    product_type: ProductType | None = None
    price: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    offer_price: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    specs: dict[str, Any] | None = None
    warranty_type: str | None = Field(default=None, max_length=40)
    warranty_months: int | None = Field(default=None, ge=0)
    delivery_charge: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    always_charge_delivery: bool | None = None
    free_delivery: bool | None = None
    always_reserve: bool | None = None
    best_selling_pin: bool | None = None
    short_description: str | None = None
    description: str | None = None
    seo: ProductSeoSchema | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Product name must be at least 2 characters long.")
        return cleaned

    @field_validator("slug", "warranty_type", "short_description", "description")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)


class ProductImageResponse(BaseModel):
    """Product image metadata returned in product and image endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    url: str
    storage_key: str
    position: int
    created_at: datetime
    updated_at: datetime


class ProductImageReorderRequest(BaseModel):
    """Ordered list of all image IDs belonging to a product."""

    image_ids: list[int]

    @field_validator("image_ids")
    @classmethod
    def validate_positive_ids(cls, value: list[int]) -> list[int]:
        if any(image_id < 1 for image_id in value):
            raise ValueError("Image IDs must be positive integers.")
        return value


class ProductResponse(BaseModel):
    """Product detail/item representation with nested variants and images."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    slug: str
    category_id: int
    brand_id: int | None
    product_type: ProductType
    price: Decimal
    offer_price: Decimal | None
    specs: dict[str, Any]
    warranty_type: str | None
    warranty_months: int | None
    delivery_charge: Decimal | None
    always_charge_delivery: bool
    free_delivery: bool
    always_reserve: bool
    best_selling_pin: bool
    short_description: str | None
    description: str | None
    seo: ProductSeoSchema | None
    is_active: bool
    created_at: datetime
    updated_at: datetime
    variants: list[ProductVariantResponse]
    images: list[ProductImageResponse] = Field(default_factory=list)


class ProductListResponse(BaseModel):
    """Paginated product list response."""

    items: list[ProductResponse]
    total: int
    page: int
    page_size: int
