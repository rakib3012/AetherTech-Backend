"""Pydantic v2 schemas for T19 Risk Center (rules, blacklist, whitelist, flagged orders)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RiskBandLiteral = Literal["Low", "Medium", "High"]


class BlacklistEntryCreateRequest(BaseModel):
    """Payload to add or move a phone number to the blacklist or whitelist."""

    model_config = ConfigDict(extra="forbid")

    phone: str = Field(min_length=11, max_length=20)
    reason: str = Field(min_length=2, max_length=500)

    @field_validator("phone", "reason")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("This field cannot be blank.")
        return cleaned

    @field_validator("reason")
    @classmethod
    def _validate_reason_min_length(cls, value: str) -> str:
        if len(value) < 2:
            raise ValueError("Reason must be at least 2 characters long.")
        return value


class BlacklistEntryResponse(BaseModel):
    """Serialized blacklist or whitelist entry."""

    id: int
    phone: str
    is_whitelisted: bool
    reason: str
    added_by: int | None
    added_by_name: str | None
    created_at: datetime
    updated_at: datetime


class BlacklistListResponse(BaseModel):
    """Paginated blacklist or whitelist response."""

    items: list[BlacklistEntryResponse]
    total: int
    page: int
    page_size: int


class BlacklistSuggestionItem(BaseModel):
    """Phone suggested for blacklisting based on repeated Fake orders."""

    phone: str
    latest_name: str
    fake_count: int
    last_fake_at: datetime


class BlacklistSuggestionListResponse(BaseModel):
    """List of phones meeting or exceeding the Fake-order blacklist suggestion threshold."""

    items: list[BlacklistSuggestionItem]
    threshold: int


class FlaggedOrderReasonItem(BaseModel):
    """Single readable risk reason attached to a flagged order."""

    code: str
    label: str
    points: int


class FlaggedOrderItem(BaseModel):
    """Flagged order summary with stored risk score, band, and reasons."""

    order_id: int
    order_number: str
    status: str
    customer_name: str
    phone: str
    total: Decimal
    score: int
    band: RiskBandLiteral
    reasons: list[FlaggedOrderReasonItem]
    created_at: datetime


class FlaggedOrderListResponse(BaseModel):
    """Paginated list of flagged orders for the Risk Center."""

    items: list[FlaggedOrderItem]
    total: int
    page: int
    page_size: int


class RiskRulesResponse(BaseModel):
    """Configurable PRD 6.5 risk weights, band thresholds, and suggestion threshold."""

    base_score: int
    delivered_order_delta: int
    delivered_floor: int
    returned_or_fake_delta: int
    returned_or_fake_cap: int
    new_customer_high_value_points: int
    phone_multi_address_threshold: int
    phone_multi_address_points: int
    address_multi_phone_threshold: int
    address_multi_phone_points: int
    district_mismatch_points: int
    quantity_limit: int
    high_quantity_points: int
    late_night_min_items: int
    late_night_points: int
    ip_multi_phone_threshold: int
    ip_multi_phone_points: int
    external_ratio_threshold: Decimal
    low_external_ratio_points: int
    strict_mode: bool
    strict_mode_no_record_points: int
    duplicate_override_points: int
    low_band_max: int
    medium_band_max: int
    fake_blacklist_threshold: int


class RiskRulesUpdateRequest(BaseModel):
    """Partial update payload for configurable PRD 6.5 risk rules (Super Admin only)."""

    model_config = ConfigDict(extra="forbid")

    base_score: int | None = Field(default=None, ge=0, le=100)
    delivered_order_delta: int | None = Field(default=None, ge=-100, le=0)
    delivered_floor: int | None = Field(default=None, ge=-100, le=0)
    returned_or_fake_delta: int | None = Field(default=None, ge=0, le=100)
    returned_or_fake_cap: int | None = Field(default=None, ge=0, le=100)
    new_customer_high_value_points: int | None = Field(default=None, ge=0, le=100)
    phone_multi_address_threshold: int | None = Field(default=None, ge=1, le=100)
    phone_multi_address_points: int | None = Field(default=None, ge=0, le=100)
    address_multi_phone_threshold: int | None = Field(default=None, ge=1, le=100)
    address_multi_phone_points: int | None = Field(default=None, ge=0, le=100)
    district_mismatch_points: int | None = Field(default=None, ge=0, le=100)
    quantity_limit: int | None = Field(default=None, ge=1, le=1000)
    high_quantity_points: int | None = Field(default=None, ge=0, le=100)
    late_night_min_items: int | None = Field(default=None, ge=1, le=100)
    late_night_points: int | None = Field(default=None, ge=0, le=100)
    ip_multi_phone_threshold: int | None = Field(default=None, ge=1, le=100)
    ip_multi_phone_points: int | None = Field(default=None, ge=0, le=100)
    external_ratio_threshold: Decimal | None = Field(
        default=None,
        ge=Decimal("0.00"),
        le=Decimal("100.00"),
        max_digits=5,
        decimal_places=2,
    )
    low_external_ratio_points: int | None = Field(default=None, ge=0, le=100)
    strict_mode: bool | None = None
    strict_mode_no_record_points: int | None = Field(default=None, ge=0, le=100)
    duplicate_override_points: int | None = Field(default=None, ge=0, le=100)
    low_band_max: int | None = Field(default=None, ge=0, le=98)
    medium_band_max: int | None = Field(default=None, ge=1, le=99)
    fake_blacklist_threshold: int | None = Field(default=None, ge=1, le=100)

    @model_validator(mode="after")
    def _validate_band_bounds(self) -> RiskRulesUpdateRequest:
        if (
            self.low_band_max is not None
            and self.medium_band_max is not None
            and self.low_band_max >= self.medium_band_max
        ):
            raise ValueError("low_band_max must be strictly less than medium_band_max.")
        return self
