"""Business logic and transaction boundaries for incomplete checkout capture (T24)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    DEFAULT_INCOMPLETE_ORDER_RETENTION_DAYS,
    INCOMPLETE_ORDER_IP_RATE_LIMIT_MAX_ATTEMPTS,
    INCOMPLETE_ORDER_PHONE_RATE_LIMIT_MAX_ATTEMPTS,
    INCOMPLETE_ORDER_RATE_LIMIT_WINDOW_SECONDS,
    SETTING_INCOMPLETE_ORDER_RETENTION_DAYS,
)
from core.exceptions import PermissionDeniedError, ValidationDomainError
from core.permissions import SETTINGS_MANAGE
from core.security import rate_limiter
from models.admin import AdminUser
from models.base import utc_now
from models.incomplete_order import IncompleteOrder
from repositories import audit_repository, incomplete_order_repository, setting_repository
from schemas.incomplete_order import (
    AdminIncompleteOrderCleanupResponse,
    AdminIncompleteOrderItem,
    AdminIncompleteOrderListResponse,
    IncompleteOrderCaptureRequest,
    IncompleteOrderCaptureResponse,
    IncompleteOrderCartItem,
)
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event
from utils.phone import normalize_bd_phone

logger = logging.getLogger("aethertech.incomplete_orders")


def _mask_phone(phone: str) -> str:
    if len(phone) >= 7:
        return f"{phone[:3]}*****{phone[-3:]}"
    return "***"


def _serialize_cart_items(items: list[IncompleteOrderCartItem]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for item in items:
        serialized.append(
            {
                "variant_id": item.variant_id,
                "product_id": item.product_id,
                "product_name": item.product_name,
                "sku": item.sku,
                "quantity": item.quantity,
                "unit_price": str(item.unit_price) if item.unit_price is not None else None,
            }
        )
    return serialized


def _to_admin_item(record: IncompleteOrder) -> AdminIncompleteOrderItem:
    return AdminIncompleteOrderItem(
        id=record.id,
        session_id=record.session_id,
        phone=record.phone,
        name=record.name,
        district=record.district,
        thana=record.thana,
        address=record.address,
        cart=list(record.cart) if isinstance(record.cart, list) else [],
        last_seen_at=record.last_seen_at,
        created_at=record.created_at,
    )


async def _get_retention_days(db: AsyncSession) -> int:
    values = await setting_repository.get_settings_map(
        db,
        [SETTING_INCOMPLETE_ORDER_RETENTION_DAYS],
    )
    raw = values.get(SETTING_INCOMPLETE_ORDER_RETENTION_DAYS)
    if isinstance(raw, bool):
        return DEFAULT_INCOMPLETE_ORDER_RETENTION_DAYS
    if isinstance(raw, int) and raw >= 1:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit() and int(raw.strip()) >= 1:
        return int(raw.strip())
    return DEFAULT_INCOMPLETE_ORDER_RETENTION_DAYS


async def capture_incomplete_order(
    db: AsyncSession,
    *,
    payload: IncompleteOrderCaptureRequest,
    client_ip: str,
) -> IncompleteOrderCaptureResponse:
    """Validate, rate-limit, and upsert a public incomplete checkout draft."""
    if payload.website is not None and payload.website.strip():
        raise ValidationDomainError(
            "Invalid submission.",
            field_errors={"website": "Unexpected value."},
        )

    normalized_phone = normalize_bd_phone(payload.phone)

    rate_limiter.check(
        f"incomplete_ip:{client_ip}",
        limit=INCOMPLETE_ORDER_IP_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=INCOMPLETE_ORDER_RATE_LIMIT_WINDOW_SECONDS,
    )
    rate_limiter.check(
        f"incomplete_phone:{normalized_phone}",
        limit=INCOMPLETE_ORDER_PHONE_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=INCOMPLETE_ORDER_RATE_LIMIT_WINDOW_SECONDS,
    )

    cart_json = _serialize_cart_items(payload.cart)
    now = utc_now()

    try:
        record = await incomplete_order_repository.upsert_incomplete_order(
            db,
            session_id=payload.session_id,
            phone=normalized_phone,
            name=payload.name,
            district=payload.district,
            thana=payload.thana,
            address=payload.address,
            cart_json=cart_json,
            now_utc=now,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "incomplete_order.captured",
        record_id=record.id,
        phone_masked=_mask_phone(normalized_phone),
        converted=record.converted_order_id is not None,
    )
    return IncompleteOrderCaptureResponse(
        saved=record.converted_order_id is None,
        id=record.id,
    )


async def list_admin_incomplete_orders(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    now_utc: datetime | None = None,
) -> AdminIncompleteOrderListResponse:
    """Return paginated unconverted incomplete checkouts within the retention window."""
    effective_now = now_utc or utc_now()
    retention_days = await _get_retention_days(db)
    cutoff_utc = effective_now - timedelta(days=retention_days)

    records, total = await incomplete_order_repository.list_unconverted_incomplete_orders(
        db,
        page=page,
        page_size=page_size,
        search=search,
        cutoff_utc=cutoff_utc,
    )
    return AdminIncompleteOrderListResponse(
        items=[_to_admin_item(record) for record in records],
        total=total,
        page=page,
        page_size=page_size,
    )


async def cleanup_expired_incomplete_orders(
    db: AsyncSession,
    *,
    actor: AdminUser | None = None,
    ip: str = "system",
    now_utc: datetime | None = None,
) -> AdminIncompleteOrderCleanupResponse:
    """Delete unconverted incomplete checkouts older than the retention setting."""
    if actor is not None:
        perms = frozenset(await get_admin_permissions(db, actor.role))
        if SETTINGS_MANAGE not in perms:
            raise PermissionDeniedError(f"Missing required permission: {SETTINGS_MANAGE}")

    effective_now = now_utc or utc_now()
    retention_days = await _get_retention_days(db)
    cutoff_utc = effective_now - timedelta(days=retention_days)

    try:
        deleted_count = await incomplete_order_repository.delete_expired_unconverted(
            db,
            cutoff_utc=cutoff_utc,
        )
        if actor is not None:
            await audit_repository.create_audit_log(
                db,
                actor_type="admin",
                actor_id=actor.id,
                action="incomplete_orders.cleanup",
                entity="incomplete_orders",
                before=None,
                after={
                    "deleted_count": deleted_count,
                    "retention_days": retention_days,
                    "cutoff_utc": cutoff_utc.isoformat(),
                },
                ip=ip,
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "incomplete_orders.cleanup",
        deleted_count=deleted_count,
        retention_days=retention_days,
        actor_id=actor.id if actor is not None else None,
    )
    return AdminIncompleteOrderCleanupResponse(
        deleted_count=deleted_count,
        retention_days=retention_days,
    )
