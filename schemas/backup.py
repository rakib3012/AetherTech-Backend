"""Pydantic v2 schemas for off-server backups and manual SQL download (T30)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class BackupObjectRead(BaseModel):
    """Metadata for an off-server SQL backup archive."""

    key: str
    filename: str
    tier: Literal["daily", "weekly"]
    size_bytes: int
    last_modified: datetime


class BackupOverviewResponse(BaseModel):
    """Admin overview of off-server backup status, retention, and stored archives."""

    configured: bool
    config_error: str | None = None
    daily_retention: int
    weekly_retention: int
    last_backup_status: str | None = None
    last_backup_at: datetime | None = None
    last_backup_error: str | None = None
    items: list[BackupObjectRead]


class BackupRunResponse(BaseModel):
    """Result returned after executing an off-server backup job."""

    uploaded_key: str
    weekly_key: str | None = None
    size_bytes: int
    pruned_count: int
    created_at: datetime
