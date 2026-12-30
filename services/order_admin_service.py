"""Admin order list/detail, state machine, value rules, notes, RMA and custom orders."""

from __future__ import annotations

import contextlib
import csv
import io
import logging
import secrets
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal, cast

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ROLE_OPERATOR, TRUST_LEVEL_TRUSTED, TRUST_LEVEL_VIP
from core.exceptions import (
    ConflictError,
    IntegrationError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import (
    INVENTORY_APPROVE_RESTOCK,
    ORDER_CANCEL,
    ORDER_CONFIRM_HIGH_VALUE,
    ORDER_CREATE_CUSTOM,
    ORDER_DELETE,
    ORDER_DISPATCH,
    ORDER_EDIT,
    ORDER_EXPORT,
    ORDER_MARK_FAKE,
    ORDER_RECORD_RETURN,
    ORDER_UPDATE_STATUS,
)
from integrations.steadfast import CourierInterface
from models.admin import AdminUser
from models.base import utc_now
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from models.order_note import OrderNote
from models.order_return import OrderReturn
from models.risk_assessment import RiskAssessment
from repositories import (
    audit_repository,
    blacklist_repository,
    coupon_repository,
    courier_repository,
    fraud_cache_repository,
    inventory_repository,
    order_repository,
    risk_repository,
    storefront_repository,
)
from schemas.order_admin import (
    CALL_LOG_OUTCOMES,
    AdminOrderCallLogCreateRequest,
    AdminOrderCallLogResponse,
    AdminOrderCustomCreateRequest,
    AdminOrderDeliveryTrustResponse,
    AdminOrderDetailResponse,
    AdminOrderDuplicateCancelRequest,
    AdminOrderDuplicateMergeRequest,
    AdminOrderEditRequest,
    AdminOrderItemResponse,
    AdminOrderLinkedDuplicateResponse,
    AdminOrderListItem,
    AdminOrderListResponse,
    AdminOrderNoteCreateRequest,
    AdminOrderNoteResponse,
    AdminOrderReturnCreateRequest,
    AdminOrderReturnResponse,
    AdminOrderReturnUpdateRequest,
    AdminOrderRiskAssessmentResponse,
    AdminOrderRiskReason,
    AdminOrderStatus,
    AdminOrderStatusUpdateRequest,
    AdminOrderTimelineEventResponse,
    OrderReturnOutcome,
    OrderReturnReason,
)
from schemas.storefront import CartValidateRequest, CartValidationItem
from services import courier_service
from services.auth_service import get_admin_permissions
from services.customer_service import CANCEL_REQUEST_NOTE_PREFIX
from services.inventory_service import (
    OrderStockItem,
    approve_return_restock_for_order,
    confirm_deduct_stock_for_order,
    release_order_reservations,
    reserve_stock_for_order,
    restore_stock_for_order,
)
from services.risk_service import (
    assess_and_store_order_risk,
    derive_trust_level,
    reapply_value_rules_on_order_edit,
)
from services.storefront_service import validate_cart
from utils.phone import normalize_bd_phone

_ACTIVE_ORDER_STATUSES = (
    "Pending",
    "Hold",
    "Confirmed",
    "Sent to courier",
    "Shipped",
)
_TRANSITION_TARGETS: dict[str, tuple[str, ...]] = {
    "Pending": ("Confirmed", "Hold", "Cancelled", "Fake"),
    "Hold": ("Confirmed", "Cancelled"),
    "Confirmed": ("Sent to courier", "Hold", "Cancelled"),
    "Sent to courier": ("Shipped", "Delivered", "Returned", "Hold", "Cancelled"),
    "Shipped": ("Delivered", "Returned", "Hold"),
}
_TRANSITIONS: dict[str, frozenset[str]] = {
    key: frozenset(targets) for key, targets in _TRANSITION_TARGETS.items()
}
_DUPLICATE_CANCELLABLE_STATUSES: frozenset[str] = frozenset(
    {"Pending", "Hold", "Confirmed"}
)
_TARGET_PERMISSIONS: dict[str, str] = {
    "Confirmed": ORDER_UPDATE_STATUS,
    "Hold": ORDER_UPDATE_STATUS,
    "Cancelled": ORDER_CANCEL,
    "Fake": ORDER_MARK_FAKE,
    "Sent to courier": ORDER_DISPATCH,
    "Shipped": ORDER_UPDATE_STATUS,
    "Delivered": ORDER_UPDATE_STATUS,
    "Returned": ORDER_UPDATE_STATUS,
}
# PRD 6.2 value thresholds:
# - Tk 10,000+: requires confirmation call log before Confirm (Trusted/VIP skip this).
# - Tk 30,000+: only Admin or Super Admin (order:confirm_high_value) can confirm.
_MEDIUM_VALUE_THRESHOLD = Decimal("10000.00")
_HIGH_VALUE_THRESHOLD = Decimal("30000.00")
_TIMELINE_EVENT_ORDER: dict[str, int] = {
    "status_change": 0,
    "call_log": 1,
    "note": 2,
}
# Bangladesh has no daylight saving; a fixed UTC+6 offset avoids a tzdata dependency.
_DHAKA_TZ = timezone(timedelta(hours=6), name="Asia/Dhaka")
logger = logging.getLogger(__name__)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def _permissions(db: AsyncSession, actor: AdminUser) -> frozenset[str]:
    return frozenset(await get_admin_permissions(db, actor.role))


def _require_permission(perms: frozenset[str], permission_key: str) -> None:
    if permission_key not in perms:
        raise PermissionDeniedError(f"Missing required permission: {permission_key}")


async def _get_order_trust_level(db: AsyncSession, order: Order) -> str:
    delivered_count = await risk_repository.count_orders_by_phone_and_statuses(
        db,
        phone=order.phone,
        statuses=("Delivered",),
        exclude_order_id=order.id,
    )
    returned_or_fake_count = await risk_repository.count_orders_by_phone_and_statuses(
        db,
        phone=order.phone,
        statuses=("Returned", "Fake"),
        exclude_order_id=order.id,
    )
    delivered_spend = await risk_repository.sum_delivered_total_by_phone(
        db,
        phone=order.phone,
        exclude_order_id=order.id,
    )
    entry = await blacklist_repository.get_by_phone(db, order.phone)
    is_blacklisted = entry is not None and not entry.is_whitelisted
    is_whitelisted = entry is not None and entry.is_whitelisted
    trust_level = derive_trust_level(
        delivered_count=delivered_count,
        returned_or_fake_count=returned_or_fake_count,
        delivered_spend=delivered_spend,
        is_blacklisted=is_blacklisted,
    )
    if is_whitelisted and not is_blacklisted and trust_level != TRUST_LEVEL_VIP:
        return TRUST_LEVEL_TRUSTED
    return trust_level


def _allowed_transitions(perms: frozenset[str], order: Order) -> list[AdminOrderStatus]:
    targets: list[AdminOrderStatus] = []
    for target in _TRANSITION_TARGETS.get(order.status, ()):
        required = _TARGET_PERMISSIONS.get(target)
        if required is None or required not in perms:
            continue
        if (
            target == "Confirmed"
            and order.total >= _HIGH_VALUE_THRESHOLD
            and ORDER_CONFIRM_HIGH_VALUE not in perms
        ):
            continue
        targets.append(cast(AdminOrderStatus, target))
    return targets


async def _ensure_transition_allowed(
    db: AsyncSession,
    perms: frozenset[str],
    order: Order,
    target: str,
) -> None:
    if target not in _TRANSITIONS.get(order.status, frozenset()):
        raise ValidationDomainError(
            f"Cannot change order status from '{order.status}' to '{target}'.",
            field_errors={"status": f"Transition {order.status} -> {target} is not allowed."},
        )
    required = _TARGET_PERMISSIONS.get(target)
    if required is not None:
        _require_permission(perms, required)
    if target == "Confirmed":
        if order.total >= _HIGH_VALUE_THRESHOLD and ORDER_CONFIRM_HIGH_VALUE not in perms:
            raise PermissionDeniedError(
                "Orders of Tk 30,000 or more can only be confirmed by Admin or Super Admin."
            )
        if order.total >= _MEDIUM_VALUE_THRESHOLD:
            trust_level = await _get_order_trust_level(db, order)
            if trust_level not in ("Trusted", "VIP"):
                call_log_count = await order_repository.count_call_logs(db, order.id)
                if call_log_count == 0:
                    raise ConflictError(
                        "A confirmation call log is required before confirming orders "
                        "of Tk 10,000 or more.",
                        code="call_log_required",
                    )


def _order_stock_items(items: list[OrderItem]) -> list[OrderStockItem]:
    return [OrderStockItem(variant_id=item.variant_id, qty=item.qty) for item in items]


def _csv_safe(value: object) -> str:
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@"):
        return f"'{text}"
    return text


def _extract_risk_reason_labels(raw_reasons: Any) -> list[str]:
    """Extract readable reason strings from stored RiskAssessment.reasons JSONB."""
    if not isinstance(raw_reasons, list):
        return []
    labels: list[str] = []
    for item in raw_reasons:
        if isinstance(item, dict):
            raw_label = item.get("label") or item.get("reason") or item.get("code")
            if isinstance(raw_label, str) and raw_label.strip():
                labels.append(raw_label.strip())
        elif isinstance(item, str) and item.strip():
            labels.append(item.strip())
    return labels


def _parse_risk_reasons(raw_reasons: Any) -> list[AdminOrderRiskReason]:
    """Parse stored RiskAssessment.reasons JSONB into typed AdminOrderRiskReason entries."""
    if not isinstance(raw_reasons, list):
        return []
    parsed: list[AdminOrderRiskReason] = []
    for item in raw_reasons:
        if isinstance(item, dict):
            raw_label = item.get("label") or item.get("reason") or item.get("code")
            label = raw_label.strip() if isinstance(raw_label, str) else ""
            if not label:
                continue
            raw_code = item.get("code")
            code = str(raw_code).strip() if isinstance(raw_code, str) and raw_code.strip() else None
            raw_pts = item.get("points")
            points = (
                int(raw_pts)
                if isinstance(raw_pts, (int, float)) and not isinstance(raw_pts, bool)
                else None
            )
            parsed.append(AdminOrderRiskReason(code=code, label=label, points=points))
        elif isinstance(item, str) and item.strip():
            parsed.append(AdminOrderRiskReason(code=None, label=item.strip(), points=None))
    return parsed


def _build_risk_assessment_dto(
    assessment: RiskAssessment | None,
) -> AdminOrderRiskAssessmentResponse | None:
    if assessment is None:
        return None
    return AdminOrderRiskAssessmentResponse(
        score=assessment.score,
        band=assessment.band,
        reasons=_parse_risk_reasons(assessment.reasons),
        external_ratio=assessment.external_ratio,
        created_at=assessment.created_at,
    )


async def _build_delivery_trust(
    db: AsyncSession,
    *,
    order: Order,
    assessment: RiskAssessment | None,
) -> AdminOrderDeliveryTrustResponse:
    """Build Delivery Trust summary from own order history, DB fraud cache, and blacklist."""
    status_counts = await order_repository.get_phone_order_status_counts(db, order.phone)
    total_orders = sum(status_counts.values())
    delivered_count = status_counts.get("Delivered", 0)
    returned_count = status_counts.get("Returned", 0)
    cancelled_count = status_counts.get("Cancelled", 0)
    fake_count = status_counts.get("Fake", 0)

    own_delivery_ratio: Decimal | None = None
    completed_for_ratio = delivered_count + returned_count
    if completed_for_ratio > 0:
        own_delivery_ratio = (
            (Decimal(delivered_count) * Decimal("100")) / Decimal(completed_for_ratio)
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    delivered_spend = await risk_repository.sum_delivered_total_by_phone(db, phone=order.phone)
    blacklist_entry = await blacklist_repository.get_by_phone(db, order.phone)
    is_blacklisted = blacklist_entry is not None and not blacklist_entry.is_whitelisted
    is_whitelisted = blacklist_entry is not None and blacklist_entry.is_whitelisted

    customer_segment: str = derive_trust_level(
        delivered_count=delivered_count,
        returned_or_fake_count=returned_count + fake_count,
        delivered_spend=delivered_spend,
        is_blacklisted=is_blacklisted,
    )
    if is_whitelisted and not is_blacklisted and customer_segment != TRUST_LEVEL_VIP:
        customer_segment = TRUST_LEVEL_TRUSTED

    phone_hash = fraud_cache_repository.hash_phone_for_cache(order.phone)
    cached_fraud = await fraud_cache_repository.get_by_phone_hash(db, phone_hash)

    external_ratio: Decimal | None = assessment.external_ratio if assessment is not None else None
    external_total_parcels: int | None = None
    external_delivered_parcels: int | None = None
    external_cancelled_parcels: int | None = None
    external_provider_status: str = "not_checked"

    if cached_fraud is not None and isinstance(cached_fraud.result, dict):
        payload = cached_fraud.result
        external_total_parcels = int(payload.get("total_parcels", 0))
        external_delivered_parcels = int(payload.get("delivered_parcels", 0))
        external_cancelled_parcels = int(payload.get("cancelled_parcels", 0))
        raw_ratio = payload.get("delivery_ratio")
        if raw_ratio is not None:
            with contextlib.suppress(InvalidOperation, ValueError):
                external_ratio = Decimal(str(raw_ratio)).quantize(Decimal("0.01"))
        external_provider_status = "cached"
    elif assessment is not None:
        raw_reasons = assessment.reasons if isinstance(assessment.reasons, list) else []
        if any(
            isinstance(r, dict) and r.get("code") == "fraud_provider_failed_open"
            for r in raw_reasons
        ):
            external_provider_status = "unavailable"

    return AdminOrderDeliveryTrustResponse(
        total_orders=total_orders,
        delivered_count=delivered_count,
        returned_count=returned_count,
        cancelled_count=cancelled_count,
        fake_count=fake_count,
        own_delivery_ratio=own_delivery_ratio,
        external_ratio=external_ratio,
        external_total_parcels=external_total_parcels,
        external_delivered_parcels=external_delivered_parcels,
        external_cancelled_parcels=external_cancelled_parcels,
        external_provider_status=external_provider_status,
        is_blacklisted=is_blacklisted,
        is_whitelisted=is_whitelisted,
        customer_segment=customer_segment,
    )


async def _build_detail(
    db: AsyncSession,
    *,
    order: Order,
    actor: AdminUser,
) -> AdminOrderDetailResponse:
    perms = await _permissions(db, actor)
    items = await order_repository.get_order_items(db, order.id)
    history_rows = await order_repository.get_order_history_rows(db, order.id)
    note_rows = await order_repository.get_order_notes_rows(db, order.id)
    call_log_rows = await order_repository.get_order_call_logs_rows(db, order.id)
    return_rows = await order_repository.get_order_returns_rows(db, order.id)
    restocked_ids = await order_repository.get_restocked_approval_ids(
        db,
        order_id=order.id,
        approval_ids=[record.id for record, _, _ in return_rows],
    )
    duplicate_order_number: str | None = None
    if order.duplicate_of_id is not None:
        duplicate = await order_repository.get_order_by_id(
            db,
            order.duplicate_of_id,
            include_deleted=True,
        )
        duplicate_order_number = duplicate.order_number if duplicate is not None else None
    linked_duplicate_rows = await order_repository.list_linked_duplicates_for_order(
        db,
        order.id,
    )

    cancel_request_note: str | None = None
    for entry, _ in reversed(history_rows):
        if (
            entry.admin_id is None
            and entry.note is not None
            and entry.note.startswith(CANCEL_REQUEST_NOTE_PREFIX)
        ):
            cancel_request_note = entry.note
            break

    coupon_redemption = await coupon_repository.get_order_coupon_redemption(db, order.id)
    coupon_code = coupon_redemption[0] if coupon_redemption is not None else None
    coupon_discount = (
        coupon_redemption[1] if coupon_redemption is not None else Decimal("0.00")
    )
    consignment_row = await courier_repository.get_consignment_by_order_id(
        db,
        order.id,
        load_events=True,
    )
    consignment_dto = (
        courier_service.serialize_consignment(consignment_row)
        if consignment_row is not None
        else None
    )

    stored_assessment = await risk_repository.get_by_order_id(db, order.id)
    risk_assessment_dto = _build_risk_assessment_dto(stored_assessment)
    delivery_trust_dto = await _build_delivery_trust(
        db,
        order=order,
        assessment=stored_assessment,
    )

    trust_level = await _get_order_trust_level(db, order)
    confirm_requires_call_log = False
    confirm_blocked_reason: str | None = None
    if "Confirmed" in _TRANSITIONS.get(order.status, frozenset()):
        if order.total >= _HIGH_VALUE_THRESHOLD and ORDER_CONFIRM_HIGH_VALUE not in perms:
            confirm_blocked_reason = (
                "Orders of Tk 30,000 or more can only be confirmed by Admin or Super Admin."
            )
        elif (
            order.total >= _MEDIUM_VALUE_THRESHOLD
            and trust_level not in ("Trusted", "VIP")
            and len(call_log_rows) == 0
        ):
            confirm_requires_call_log = True
            confirm_blocked_reason = (
                "A confirmation call log is required before confirming orders of Tk 10,000 or more."
            )

    timeline_events: list[AdminOrderTimelineEventResponse] = [
        AdminOrderTimelineEventResponse(
            event_type="status_change",
            id=entry.id,
            created_at=entry.created_at,
            actor_name=admin_name,
            summary=(
                f"{entry.from_status} -> {entry.to_status}"
                if entry.from_status
                else f"Order placed ({entry.to_status})"
            ),
            detail=entry.note,
            from_status=entry.from_status,
            to_status=entry.to_status,
            admin_id=entry.admin_id,
            admin_name=admin_name,
            note=entry.note,
        )
        for entry, admin_name in history_rows
    ]
    timeline_events.extend(
        AdminOrderTimelineEventResponse(
            event_type="note",
            id=note.id,
            created_at=note.created_at,
            actor_name=admin_name,
            summary="Internal note added",
            detail=note.note,
            admin_id=note.admin_id,
            admin_name=admin_name,
            note=note.note,
        )
        for note, admin_name in note_rows
    )
    timeline_events.extend(
        AdminOrderTimelineEventResponse(
            event_type="call_log",
            id=call_log.id,
            created_at=call_log.called_at,
            actor_name=admin_name,
            summary=f"Call logged: {call_log.outcome.replace('_', ' ')}",
            detail=call_log.note,
            outcome=call_log.outcome,
            admin_id=call_log.admin_id,
            admin_name=admin_name,
            note=call_log.note,
        )
        for call_log, admin_name in call_log_rows
    )
    timeline_events.sort(
        key=lambda event: (
            _as_utc(event.created_at),
            _TIMELINE_EVENT_ORDER.get(event.event_type, 99),
            event.id,
        )
    )

    return AdminOrderDetailResponse(
        id=order.id,
        order_number=order.order_number,
        status=cast(AdminOrderStatus, order.status),
        name=order.name,
        phone=order.phone,
        district=order.district,
        thana=order.thana,
        address=order.address,
        note=order.note,
        offers_opt_in=order.offers_opt_in,
        subtotal=order.subtotal,
        discount=order.discount,
        coupon_code=coupon_code,
        coupon_discount=coupon_discount,
        delivery_charge=order.delivery_charge,
        delivery_reason=cast(
            Literal["zone_rate", "product_rate", "free"],
            order.delivery_reason,
        ),
        total=order.total,
        payment_method=order.payment_method,
        ip=order.ip,
        user_agent=order.user_agent,
        duplicate_of_id=order.duplicate_of_id,
        duplicate_of_order_number=duplicate_order_number,
        linked_duplicates=[
            AdminOrderLinkedDuplicateResponse(
                id=dup.id,
                order_number=dup.order_number,
                status=cast(AdminOrderStatus, dup.status),
                total=dup.total,
                created_at=dup.created_at,
            )
            for dup in linked_duplicate_rows
        ],
        created_at=order.created_at,
        updated_at=order.updated_at,
        items=[
            AdminOrderItemResponse(
                id=item.id,
                variant_id=item.variant_id,
                name=item.name,
                sku=item.sku,
                attributes=dict(item.attributes),
                price=item.price,
                qty=item.qty,
                line_total=item.price * item.qty,
            )
            for item in items
        ],
        notes=[
            AdminOrderNoteResponse(
                id=note.id,
                admin_id=note.admin_id,
                admin_name=admin_name,
                note=note.note,
                created_at=note.created_at,
            )
            for note, admin_name in note_rows
        ],
        call_logs=[
            AdminOrderCallLogResponse(
                id=call_log.id,
                order_id=call_log.order_id,
                admin_id=call_log.admin_id,
                admin_name=admin_name,
                outcome=cast(CALL_LOG_OUTCOMES, call_log.outcome),
                note=call_log.note,
                called_at=call_log.called_at,
                created_at=call_log.created_at,
            )
            for call_log, admin_name in call_log_rows
        ],
        timeline=timeline_events,
        returns=[
            AdminOrderReturnResponse(
                id=record.id,
                order_item_id=record.order_item_id,
                item_name=item.name,
                item_sku=item.sku,
                reason=cast(OrderReturnReason, record.reason),
                note=record.note,
                outcome=cast(OrderReturnOutcome, record.outcome),
                created_by=record.created_by,
                created_by_name=creator_name,
                restocked=record.id in restocked_ids,
                created_at=record.created_at,
                updated_at=record.updated_at,
            )
            for record, creator_name, item in return_rows
        ],
        allowed_transitions=_allowed_transitions(perms, order),
        confirm_requires_call_log=confirm_requires_call_log,
        confirm_blocked_reason=confirm_blocked_reason,
        cancel_requested=cancel_request_note is not None,
        cancel_request_note=cancel_request_note,
        consignment=consignment_dto,
        risk_assessment=risk_assessment_dto,
        delivery_trust=delivery_trust_dto,
    )


async def get_admin_order_detail(
    db: AsyncSession,
    *,
    order_id: int,
    actor: AdminUser,
) -> AdminOrderDetailResponse:
    """Return full admin order detail with timeline, notes and RMA records."""
    order = await order_repository.get_order_by_id(db, order_id)
    if order is None:
        raise NotFoundError("Order not found.")
    return await _build_detail(db, order=order, actor=actor)


async def list_admin_orders(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    status: AdminOrderStatus | None = None,
    search: str | None = None,
    product_id: int | None = None,
) -> AdminOrderListResponse:
    """Return paginated admin order list with filters and total count."""
    rows, total = await order_repository.list_admin_orders(
        db,
        page=page,
        page_size=page_size,
        status=status,
        search=search,
        product_id=product_id,
    )
    cancel_requested_ids = await order_repository.get_cancel_requested_order_ids(
        db,
        [order.id for order, _ in rows],
        note_prefix=CANCEL_REQUEST_NOTE_PREFIX,
    )
    duplicate_parent_ids = [
        order.duplicate_of_id
        for order, _ in rows
        if order.duplicate_of_id is not None
    ]
    duplicate_order_numbers = await order_repository.get_order_numbers_by_ids(
        db,
        duplicate_parent_ids,
    )
    return AdminOrderListResponse(
        items=[
            AdminOrderListItem(
                id=order.id,
                order_number=order.order_number,
                status=cast(AdminOrderStatus, order.status),
                name=order.name,
                phone=order.phone,
                district=order.district,
                thana=order.thana,
                total=order.total,
                payment_method=order.payment_method,
                item_count=item_count,
                cancel_requested=order.id in cancel_requested_ids,
                risk_score=order.risk_assessment.score if order.risk_assessment else None,
                risk_band=order.risk_assessment.band if order.risk_assessment else None,
                risk_reasons=(
                    _extract_risk_reason_labels(order.risk_assessment.reasons)
                    if order.risk_assessment
                    else []
                ),
                external_ratio=(
                    order.risk_assessment.external_ratio if order.risk_assessment else None
                ),
                duplicate_of_id=order.duplicate_of_id,
                duplicate_of_order_number=(
                    duplicate_order_numbers.get(order.duplicate_of_id)
                    if order.duplicate_of_id is not None
                    else None
                ),
                created_at=order.created_at,
            )
            for order, item_count in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


async def _apply_order_cancellation(
    db: AsyncSession,
    *,
    order: Order,
    actor_id: int,
    note: str | None,
    now: datetime,
) -> str:
    """Cancel a validated order, release/restore stock once, and record status history.

    Does not commit or roll back; caller owns the transaction.
    """
    before_status = order.status
    await restore_stock_for_order(
        db,
        order_id=order.id,
        reason="order_cancel_restore",
        admin_id=actor_id,
        note=note,
    )
    order.status = "Cancelled"
    order.updated_at = now
    await order_repository.create_status_history(
        db,
        OrderStatusHistory(
            order_id=order.id,
            from_status=before_status,
            to_status="Cancelled",
            admin_id=actor_id,
            note=note,
        ),
    )
    return before_status


async def update_order_status(
    db: AsyncSession,
    *,
    order_id: int,
    payload: AdminOrderStatusUpdateRequest,
    actor: AdminUser,
    ip: str,
    courier_adapter: CourierInterface | None = None,
) -> AdminOrderDetailResponse:
    """Apply a state machine transition with value rules and stock side effects."""
    perms = await _permissions(db, actor)
    confirmed_successfully = False
    try:
        order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if order is None:
            raise NotFoundError("Order not found.")
        target = payload.status
        await _ensure_transition_allowed(db, perms, order, target)

        items = await order_repository.get_order_items(db, order.id)
        before_status = order.status
        final_status = target
        note = payload.note
        action = "order.status_change"

        if target == "Confirmed":
            result = await confirm_deduct_stock_for_order(
                db,
                order_id=order.id,
                items=_order_stock_items(items),
                admin_id=actor.id,
            )
            if not result.success:
                final_status = "Hold"
                short_note = result.note or "Insufficient usable stock."
                note = f"{note} — {short_note}" if note else short_note
            else:
                confirmed_successfully = True
                if order.total >= _MEDIUM_VALUE_THRESHOLD:
                    action = "order.high_value_confirm"

        now = utc_now()
        if target == "Cancelled":
            await _apply_order_cancellation(
                db,
                order=order,
                actor_id=actor.id,
                note=note,
                now=now,
            )
        else:
            if target == "Fake":
                await restore_stock_for_order(
                    db,
                    order_id=order.id,
                    reason="order_fake_restore",
                    admin_id=actor.id,
                    note=note,
                )
            order.status = final_status
            order.updated_at = now
            await order_repository.create_status_history(
                db,
                OrderStatusHistory(
                    order_id=order.id,
                    from_status=before_status,
                    to_status=final_status,
                    admin_id=actor.id,
                    note=note,
                ),
            )
        audit_after: dict[str, object] = {
            "status": final_status,
            "requested_status": target,
            "total": str(order.total),
            "note": note,
        }
        if action == "order.high_value_confirm":
            audit_after["order_total"] = str(order.total)
            audit_after["approved_at"] = now.isoformat()
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action=action,
            entity=f"order:{order.id}",
            before={"status": before_status},
            after=audit_after,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    if confirmed_successfully and courier_adapter is not None and ORDER_DISPATCH in perms:
        try:
            await courier_service.dispatch_order_to_courier(
                db,
                order_id=order_id,
                actor=actor,
                ip=ip,
                courier_adapter=courier_adapter,
            )
        except IntegrationError:
            logger.warning(
                "Auto-dispatch to Steadfast failed after order confirmation; "
                "order remains Confirmed for manual retry",
                extra={"order_id": order_id},
            )

    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def merge_duplicate_order(
    db: AsyncSession,
    *,
    order_id: int,
    payload: AdminOrderDuplicateMergeRequest,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Link a duplicate order to its original, add timeline notes on both, and cancel it."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_UPDATE_STATUS)
    _require_permission(perms, ORDER_CANCEL)

    try:
        order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if order is None:
            raise NotFoundError("Order not found.")

        target_id = (
            payload.target_order_id
            if payload.target_order_id is not None
            else order.duplicate_of_id
        )
        if target_id is None:
            raise ValidationDomainError(
                "A target original order is required to merge.",
                field_errors={"target_order_id": "Specify the original order to merge into."},
            )
        if target_id == order.id:
            raise ValidationDomainError(
                "An order cannot be merged into itself.",
                field_errors={"target_order_id": "Target order must be different from this order."},
            )

        target_order = await order_repository.get_order_by_id(db, target_id)
        if target_order is None:
            raise NotFoundError("Target original order not found.")

        if (
            "Cancelled" not in _TRANSITIONS.get(order.status, frozenset())
            or order.status not in _DUPLICATE_CANCELLABLE_STATUSES
        ):
            raise ConflictError(
                f"Cannot merge and cancel order in status '{order.status}'.",
                code="invalid_order_status",
            )

        before_duplicate_of_id = order.duplicate_of_id
        order.duplicate_of_id = target_order.id

        now = utc_now()
        staff_suffix = f" — {payload.note}" if payload.note else ""
        history_note = f"Merged as duplicate into #{target_order.order_number}{staff_suffix}"
        before_status = await _apply_order_cancellation(
            db,
            order=order,
            actor_id=actor.id,
            note=history_note,
            now=now,
        )

        await order_repository.create_order_note(
            db,
            OrderNote(
                order_id=order.id,
                admin_id=actor.id,
                note=f"Merged into original order #{target_order.order_number}{staff_suffix}",
            ),
        )
        await order_repository.create_order_note(
            db,
            OrderNote(
                order_id=target_order.id,
                admin_id=actor.id,
                note=f"Merged duplicate order #{order.order_number} into this order{staff_suffix}",
            ),
        )

        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.duplicate_merged",
            entity=f"order:{order.id}",
            before={
                "status": before_status,
                "duplicate_of_id": before_duplicate_of_id,
            },
            after={
                "status": "Cancelled",
                "duplicate_of_id": target_order.id,
                "target_order_number": target_order.order_number,
                "note": payload.note,
            },
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def cancel_duplicate_order(
    db: AsyncSession,
    *,
    order_id: int,
    payload: AdminOrderDuplicateCancelRequest,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Cancel a flagged duplicate order through the state machine and stock rules."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_UPDATE_STATUS)
    _require_permission(perms, ORDER_CANCEL)

    try:
        order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if order is None:
            raise NotFoundError("Order not found.")

        if order.duplicate_of_id is None:
            raise ValidationDomainError(
                "This order is not flagged as a duplicate.",
                field_errors={"order_id": "Order is not marked as a duplicate."},
            )

        if (
            "Cancelled" not in _TRANSITIONS.get(order.status, frozenset())
            or order.status not in _DUPLICATE_CANCELLABLE_STATUSES
        ):
            raise ConflictError(
                f"Cannot cancel duplicate order in status '{order.status}'.",
                code="invalid_order_status",
            )

        now = utc_now()
        staff_suffix = f" — {payload.note}" if payload.note else ""
        history_note = f"Cancelled as duplicate{staff_suffix}"
        before_status = await _apply_order_cancellation(
            db,
            order=order,
            actor_id=actor.id,
            note=history_note,
            now=now,
        )

        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.duplicate_cancelled",
            entity=f"order:{order.id}",
            before={
                "status": before_status,
                "duplicate_of_id": order.duplicate_of_id,
            },
            after={
                "status": "Cancelled",
                "duplicate_of_id": order.duplicate_of_id,
                "note": payload.note,
            },
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def update_order_details(
    db: AsyncSession,
    *,
    order_id: int,
    payload: AdminOrderEditRequest,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Apply limited order edits; Operators may edit address and note only."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_EDIT)
    fields = set(payload.model_fields_set)
    if not fields:
        raise ValidationDomainError("No fields were supplied for update.")
    if actor.role == ROLE_OPERATOR:
        forbidden = fields - {"address", "note"}
        if forbidden:
            raise PermissionDeniedError(
                "Operators may edit only the delivery address and note."
            )

    try:
        order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if order is None:
            raise NotFoundError("Order not found.")
        before_total = order.total
        before: dict[str, object] = {
            "name": order.name,
            "phone": order.phone,
            "district": order.district,
            "thana": order.thana,
            "address": order.address,
            "note": order.note,
        }
        profile_changed = False
        pricing_changed = False

        if "name" in fields:
            if payload.name is None or len(payload.name.strip()) < 2:
                raise ValidationDomainError(
                    "Name must be at least 2 characters.",
                    field_errors={"name": "Name must be at least 2 characters long."},
                )
            order.name = payload.name.strip()
            profile_changed = True
        if "phone" in fields:
            if payload.phone is None:
                raise ValidationDomainError(
                    "Phone is required.",
                    field_errors={"phone": "Enter a valid Bangladesh phone number."},
                )
            order.phone = normalize_bd_phone(payload.phone)
            profile_changed = True
        if "district" in fields:
            if payload.district is None or not payload.district.strip():
                raise ValidationDomainError(
                    "District is required.",
                    field_errors={"district": "District cannot be blank."},
                )
            order.district = payload.district.strip()
        if "thana" in fields:
            if payload.thana is None or not payload.thana.strip():
                raise ValidationDomainError(
                    "Thana is required.",
                    field_errors={"thana": "Thana cannot be blank."},
                )
            order.thana = payload.thana.strip()
        if "address" in fields:
            if payload.address is None or not payload.address.strip():
                raise ValidationDomainError(
                    "Address is required.",
                    field_errors={"address": "Address cannot be blank."},
                )
            order.address = payload.address.strip()
        if "note" in fields:
            order.note = payload.note
        if "discount" in fields:
            if payload.discount is None:
                raise ValidationDomainError(
                    "Discount cannot be null.",
                    field_errors={"discount": "Enter a non-negative discount amount."},
                )
            new_discount = payload.discount.quantize(Decimal("0.01"))
            if new_discount > order.subtotal:
                raise ValidationDomainError(
                    "Discount cannot exceed order subtotal.",
                    field_errors={"discount": "Discount cannot exceed order subtotal."},
                )
            before["discount"] = str(order.discount)
            order.discount = new_discount
            pricing_changed = True
        if "delivery_charge" in fields:
            if payload.delivery_charge is None:
                raise ValidationDomainError(
                    "Delivery charge cannot be null.",
                    field_errors={"delivery_charge": "Enter a non-negative delivery charge."},
                )
            before["delivery_charge"] = str(order.delivery_charge)
            order.delivery_charge = payload.delivery_charge.quantize(Decimal("0.01"))
            pricing_changed = True

        if pricing_changed:
            before["total"] = str(before_total)
            order.total = (order.subtotal - order.discount + order.delivery_charge).quantize(
                Decimal("0.01")
            )

        if profile_changed:
            profile = await order_repository.upsert_customer_profile(
                db,
                phone=order.phone,
                name=order.name,
                opt_in=order.offers_opt_in,
            )
            order.customer_profile_id = profile.id

        if order.total != before_total:
            blacklist_entry = await blacklist_repository.get_by_phone(db, order.phone)
            is_blacklisted = blacklist_entry is not None and not blacklist_entry.is_whitelisted
            is_whitelisted = blacklist_entry is not None and blacklist_entry.is_whitelisted
            await reapply_value_rules_on_order_edit(
                db,
                order,
                is_blacklisted=is_blacklisted,
                is_whitelisted=is_whitelisted,
            )

        order.updated_at = utc_now()
        after: dict[str, object] = {
            "name": order.name,
            "phone": order.phone,
            "district": order.district,
            "thana": order.thana,
            "address": order.address,
            "note": order.note,
        }
        if pricing_changed:
            after["discount"] = str(order.discount)
            after["delivery_charge"] = str(order.delivery_charge)
            after["total"] = str(order.total)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.edit",
            entity=f"order:{order.id}",
            before=before,
            after=after,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def add_order_note(
    db: AsyncSession,
    *,
    order_id: int,
    payload: AdminOrderNoteCreateRequest,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Append an internal staff note to an order."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_EDIT)
    try:
        order = await order_repository.get_order_by_id(db, order_id)
        if order is None:
            raise NotFoundError("Order not found.")
        note = await order_repository.create_order_note(
            db,
            OrderNote(order_id=order.id, admin_id=actor.id, note=payload.note),
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.note_added",
            entity=f"order:{order.id}",
            before=None,
            after={"note_id": note.id},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def add_order_call_log(
    db: AsyncSession,
    *,
    order_id: int,
    payload: AdminOrderCallLogCreateRequest,
    actor: AdminUser,
    ip_address: str,
) -> AdminOrderCallLogResponse:
    """Record a staff confirmation call log entry for an order."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_UPDATE_STATUS)
    try:
        order = await order_repository.get_order_by_id(db, order_id)
        if order is None:
            raise NotFoundError("Order not found.")
        called_at = utc_now()
        call_log = await order_repository.add_call_log(
            db,
            order_id=order.id,
            admin_id=actor.id,
            outcome=payload.outcome,
            note=payload.note,
            called_at=called_at,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.call_logged",
            entity=f"order:{order.id}",
            before=None,
            after={
                "call_log_id": call_log.id,
                "outcome": call_log.outcome,
                "note": call_log.note,
                "called_at": call_log.called_at.isoformat(),
            },
            ip=ip_address,
        )
        response = AdminOrderCallLogResponse(
            id=call_log.id,
            order_id=call_log.order_id,
            admin_id=call_log.admin_id,
            admin_name=actor.name,
            outcome=cast(CALL_LOG_OUTCOMES, call_log.outcome),
            note=call_log.note,
            called_at=call_log.called_at,
            created_at=call_log.created_at,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return response


async def create_order_return(
    db: AsyncSession,
    *,
    order_id: int,
    payload: AdminOrderReturnCreateRequest,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Record a minimal RMA record without changing order status."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_RECORD_RETURN)
    try:
        order = await order_repository.get_order_by_id(db, order_id)
        if order is None:
            raise NotFoundError("Order not found.")
        item = await order_repository.get_order_item(
            db,
            order_id=order.id,
            item_id=payload.order_item_id,
        )
        if item is None:
            raise ValidationDomainError(
                "The selected item does not belong to this order.",
                field_errors={"order_item_id": "Select an item from this order."},
            )
        record = await order_repository.create_order_return(
            db,
            OrderReturn(
                order_id=order.id,
                order_item_id=item.id,
                reason=payload.reason,
                note=payload.note,
                outcome=payload.outcome,
                created_by=actor.id,
            ),
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.return_added",
            entity=f"order:{order.id}",
            before=None,
            after={
                "return_id": record.id,
                "order_item_id": item.id,
                "reason": payload.reason,
                "outcome": payload.outcome,
            },
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def update_order_return(
    db: AsyncSession,
    *,
    order_id: int,
    return_id: int,
    payload: AdminOrderReturnUpdateRequest,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Edit an RMA record without changing order status."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_RECORD_RETURN)
    fields = set(payload.model_fields_set)
    if not fields:
        raise ValidationDomainError("No fields were supplied for update.")
    try:
        order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if order is None:
            raise NotFoundError("Order not found.")
        record = await order_repository.get_order_return(
            db,
            order_id=order_id,
            return_id=return_id,
            for_update=True,
        )
        if record is None:
            raise NotFoundError("RMA record not found.")
        before: dict[str, object] = {
            "reason": record.reason,
            "note": record.note,
            "outcome": record.outcome,
        }
        if "reason" in fields and payload.reason is not None:
            record.reason = payload.reason
        if "outcome" in fields and payload.outcome is not None:
            record.outcome = payload.outcome
        if "note" in fields:
            record.note = payload.note
        record.updated_at = utc_now()
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.return_updated",
            entity=f"order:{order.id}",
            before=before,
            after={
                "reason": record.reason,
                "note": record.note,
                "outcome": record.outcome,
            },
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def approve_return_restock(
    db: AsyncSession,
    *,
    order_id: int,
    return_id: int,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Approve inspection for a Returned order's RMA and restock its item once."""
    perms = await _permissions(db, actor)
    _require_permission(perms, INVENTORY_APPROVE_RESTOCK)
    try:
        order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if order is None:
            raise NotFoundError("Order not found.")
        if order.status != "Returned":
            raise ValidationDomainError(
                "Stock can be restocked only after the order is marked Returned."
            )
        record = await order_repository.get_order_return(
            db,
            order_id=order_id,
            return_id=return_id,
            for_update=True,
        )
        if record is None:
            raise NotFoundError("RMA record not found.")
        item = await order_repository.get_order_item(
            db,
            order_id=order.id,
            item_id=record.order_item_id,
        )
        if item is None:
            raise NotFoundError("RMA order item not found.")
        entries = await approve_return_restock_for_order(
            db,
            order_id=order.id,
            approval_id=record.id,
            items=[OrderStockItem(variant_id=item.variant_id, qty=item.qty)],
            admin_id=actor.id,
            note=f"RMA #{record.id} inspection approved.",
        )
        if entries:
            await audit_repository.create_audit_log(
                db,
                actor_type="admin",
                actor_id=actor.id,
                action="order.return_restock_approved",
                entity=f"order:{order.id}",
                before=None,
                after={
                    "return_id": record.id,
                    "restocked_variants": [entry.variant_id for entry in entries],
                },
                ip=ip,
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await get_admin_order_detail(db, order_id=order_id, actor=actor)


async def create_custom_order(
    db: AsyncSession,
    *,
    payload: AdminOrderCustomCreateRequest,
    actor: AdminUser,
    ip: str,
) -> AdminOrderDetailResponse:
    """Create a staff custom COD order with server pricing and stock holds."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_CREATE_CUSTOM)
    normalized_phone = normalize_bd_phone(payload.phone)
    requested_variant_ids = [item.variant_id for item in payload.items]
    if len(set(requested_variant_ids)) != len(requested_variant_ids):
        raise ValidationDomainError(
            "Each variant may appear only once in an order.",
            field_errors={"items": "Combine quantities for duplicate variants."},
        )
    try:
        variants = await storefront_repository.get_active_cart_variants(
            db,
            requested_variant_ids,
        )
        if len({variant.id for variant in variants}) != len(requested_variant_ids):
            raise ValidationDomainError(
                "One or more selected variants are unavailable.",
                field_errors={"items": "Choose active product variants."},
            )
        product_ids = sorted({variant.product_id for variant in variants})
        await inventory_repository.acquire_phone_product_advisory_locks(
            db,
            [(normalized_phone, product_id) for product_id in product_ids],
        )
        locked_variants = await inventory_repository.lock_variants_ordered(
            db,
            requested_variant_ids,
        )
        locked_by_id = {variant.id: variant for variant in locked_variants}
        if len(locked_by_id) != len(requested_variant_ids):
            raise NotFoundError("One or more product variants no longer exist.")
        if any(
            not variant.is_active
            or not variant.product.is_active
            or variant.product.deleted_at is not None
            for variant in locked_variants
        ):
            raise ValidationDomainError(
                "One or more selected variants are unavailable.",
                field_errors={"items": "Choose active product variants."},
            )
        active_orders = await order_repository.list_orders_for_phone_products(
            db,
            phone=normalized_phone,
            product_ids=product_ids,
            statuses=_ACTIVE_ORDER_STATUSES,
        )
        if active_orders:
            raise ConflictError(
                "An active order already exists for this phone number and product.",
                code="active_order_exists",
                field_errors={"active_orders": "Resolve the active order first."},
            )
        cart_request = CartValidateRequest(
            delivery_zone=payload.delivery_zone,
            items=[
                CartValidationItem(variant_id=item.variant_id, quantity=item.quantity)
                for item in payload.items
            ],
        )
        cart = await validate_cart(db, payload=cart_request)
        cart_item_by_id = {item.variant_id: item for item in cart.items}
        profile = await order_repository.upsert_customer_profile(
            db,
            phone=normalized_phone,
            name=payload.name,
            opt_in=payload.offers_opt_in,
        )
        order = Order(
            order_number=await _new_order_number(db),
            status="Pending",
            customer_profile_id=profile.id,
            user_id=None,
            name=payload.name,
            phone=normalized_phone,
            district=payload.district,
            thana=payload.thana,
            address=payload.address,
            note=payload.note,
            offers_opt_in=payload.offers_opt_in,
            subtotal=cart.subtotal,
            discount=cart.discount,
            delivery_charge=cart.delivery_charge,
            delivery_reason=cart.delivery_reason,
            total=cart.total,
            payment_method="cod",
            ip=ip,
            user_agent=None,
        )
        await order_repository.create_order(db, order)
        blacklist_entry = await blacklist_repository.get_by_phone(db, normalized_phone)
        is_blacklisted = blacklist_entry is not None and not blacklist_entry.is_whitelisted
        is_whitelisted = blacklist_entry is not None and blacklist_entry.is_whitelisted
        await reserve_stock_for_order(
            db,
            order_id=order.id,
            phone=normalized_phone,
            items=[
                OrderStockItem(variant_id=item.variant_id, qty=item.quantity)
                for item in payload.items
            ],
            is_blacklisted=is_blacklisted,
        )
        for item in payload.items:
            source_variant = locked_by_id[item.variant_id]
            cart_item = cart_item_by_id[item.variant_id]
            await order_repository.create_order_item(
                db,
                OrderItem(
                    order_id=order.id,
                    variant_id=source_variant.id,
                    name=source_variant.product.name,
                    sku=source_variant.sku,
                    attributes=dict(source_variant.options),
                    price=cart_item.unit_price,
                    qty=item.quantity,
                ),
            )
        await order_repository.create_status_history(
            db,
            OrderStatusHistory(
                order_id=order.id,
                from_status=None,
                to_status="Pending",
                admin_id=actor.id,
                note="Custom order created by staff.",
            ),
        )
        await assess_and_store_order_risk(
            db,
            order,
            is_blacklisted=is_blacklisted,
            is_whitelisted=is_whitelisted,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.custom_created",
            entity=f"order:{order.id}",
            before=None,
            after={
                "order_number": order.order_number,
                "total": str(order.total),
                "item_count": len(payload.items),
            },
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Custom order could not be created due to conflicting data.") from exc
    except Exception:
        await db.rollback()
        raise
    return await get_admin_order_detail(db, order_id=order.id, actor=actor)


async def _new_order_number(db: AsyncSession) -> str:
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    for _ in range(10):
        candidate = f"AT-{''.join(secrets.choice(alphabet) for _ in range(8))}"
        if await order_repository.get_order_id_by_number(db, candidate) is None:
            return candidate
    return f"AT-{''.join(secrets.choice(alphabet) for _ in range(8))}"


async def export_orders_csv(
    db: AsyncSession,
    *,
    actor: AdminUser,
    status: AdminOrderStatus | None = None,
    search: str | None = None,
    product_id: int | None = None,
    ids: list[int] | None = None,
    ip: str,
) -> str:
    """Export filtered orders as formula-safe CSV and write an audit log entry."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_EXPORT)
    try:
        orders = await order_repository.list_admin_orders_for_export(
            db,
            status=status,
            search=search,
            product_id=product_id,
            ids=ids,
        )
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Order Number",
                "Status",
                "Customer Name",
                "Phone",
                "District",
                "Thana",
                "Total (BDT)",
                "Payment Method",
                "Created At (Asia/Dhaka)",
            ]
        )
        for order in orders:
            local_created = _to_dhaka(order.created_at).strftime("%Y-%m-%d %H:%M")
            writer.writerow(
                [
                    _csv_safe(order.order_number),
                    _csv_safe(order.status),
                    _csv_safe(order.name),
                    _csv_safe(order.phone),
                    _csv_safe(order.district),
                    _csv_safe(order.thana),
                    f"{order.total:.2f}",
                    _csv_safe(order.payment_method),
                    local_created,
                ]
            )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.export",
            entity="orders",
            before=None,
            after={
                "count": len(orders),
                "status": status,
                "product_id": product_id,
                "selected_ids": sorted(ids) if ids else None,
            },
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return output.getvalue()


def _to_dhaka(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=_DHAKA_TZ)
    return value.astimezone(_DHAKA_TZ)


async def delete_order(
    db: AsyncSession,
    *,
    order_id: int,
    actor: AdminUser,
    ip: str,
) -> None:
    """Soft delete an order (Super Admin only) and release active holds."""
    perms = await _permissions(db, actor)
    _require_permission(perms, ORDER_DELETE)
    try:
        order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if order is None:
            raise NotFoundError("Order not found.")
        before_status = order.status
        order.deleted_at = utc_now()
        order.updated_at = utc_now()
        await release_order_reservations(db, order_id=order.id)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.delete",
            entity=f"order:{order.id}",
            before={"status": before_status, "order_number": order.order_number},
            after={"deleted_at": order.deleted_at.isoformat()},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise


__all__ = [
    "add_order_note",
    "approve_return_restock",
    "create_custom_order",
    "create_order_return",
    "delete_order",
    "export_orders_csv",
    "get_admin_order_detail",
    "list_admin_orders",
    "update_order_details",
    "update_order_return",
    "update_order_status",
]
