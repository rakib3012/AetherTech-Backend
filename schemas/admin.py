"""Pydantic v2 schemas for admin authentication, user management, and audit logs."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _validate_strong_password(value: str) -> str:
    if len(value) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(value.encode("utf-8")) > 72:
        raise ValueError("Password must not exceed 72 bytes.")
    return value


def _normalize_email(value: str) -> str:
    cleaned = value.strip().lower()
    if "@" not in cleaned or "." not in cleaned.split("@", 1)[-1]:
        raise ValueError("Invalid email address.")
    return cleaned


class AdminLoginRequest(BaseModel):
    """Admin login payload (email and password)."""

    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=72)

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if "@" not in cleaned:
            raise ValueError("Invalid email address.")
        return cleaned


class AdminChangePasswordRequest(BaseModel):
    """Admin own-password change payload (PRD AD-01)."""

    current_password: str = Field(..., min_length=1, max_length=72)
    new_password: str = Field(..., min_length=8, max_length=72)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        return _validate_strong_password(value)


class AdminUserCreateRequest(BaseModel):
    """Create staff user payload (PRD AD-02)."""

    name: str = Field(..., min_length=2, max_length=120)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=8, max_length=72)
    role: Literal["admin", "operator"]

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long.")
        return cleaned

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("password")
    @classmethod
    def clean_password(cls, value: str) -> str:
        return _validate_strong_password(value)


class AdminUserUpdateRequest(BaseModel):
    """Update staff user payload (PRD AD-02)."""

    name: str | None = Field(default=None, min_length=2, max_length=120)
    role: Literal["admin", "operator"] | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long.")
        return cleaned


class AdminResetPasswordRequest(BaseModel):
    """Super Admin resets an Operator's password (PRD AD-01 / AD-02)."""

    new_password: str = Field(..., min_length=8, max_length=72)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        return _validate_strong_password(value)


class AdminUserResponse(BaseModel):
    """Safe admin user profile representation with resolved permissions."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str
    role: str
    is_active: bool
    permissions: list[str]
    created_at: datetime


class AdminUserListResponse(BaseModel):
    """Paginated staff user list response."""

    items: list[AdminUserResponse]
    total: int
    page: int
    page_size: int


class AdminAuthResponse(BaseModel):
    """Admin login response."""

    admin: AdminUserResponse
    csrf_token: str


class AuditLogItemResponse(BaseModel):
    """Serialized audit log record."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_type: str
    actor_id: int
    action: str
    entity: str
    before: dict[str, object] | None
    after: dict[str, object] | None
    ip: str
    created_at: datetime


class AuditLogListResponse(BaseModel):
    """Paginated audit log list response."""

    items: list[AuditLogItemResponse]
    total: int
    page: int
    page_size: int
