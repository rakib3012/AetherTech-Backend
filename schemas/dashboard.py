"""Pydantic v2 schemas for Admin Dashboard metrics (T14)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

DashboardRange = Literal["all", "today", "yesterday", "7d", "month", "custom"]


class DashboardCashSummary(BaseModel):
    """BDT cash flow cards for Admin / Super Admin (redacted for Operator)."""

    revenue: Decimal
    courier_cash: Decimal
    advance: Decimal
    realized: Decimal
    lost: Decimal


class DashboardResponse(BaseModel):
    """Admin dashboard order counts by status and optional cash summary."""

    range: DashboardRange
    start_date: date | None
    end_date: date | None
    is_limited_view: bool
    total_orders: int
    counts_by_status: dict[str, int]
    cash: DashboardCashSummary | None
