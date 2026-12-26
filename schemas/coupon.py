"""Pydantic v2 schemas for Admin Coupon CRUD."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CouponType = Literal["fixed", "percent"]


class CouponCreateRequest(BaseModel):
    """Payload for creating a discount coupon."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=160)
    code: str = Field(min_length=2, max_length=60)
    type: CouponType
    value: Decimal = Field(gt=Decimal("0"))
    max_discount: Decimal | None = Field(default=None, ge=Decimal("0"))
    min_order: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    usage_limit: int | None = Field(default=None, ge=1)
    expires_at: datetime | None = None
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Coupon name must be at least 2 characters long.")
        return cleaned

    @field_validator("code")
    @classmethod
    def clean_code(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if len(cleaned) < 2:
            raise ValueError("Coupon code must be at least 2 characters long.")
        return cleaned

    @model_validator(mode="after")
    def validate_percent_bounds(self) -> CouponCreateRequest:
        if self.type == "percent" and self.value > Decimal("100"):
            raise ValueError("Percentage coupon value cannot exceed 100.")
        return self


class CouponUpdateRequest(BaseModel):
    """Payload for partially updating a discount coupon."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=160)
    code: str | None = Field(default=None, min_length=2, max_length=60)
    type: CouponType | None = None
    value: Decimal | None = Field(default=None, gt=Decimal("0"))
    max_discount: Decimal | None = Field(default=None, ge=Decimal("0"))
    min_order: Decimal | None = Field(default=None, ge=Decimal("0"))
    usage_limit: int | None = Field(default=None, ge=1)
    expires_at: datetime | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Coupon name must be at least 2 characters long.")
        return cleaned

    @field_validator("code")
    @classmethod
    def clean_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if len(cleaned) < 2:
            raise ValueError("Coupon code must be at least 2 characters long.")
        return cleaned


class CouponResponse(BaseModel):
    """Serialized coupon representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    code: str
    type: CouponType
    value: Decimal
    max_discount: Decimal | None
    min_order: Decimal
    usage_limit: int | None
    usage_count: int
    expires_at: datetime | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class CouponListResponse(BaseModel):
    """Paginated coupon list response."""

    items: list[CouponResponse]
    total: int
    page: int
    page_size: int
