"""Pydantic v2 schemas for ProductVariant CRUD and response representations."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _clean_sku(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("SKU cannot be empty.")
    return cleaned


def _clean_options(value: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for raw_key, raw_val in value.items():
        key = raw_key.strip()
        val = raw_val.strip()
        if not key or not val:
            raise ValueError("Variant option keys and values must be non-empty strings.")
        cleaned[key] = val
    return cleaned


class ProductVariantCreateRequest(BaseModel):
    """Create product variant payload."""

    sku: str = Field(..., min_length=1, max_length=80)
    options: dict[str, str] = Field(default_factory=dict)
    price: Decimal = Field(..., ge=Decimal("0"), max_digits=12, decimal_places=2)
    stock: int = Field(default=0, ge=0)
    track_stock: bool = True
    low_stock_alert: int = Field(default=3, ge=0)
    unit_cost: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    is_active: bool = True

    @field_validator("sku")
    @classmethod
    def validate_sku(cls, value: str) -> str:
        return _clean_sku(value)

    @field_validator("options")
    @classmethod
    def validate_options(cls, value: dict[str, str]) -> dict[str, str]:
        return _clean_options(value)


class ProductVariantUpdateRequest(BaseModel):
    """Partial update product variant payload (direct stock mutations are forbidden)."""

    model_config = ConfigDict(extra="forbid")

    sku: str | None = Field(default=None, min_length=1, max_length=80)
    options: dict[str, str] | None = None
    price: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    track_stock: bool | None = None
    low_stock_alert: int | None = Field(default=None, ge=0)
    unit_cost: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=12,
        decimal_places=2,
    )
    is_active: bool | None = None

    @field_validator("sku")
    @classmethod
    def validate_sku(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _clean_sku(value)

    @field_validator("options")
    @classmethod
    def validate_options(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        return _clean_options(value)


class ProductVariantResponse(BaseModel):
    """Admin variant representation; unit_cost is redacted to None without inventory:cost."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    sku: str
    options: dict[str, str]
    price: Decimal
    stock: int
    track_stock: bool
    low_stock_alert: int
    unit_cost: Decimal | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class ProductVariantPublicResponse(BaseModel):
    """Public storefront variant representation without unit_cost."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    sku: str
    options: dict[str, str]
    price: Decimal
    stock: int
    track_stock: bool
    low_stock_alert: int
    is_active: bool
