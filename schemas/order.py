"""Public guest-checkout request and response schemas."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class OrderCreateItemRequest(BaseModel):
    """Variant identifier and bounded quantity supplied by the checkout client."""

    model_config = ConfigDict(extra="forbid")

    variant_id: int = Field(ge=1)
    quantity: int = Field(ge=1, le=999)


class OrderCreateRequest(BaseModel):
    """Guest checkout details; prices and totals are intentionally not accepted."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=11, max_length=20)
    district: str = Field(min_length=1, max_length=120)
    thana: str = Field(min_length=1, max_length=120)
    address: str = Field(min_length=1, max_length=1000)
    note: str | None = Field(default=None, max_length=1000)
    delivery_zone: Literal["dhaka", "outside_dhaka"]
    items: list[OrderCreateItemRequest] = Field(min_length=1, max_length=100)
    offers_opt_in: bool = False
    payment_method: Literal["cod"] = "cod"
    duplicate_override: bool = False
    coupon_code: str | None = Field(default=None, max_length=60)
    fbp: str | None = Field(default=None, max_length=255)
    fbc: str | None = Field(default=None, max_length=255)
    meta_event_id: str | None = Field(default=None, max_length=120)
    subtotal: Any = Field(default=None, exclude=True)
    discount: Any = Field(default=None, exclude=True)
    delivery_charge: Any = Field(default=None, exclude=True)
    total: Any = Field(default=None, exclude=True)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long.")
        return cleaned

    @field_validator("district", "thana", "address")
    @classmethod
    def clean_required_location_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("This field cannot be blank.")
        return cleaned

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("coupon_code")
    @classmethod
    def clean_coupon_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        return cleaned or None

    @field_validator("fbp", "fbc", "meta_event_id")
    @classmethod
    def clean_optional_tracking(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class OrderCreateItemResponse(BaseModel):
    """A public-safe line item using the authoritative checkout-time price."""

    product_name: str
    sku: str
    options: dict[str, str]
    quantity: int
    unit_price: Decimal
    line_total: Decimal


class DuplicateOrderWarning(BaseModel):
    """Earlier order used to explain an allowed duplicate override."""

    product_id: int
    order_number: str
    status: str


class OrderCreateResponse(BaseModel):
    """Created order number and server-recomputed COD summary."""

    order_number: str
    status: Literal["Pending", "Confirmed", "Hold"]
    subtotal: Decimal
    discount: Decimal
    coupon_code: str | None = None
    coupon_discount: Decimal = Decimal("0.00")
    delivery_charge: Decimal
    delivery_reason: Literal["zone_rate", "product_rate", "free"]
    total: Decimal
    items: list[OrderCreateItemResponse]
    duplicate_warnings: list[DuplicateOrderWarning] = Field(default_factory=list)
    meta_event_id: str | None = None


class OrderTrackingStep(BaseModel):
    """Single customer-facing step in the public order tracking timeline."""

    key: str
    label: str
    completed: bool
    current: bool
    timestamp: datetime | None = None


class OrderTrackingResponse(BaseModel):
    """Privacy-safe public order tracking summary without raw PII or internal notes."""

    order_number: str
    status: str
    status_label: str
    masked_name: str
    cod_amount: Decimal
    placed_at: datetime
    courier_name: str | None = None
    tracking_code: str | None = None
    timeline: list[OrderTrackingStep]