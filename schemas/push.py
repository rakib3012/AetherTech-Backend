"""Pydantic v2 schemas for admin Web Push subscription management (T29)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PushSubscriptionKeys(BaseModel):
    """Browser push encryption keys (p256dh and auth)."""

    model_config = ConfigDict(extra="forbid")

    p256dh: str = Field(..., min_length=10, max_length=256)
    auth: str = Field(..., min_length=8, max_length=128)

    @field_validator("p256dh", "auth")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Push subscription key cannot be blank.")
        return cleaned


class PushSubscribeRequest(BaseModel):
    """Request payload to register or refresh an admin browser push subscription."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(..., min_length=16, max_length=2048)
    keys: PushSubscriptionKeys

    @field_validator("endpoint")
    @classmethod
    def _validate_https_endpoint(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith("https://"):
            raise ValueError("Push subscription endpoint must use https://.")
        return cleaned


class PushUnsubscribeRequest(BaseModel):
    """Request payload to remove an admin browser push subscription."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(..., min_length=16, max_length=2048)

    @field_validator("endpoint")
    @classmethod
    def _strip_endpoint(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Push subscription endpoint cannot be blank.")
        return cleaned


class PushConfigResponse(BaseModel):
    """Public Web Push configuration for the admin UI (never includes private key)."""

    enabled: bool
    vapid_public_key: str | None = None
    subscription_count: int


class PushSubscribeResponse(BaseModel):
    """Result of subscribing or unsubscribing an admin browser endpoint."""

    subscribed: bool
    subscription_count: int


class PushTestResponse(BaseModel):
    """Delivery summary for an admin test push alert."""

    attempted: int
    delivered: int
    removed_expired: int
