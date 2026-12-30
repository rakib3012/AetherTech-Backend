"""Admin Dashboard metrics service with Asia/Dhaka date boundaries and RBAC (T14)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ALL_ORDER_STATUSES, ROLE_OPERATOR
from core.exceptions import PermissionDeniedError, ValidationDomainError
from core.permissions import REPORT_VIEW
from models.admin import AdminUser
from models.order import Order
from repositories import dashboard_repository
from schemas.dashboard import (
    DashboardActionOrderItem,
    DashboardActionQueue,
    DashboardCashSummary,
    DashboardRange,
    DashboardResponse,
    DashboardRiskAlerts,
)
from services import risk_service
from services.auth_service import get_admin_permissions

DHAKA_TZ = timezone(timedelta(hours=6))

_MONEY_ZERO = Decimal("0.00")
_MONEY_QUANTUM = Decimal("0.01")
_PENDING_OVER_12H_HOURS = 12
_HIGH_VALUE_THRESHOLD = Decimal("10000.00")
_ADMIN_APPROVAL_THRESHOLD = Decimal("30000.00")
_ACTION_QUEUE_LIMIT = 10

_NON_REVENUE_STATUSES: frozenset[str] = frozenset({"Cancelled", "Fake"})
_COURIER_CASH_STATUSES: frozenset[str] = frozenset({"Sent to courier", "Shipped"})
_REALIZED_STATUSES: frozenset[str] = frozenset({"Delivered"})
_LOST_STATUSES: frozenset[str] = frozenset({"Returned", "Cancelled", "Fake"})


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _to_action_order_item(
    order: Order,
    *,
    now_utc: datetime,
) -> DashboardActionOrderItem:
    delta_seconds = max(0, int((now_utc - _as_utc(order.created_at)).total_seconds()))
    assessment = order.risk_assessment
    return DashboardActionOrderItem(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        name=order.name,
        phone=order.phone,
        total=order.total,
        risk_score=assessment.score if assessment is not None else None,
        risk_band=assessment.band if assessment is not None else None,
        age_hours=delta_seconds // 3600,
        requires_admin_approval=order.total >= _ADMIN_APPROVAL_THRESHOLD,
        created_at=order.created_at,
    )


def _dhaka_day_start_utc(calendar_date: date) -> datetime:
    """Convert midnight at Asia/Dhaka (UTC+6) to a timezone-aware UTC datetime."""
    dhaka_midnight = datetime(
        calendar_date.year,
        calendar_date.month,
        calendar_date.day,
        0,
        0,
        0,
        tzinfo=DHAKA_TZ,
    )
    return dhaka_midnight.astimezone(UTC)


def _resolve_date_bounds(
    *,
    date_range: DashboardRange,
    start_date: date | None,
    end_date: date | None,
    now_utc: datetime,
) -> tuple[date | None, date | None, datetime | None, datetime | None]:
    today_dhaka = now_utc.astimezone(DHAKA_TZ).date()

    if date_range == "all":
        return None, None, None, None

    if date_range == "today":
        return (
            today_dhaka,
            today_dhaka,
            _dhaka_day_start_utc(today_dhaka),
            _dhaka_day_start_utc(today_dhaka + timedelta(days=1)),
        )

    if date_range == "yesterday":
        yesterday = today_dhaka - timedelta(days=1)
        return (
            yesterday,
            yesterday,
            _dhaka_day_start_utc(yesterday),
            _dhaka_day_start_utc(today_dhaka),
        )

    if date_range == "7d":
        start = today_dhaka - timedelta(days=6)
        return (
            start,
            today_dhaka,
            _dhaka_day_start_utc(start),
            _dhaka_day_start_utc(today_dhaka + timedelta(days=1)),
        )

    if date_range == "month":
        month_start = today_dhaka.replace(day=1)
        return (
            month_start,
            today_dhaka,
            _dhaka_day_start_utc(month_start),
            _dhaka_day_start_utc(today_dhaka + timedelta(days=1)),
        )

    # date_range == "custom"
    if start_date is None or end_date is None:
        raise ValidationDomainError(
            "Both start_date and end_date are required for custom range.",
            field_errors={
                "start_date": "Provide start_date and end_date for custom range.",
                "end_date": "Provide start_date and end_date for custom range.",
            },
        )
    if start_date > end_date:
        raise ValidationDomainError(
            "start_date must be on or before end_date.",
            field_errors={"start_date": "start_date cannot be after end_date."},
        )
    return (
        start_date,
        end_date,
        _dhaka_day_start_utc(start_date),
        _dhaka_day_start_utc(end_date + timedelta(days=1)),
    )


async def get_admin_dashboard(
    db: AsyncSession,
    *,
    actor: AdminUser,
    date_range: DashboardRange = "today",
    start_date: date | None = None,
    end_date: date | None = None,
    now_utc: datetime | None = None,
) -> DashboardResponse:
    """Return status counts and cash summary, enforcing Operator's limited view."""
    perms = frozenset(await get_admin_permissions(db, actor.role))
    if REPORT_VIEW not in perms:
        raise PermissionDeniedError(f"Missing required permission: {REPORT_VIEW}")

    effective_now = now_utc or datetime.now(UTC)
    is_limited_view = actor.role == ROLE_OPERATOR
    effective_range: DashboardRange = "today" if is_limited_view else date_range
    effective_start_input = None if is_limited_view else start_date
    effective_end_input = None if is_limited_view else end_date

    resolved_start, resolved_end, start_utc, end_utc = _resolve_date_bounds(
        date_range=effective_range,
        start_date=effective_start_input,
        end_date=effective_end_input,
        now_utc=effective_now,
    )

    aggregates = await dashboard_repository.get_order_status_aggregates(
        db,
        start_utc=start_utc,
        end_utc=end_utc,
    )

    counts_by_status: dict[str, int] = {
        status_name: aggregates.get(status_name, (0, _MONEY_ZERO))[0]
        for status_name in ALL_ORDER_STATUSES
    }
    total_orders = sum(counts_by_status.values())

    cash: DashboardCashSummary | None = None
    if not is_limited_view:
        revenue = sum(
            (
                aggregates.get(status_name, (0, _MONEY_ZERO))[1]
                for status_name in ALL_ORDER_STATUSES
                if status_name not in _NON_REVENUE_STATUSES
            ),
            _MONEY_ZERO,
        ).quantize(_MONEY_QUANTUM)
        courier_cash = sum(
            (
                aggregates.get(status_name, (0, _MONEY_ZERO))[1]
                for status_name in _COURIER_CASH_STATUSES
            ),
            _MONEY_ZERO,
        ).quantize(_MONEY_QUANTUM)
        realized = sum(
            (
                aggregates.get(status_name, (0, _MONEY_ZERO))[1]
                for status_name in _REALIZED_STATUSES
            ),
            _MONEY_ZERO,
        ).quantize(_MONEY_QUANTUM)
        lost = sum(
            (
                aggregates.get(status_name, (0, _MONEY_ZERO))[1]
                for status_name in _LOST_STATUSES
            ),
            _MONEY_ZERO,
        ).quantize(_MONEY_QUANTUM)
        cash = DashboardCashSummary(
            revenue=revenue,
            courier_cash=courier_cash,
            advance=_MONEY_ZERO,
            realized=realized,
            lost=lost,
        )

    cutoff_12h = effective_now - timedelta(hours=_PENDING_OVER_12H_HOURS)
    (
        pending_over_12h_count,
        pending_over_12h_rows,
    ) = await dashboard_repository.get_pending_over_cutoff(
        db,
        cutoff_utc=cutoff_12h,
        limit=_ACTION_QUEUE_LIMIT,
    )
    (
        high_value_pending_count,
        high_value_pending_rows,
    ) = await dashboard_repository.get_high_value_pending_orders(
        db,
        min_total=_HIGH_VALUE_THRESHOLD,
        limit=_ACTION_QUEUE_LIMIT,
    )
    _, fake_threshold = await risk_service.load_risk_config(db)
    (
        high_risk_pending_count,
        duplicate_pending_count,
        fake_blacklist_suggestions_count,
    ) = await dashboard_repository.get_risk_alert_counts(
        db,
        min_fake_count=fake_threshold,
    )

    action_queue = DashboardActionQueue(
        pending_over_12h_count=pending_over_12h_count,
        pending_over_12h_orders=[
            _to_action_order_item(order, now_utc=effective_now)
            for order in pending_over_12h_rows
        ],
        high_value_pending_count=high_value_pending_count,
        high_value_pending_orders=[
            _to_action_order_item(order, now_utc=effective_now)
            for order in high_value_pending_rows
        ],
    )
    risk_alerts = DashboardRiskAlerts(
        high_risk_pending_count=high_risk_pending_count,
        duplicate_pending_count=duplicate_pending_count,
        fake_blacklist_suggestions_count=fake_blacklist_suggestions_count,
    )

    return DashboardResponse(
        range=effective_range,
        start_date=resolved_start,
        end_date=resolved_end,
        is_limited_view=is_limited_view,
        total_orders=total_orders,
        counts_by_status=counts_by_status,
        cash=cash,
        action_queue=action_queue,
        risk_alerts=risk_alerts,
    )
