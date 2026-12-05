"""Shared Pydantic v2 response schemas."""

from pydantic import BaseModel


class MessageResponse(BaseModel):
    """Generic status message response."""

    message: str


class HealthResponse(BaseModel):
    """Health check response."""

    status: str


class CsrfResponse(BaseModel):
    """CSRF token response paired with the CSRF cookie."""

    csrf_token: str
