"""Pydantic v2 schemas for Admin Dashboard metrics, Action Queue, and Risk Alerts (T14, T23)."""

from __future__ import annotations

from datetime import date, datetime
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


class DashboardActionOrderItem(BaseModel):
    """Urgent order item surfaced in the Dashboard Action Queue."""

    id: int
    order_number: str
    status: str
    name: str
    phone: str
    total: Decimal
    risk_score: int | None = None
    risk_band: str | None = None
    age_hours: int
    requires_admin_approval: bool
    created_at: datetime


class DashboardActionQueue(BaseModel):
    """Live operational backlog of urgent orders requiring staff action."""

    pending_over_12h_count: int
    pending_over_12h_orders: list[DashboardActionOrderItem]
    high_value_pending_count: int
    high_value_pending_orders: list[DashboardActionOrderItem]


class DashboardRiskAlerts(BaseModel):
    """Live counts of high-risk, duplicate, and fake-suggestion alerts."""

    high_risk_pending_count: int
    duplicate_pending_count: int
    fake_blacklist_suggestions_count: int


class DashboardResponse(BaseModel):
    """Admin dashboard order counts by status, cash summary, action queue, and risk alerts."""

    range: DashboardRange
    start_date: date | None
    end_date: date | None
    is_limited_view: bool
    total_orders: int
    counts_by_status: dict[str, int]
    cash: DashboardCashSummary | None
    action_queue: DashboardActionQueue
    risk_alerts: DashboardRiskAlerts
