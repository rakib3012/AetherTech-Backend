"""Pydantic v2 schemas for public and admin shop settings (T14)."""

from __future__ import annotations

import re
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_BASIC_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_META_PIXEL_ID_RE = re.compile(r"^\d{5,30}$")
_GA4_MEASUREMENT_ID_RE = re.compile(r"^G-[A-Z0-9]{4,20}$")


class PublicSettingsResponse(BaseModel):
    """Safe public subset of shop settings exposed to the storefront."""

    announcement_bar_enabled: bool
    announcement_bar_text: str
    contact_phone: str
    contact_whatsapp: str
    contact_email: str
    whatsapp_order_template: str
    whatsapp_support_template: str
    delivery_rate_dhaka: Decimal | None
    delivery_rate_outside_dhaka: Decimal | None
    free_delivery_threshold: Decimal
    incomplete_order_throttle_seconds: int = 10
    meta_pixel_id: str = ""
    ga4_measurement_id: str = ""
    google_site_verification: str = ""


class AdminSettingsResponse(PublicSettingsResponse):
    """Full shop settings returned to Super Admin."""

    soft_lock_reserve_window_minutes: int
    soft_lock_low_stock_threshold: int
    duplicate_order_window_hours: int
    auto_confirm_low_risk: bool = False
    incomplete_order_retention_days: int = 30
    meta_capi_enabled: bool = False
    meta_test_event_code: str = ""
    meta_capi_token_configured: bool = False
    backup_daily_retention: int = 14
    backup_weekly_retention: int = 8


class AdminSettingsUpdateRequest(BaseModel):
    """Partial update payload for M1 shop settings (Super Admin only)."""

    model_config = ConfigDict(extra="forbid")

    announcement_bar_enabled: bool | None = None
    announcement_bar_text: str | None = Field(default=None, max_length=300)
    contact_phone: str | None = Field(default=None, max_length=40)
    contact_whatsapp: str | None = Field(default=None, max_length=40)
    contact_email: str | None = Field(default=None, max_length=160)
    whatsapp_order_template: str | None = Field(default=None, max_length=1000)
    whatsapp_support_template: str | None = Field(default=None, max_length=1000)
    delivery_rate_dhaka: Decimal | None = Field(
        default=None,
        ge=Decimal("0.00"),
        max_digits=12,
        decimal_places=2,
    )
    delivery_rate_outside_dhaka: Decimal | None = Field(
        default=None,
        ge=Decimal("0.00"),
        max_digits=12,
        decimal_places=2,
    )
    free_delivery_threshold: Decimal | None = Field(
        default=None,
        ge=Decimal("0.00"),
        max_digits=12,
        decimal_places=2,
    )
    soft_lock_reserve_window_minutes: int | None = Field(default=None, ge=1, le=1440)
    soft_lock_low_stock_threshold: int | None = Field(default=None, ge=0, le=1000)
    duplicate_order_window_hours: int | None = Field(default=None, ge=1, le=720)
    auto_confirm_low_risk: bool | None = None
    incomplete_order_throttle_seconds: int | None = Field(default=None, ge=3, le=120)
    incomplete_order_retention_days: int | None = Field(default=None, ge=1, le=365)
    meta_pixel_id: str | None = Field(default=None, max_length=30)
    meta_capi_enabled: bool | None = None
    meta_test_event_code: str | None = Field(default=None, max_length=64)
    ga4_measurement_id: str | None = Field(default=None, max_length=32)
    google_site_verification: str | None = Field(default=None, max_length=128)
    backup_daily_retention: int | None = Field(default=None, ge=1, le=365)
    backup_weekly_retention: int | None = Field(default=None, ge=1, le=104)

    @field_validator(
        "announcement_bar_text",
        "contact_phone",
        "contact_whatsapp",
        "whatsapp_order_template",
        "whatsapp_support_template",
        "meta_test_event_code",
    )
    @classmethod
    def _strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()

    @field_validator("meta_pixel_id")
    @classmethod
    def _validate_meta_pixel_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if cleaned and not _META_PIXEL_ID_RE.match(cleaned):
            raise ValueError("Meta Pixel ID must be 5 to 30 digits or left blank.")
        return cleaned

    @field_validator("ga4_measurement_id")
    @classmethod
    def _validate_ga4_measurement_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if cleaned and not _GA4_MEASUREMENT_ID_RE.match(cleaned):
            raise ValueError(
                "GA4 Measurement ID must match G-XXXXXXXXXX (4 to 20 alphanumeric characters) "
                "or be left blank."
            )
        return cleaned

    @field_validator("google_site_verification")
    @classmethod
    def _validate_google_site_verification(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if any(ch in cleaned for ch in ("<", ">", '"', "'")):
            raise ValueError(
                "Google Site Verification token cannot contain HTML or quote characters."
            )
        return cleaned

    @field_validator("contact_email")
    @classmethod
    def _validate_contact_email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if cleaned and not _BASIC_EMAIL_RE.match(cleaned):
            raise ValueError("Enter a valid email address or leave blank.")
        return cleaned

    @field_validator(
        "soft_lock_reserve_window_minutes",
        "soft_lock_low_stock_threshold",
        "duplicate_order_window_hours",
        "incomplete_order_throttle_seconds",
        "incomplete_order_retention_days",
        "backup_daily_retention",
        "backup_weekly_retention",
        mode="before",
    )
    @classmethod
    def _reject_bool_for_int(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Must be an integer, not a boolean.")
        return value

    @field_validator(
        "delivery_rate_dhaka",
        "delivery_rate_outside_dhaka",
        "free_delivery_threshold",
        mode="before",
    )
    @classmethod
    def _reject_bool_for_decimal(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Must be a decimal number, not a boolean.")
        return value
