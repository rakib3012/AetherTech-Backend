"""Pydantic v2 schemas for AttributeDef admin CRUD and category schema endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AttributeType = Literal["text", "number", "boolean", "select"]


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _normalize_options(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in values:
        opt = item.strip()
        if not opt:
            raise ValueError("Select options cannot contain empty values.")
        if opt in seen:
            raise ValueError("Select options must be unique.")
        seen.add(opt)
        cleaned.append(opt)
    return cleaned


class AttributeDefCreateRequest(BaseModel):
    """Create attribute definition payload."""

    category_id: int = Field(..., ge=1)
    key: str | None = Field(default=None, min_length=1, max_length=80)
    label: str = Field(..., min_length=1, max_length=120)
    type: AttributeType
    unit: str | None = Field(default=None, max_length=40)
    options: list[str] | None = None
    is_filterable: bool = False
    sort_order: int = Field(default=0, ge=0)

    @field_validator("label")
    @classmethod
    def clean_label(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Attribute label cannot be empty.")
        return cleaned

    @field_validator("key", "unit")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("options")
    @classmethod
    def clean_options(cls, value: list[str] | None) -> list[str] | None:
        return _normalize_options(value)

    @model_validator(mode="after")
    def validate_type_and_options(self) -> AttributeDefCreateRequest:
        if self.type == "select":
            if not self.options:
                raise ValueError("Non-empty options are required when type is 'select'.")
        else:
            if self.options is not None and len(self.options) > 0:
                raise ValueError("Options are only allowed when type is 'select'.")
            self.options = None
        return self


class AttributeDefUpdateRequest(BaseModel):
    """Partial update attribute definition payload."""

    category_id: int | None = Field(default=None, ge=1)
    key: str | None = Field(default=None, min_length=1, max_length=80)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    type: AttributeType | None = None
    unit: str | None = Field(default=None, max_length=40)
    options: list[str] | None = None
    is_filterable: bool | None = None
    sort_order: int | None = Field(default=None, ge=0)

    @field_validator("label")
    @classmethod
    def clean_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Attribute label cannot be empty.")
        return cleaned

    @field_validator("key", "unit")
    @classmethod
    def clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("options")
    @classmethod
    def clean_options(cls, value: list[str] | None) -> list[str] | None:
        return _normalize_options(value)

    @model_validator(mode="after")
    def validate_explicit_type_and_options(self) -> AttributeDefUpdateRequest:
        if "type" in self.model_fields_set and self.type is not None:
            if self.type == "select":
                if "options" in self.model_fields_set and not self.options:
                    raise ValueError("Non-empty options are required when type is 'select'.")
            elif "options" in self.model_fields_set:
                if self.options is not None and len(self.options) > 0:
                    raise ValueError("Options are only allowed when type is 'select'.")
                self.options = None
        return self


class AttributeDefResponse(BaseModel):
    """Attribute definition detail/item representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    category_id: int
    key: str
    label: str
    type: AttributeType
    unit: str | None
    options: list[str] | None
    is_filterable: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime


class AttributeDefListResponse(BaseModel):
    """Paginated attribute definition list response."""

    items: list[AttributeDefResponse]
    total: int
    page: int
    page_size: int
