"""Pydantic v2 schemas for customer authentication."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _validate_password_strength(value: str) -> str:
    if len(value) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(value.encode("utf-8")) > 72:
        raise ValueError("Password must not exceed 72 bytes.")
    return value


def _normalize_optional_email(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if "@" not in cleaned or "." not in cleaned.split("@", 1)[-1]:
        raise ValueError("Invalid email address.")
    return cleaned


class CustomerRegisterRequest(BaseModel):
    """Customer registration payload (PRD SF-09)."""

    name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=11, max_length=20)
    email: str | None = Field(default=None, max_length=255)
    password: str = Field(..., min_length=8, max_length=72)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long.")
        return cleaned

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str | None) -> str | None:
        return _normalize_optional_email(value)

    @field_validator("password")
    @classmethod
    def clean_password(cls, value: str) -> str:
        return _validate_password_strength(value)


class CustomerLoginRequest(BaseModel):
    """Customer login payload supporting phone or email plus password."""

    identifier: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=72)

    @field_validator("identifier")
    @classmethod
    def clean_identifier(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Phone or email is required.")
        return cleaned


class CustomerResponse(BaseModel):
    """Publicly safe customer account representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    phone: str
    email: str | None
    trust_level: str
    is_active: bool
    created_at: datetime


class CustomerProfileUpdateRequest(BaseModel):
    """Customer profile update payload (phone is immutable)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=120)
    email: str | None = Field(default=None, max_length=255)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long.")
        return cleaned

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str | None) -> str | None:
        return _normalize_optional_email(value)


class CustomerAuthResponse(BaseModel):
    """Customer login/register response."""

    user: CustomerResponse
    csrf_token: str
