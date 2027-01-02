"""Transactional public checkout and order creation business logic."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal, cast

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    DEFAULT_AUTO_CONFIRM_LOW_RISK,
    DEFAULT_DUPLICATE_ORDER_WINDOW_HOURS,
    SETTING_AUTO_CONFIRM_LOW_RISK,
    SETTING_DUPLICATE_ORDER_WINDOW_HOURS,
)
from core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from integrations.fraud_provider import FraudProvider
from integrations.meta_capi import MetaCapiInterface, MetaPurchaseEventInput
from integrations.web_push import WebPushInterface
from models.coupon import Coupon
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from repositories import (
    blacklist_repository,
    coupon_repository,
    incomplete_order_repository,
    inventory_repository,
    order_repository,
    setting_repository,
    storefront_repository,
)
from schemas.order import (
    DuplicateOrderWarning,
    OrderCreateItemResponse,
    OrderCreateRequest,
    OrderCreateResponse,
    OrderTrackingResponse,
    OrderTrackingStep,
)
from schemas.storefront import CartValidateRequest, CartValidationItem
from services.coupon_service import evaluate_coupon_discount
from services.inventory_service import (
    OrderStockItem,
    confirm_deduct_stock_for_order,
    reserve_stock_for_order,
)
from services.push_service import notify_admins_of_new_order
from services.risk_service import (
    assess_and_store_order_risk,
    fetch_fraud_check_with_db_cache,
    persist_fraud_cache_result,
)
from services.settings_service import get_meta_capi_settings
from services.storefront_service import validate_cart
from utils.helpers import log_json_event
from utils.phone import normalize_bd_phone

logger = logging.getLogger("aethertech.orders")

_ACTIVE_ORDER_STATUSES = (
    "Pending",
    "Hold",
    "Confirmed",
    "Sent to courier",
    "Shipped",
)
_ORDER_NUMBER_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_ORDER_STATUS_FAKE = "Fake"
TRACK_ORDER_NOT_FOUND_MESSAGE = (
    "We could not find an order matching that order number and phone number."
)
_TRACKING_STANDARD_STEPS: tuple[tuple[str, str, str], ...] = (
    ("Pending", "placed", "Placed"),
    ("Confirmed", "confirmed", "Confirmed"),
    ("Sent to courier", "handed_to_courier", "Handed to courier"),
    ("Shipped", "in_transit", "In transit"),
    ("Delivered", "delivered", "Delivered"),
)
_TRACKING_EXCEPTION_STEPS: dict[str, tuple[str, str]] = {
    "Hold": ("hold", "Hold"),
    "Returned": ("returned", "Returned"),
    "Cancelled": ("cancelled", "Cancelled"),
}


def mask_customer_name(full_name: str) -> str:
    """Mask each whitespace-separated word of a customer name for public tracking."""
    words = full_name.strip().split()
    if not words:
        return "Customer"
    masked_words: list[str] = []
    for word in words:
        if len(word) >= 3:
            masked_words.append(f"{word[:2]}***")
        elif len(word) == 2:
            masked_words.append(f"{word[0]}***")
        else:
            masked_words.append("*")
    return " ".join(masked_words)


async def track_public_order(
    db: AsyncSession,
    *,
    order_number: str,
    phone: str,
) -> OrderTrackingResponse:
    """Look up a non-deleted, non-Fake order by order number and phone with neutral errors."""
    normalized_order_number = order_number.strip().upper()
    if not normalized_order_number:
        raise NotFoundError(TRACK_ORDER_NOT_FOUND_MESSAGE)

    try:
        normalized_phone = normalize_bd_phone(phone)
    except (ValidationDomainError, ValueError) as exc:
        raise NotFoundError(TRACK_ORDER_NOT_FOUND_MESSAGE) from exc

    order = await order_repository.get_order_by_number_for_tracking(
        db,
        normalized_order_number,
    )
    if (
        order is None
        or order.status == _ORDER_STATUS_FAKE
        or not hmac.compare_digest(order.phone, normalized_phone)
    ):
        raise NotFoundError(TRACK_ORDER_NOT_FOUND_MESSAGE)

    ordered_history = sorted(order.history, key=lambda entry: (entry.created_at, entry.id))
    status_timestamps: dict[str, datetime] = {}
    for entry in ordered_history:
        status_timestamps[entry.to_status] = entry.created_at

    standard_index_by_status = {
        internal_status: idx
        for idx, (internal_status, _key, _label) in enumerate(_TRACKING_STANDARD_STEPS)
    }

    timeline: list[OrderTrackingStep] = []
    if order.status in standard_index_by_status:
        active_index = standard_index_by_status[order.status]
        status_label = _TRACKING_STANDARD_STEPS[active_index][2]
        for idx, (internal_status, key, label) in enumerate(_TRACKING_STANDARD_STEPS):
            completed = idx <= active_index
            current = idx == active_index
            timestamp = (
                order.created_at
                if key == "placed"
                else (status_timestamps.get(internal_status) if completed else None)
            )
            timeline.append(
                OrderTrackingStep(
                    key=key,
                    label=label,
                    completed=completed,
                    current=current,
                    timestamp=timestamp,
                )
            )
    elif order.status in _TRACKING_EXCEPTION_STEPS:
        exc_key, exc_label = _TRACKING_EXCEPTION_STEPS[order.status]
        status_label = exc_label
        for internal_status, key, label in _TRACKING_STANDARD_STEPS:
            if key == "placed":
                completed = True
                timestamp = order.created_at
            else:
                timestamp = status_timestamps.get(internal_status)
                completed = timestamp is not None
            timeline.append(
                OrderTrackingStep(
                    key=key,
                    label=label,
                    completed=completed,
                    current=False,
                    timestamp=timestamp,
                )
            )
        timeline.append(
            OrderTrackingStep(
                key=exc_key,
                label=exc_label,
                completed=True,
                current=True,
                timestamp=status_timestamps.get(order.status) or order.updated_at,
            )
        )
    else:
        status_label = order.status

    courier_name: str | None = None
    tracking_code: str | None = None
    if order.consignment is not None:
        raw_courier = order.consignment.courier.strip()
        courier_name = (
            "Steadfast" if raw_courier.lower() == "steadfast" else raw_courier.title()
        )
        tracking_code = order.consignment.tracking_code

    return OrderTrackingResponse(
        order_number=order.order_number,
        status=order.status,
        status_label=status_label,
        masked_name=mask_customer_name(order.name),
        cod_amount=order.total,
        placed_at=order.created_at,
        courier_name=courier_name,
        tracking_code=tracking_code,
        timeline=timeline,
    )


def _new_order_number() -> str:
    """Create an eight-character order code without ambiguous letters or digits."""
    return f"AT-{''.join(secrets.choice(_ORDER_NUMBER_ALPHABET) for _ in range(8))}"


def _request_hash(payload: OrderCreateRequest, *, phone: str) -> str:
    data = payload.model_dump(mode="json")
    data["phone"] = phone
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _duplicate_window_hours(db: AsyncSession) -> int:
    values = await setting_repository.get_settings_map(db, [SETTING_DUPLICATE_ORDER_WINDOW_HOURS])
    value = values.get(SETTING_DUPLICATE_ORDER_WINDOW_HOURS)
    if isinstance(value, bool):
        return DEFAULT_DUPLICATE_ORDER_WINDOW_HOURS
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0:
        return int(value.strip())
    return DEFAULT_DUPLICATE_ORDER_WINDOW_HOURS


async def _auto_confirm_low_risk_enabled(db: AsyncSession) -> bool:
    values = await setting_repository.get_settings_map(db, [SETTING_AUTO_CONFIRM_LOW_RISK])
    raw = values.get(SETTING_AUTO_CONFIRM_LOW_RISK)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() == "true"
    return DEFAULT_AUTO_CONFIRM_LOW_RISK


def _first_order_by_product(rows: list[tuple[Order, int]]) -> dict[int, Order]:
    latest: dict[int, Order] = {}
    for order, product_id in rows:
        latest.setdefault(product_id, order)
    return latest


async def _load_idempotent_response(
    db: AsyncSession,
    *,
    key: str,
) -> OrderCreateResponse | None:
    record = await order_repository.get_idempotency_key(db, key)
    if record is None or record.response is None:
        return None
    return OrderCreateResponse.model_validate(record.response)


async def create_public_order(
    db: AsyncSession,
    *,
    payload: OrderCreateRequest,
    idempotency_key: str,
    user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    fraud_provider: FraudProvider | None = None,
    meta_capi_adapter: MetaCapiInterface | None = None,
    push_adapter: WebPushInterface | None = None,
    event_source_url: str | None = None,
) -> OrderCreateResponse:
    """Create a guest COD order atomically and retain its first response for replay."""
    normalized_phone = normalize_bd_phone(payload.phone)
    requested_variant_ids = [item.variant_id for item in payload.items]
    if len(set(requested_variant_ids)) != len(requested_variant_ids):
        raise ValidationDomainError(
            "Each variant may appear only once in an order.",
            field_errors={"items": "Combine quantities for duplicate variants."},
        )

    existing_response = await _load_idempotent_response(db, key=idempotency_key)
    if existing_response is not None:
        return existing_response

    # Fetch external delivery ratio (cache-aside, fail-open) BEFORE acquiring any DB row locks.
    fraud_result, should_persist_cache = await fetch_fraud_check_with_db_cache(
        db,
        phone=normalized_phone,
        fraud_provider=fraud_provider,
    )

    try:
        await order_repository.create_idempotency_key(
            db,
            key=idempotency_key,
            request_hash=_request_hash(payload, phone=normalized_phone),
        )

        variants = await storefront_repository.get_active_cart_variants(
            db,
            requested_variant_ids,
        )
        variant_by_id = {variant.id: variant for variant in variants}
        if len(variant_by_id) != len(requested_variant_ids):
            raise ValidationDomainError(
                "One or more cart variants are unavailable.",
                field_errors={"items": "Remove unavailable products and try again."},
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
                "One or more cart variants are unavailable.",
                field_errors={"items": "Remove unavailable products and try again."},
            )

        active_orders = await order_repository.list_orders_for_phone_products(
            db,
            phone=normalized_phone,
            product_ids=product_ids,
            statuses=_ACTIVE_ORDER_STATUSES,
        )
        active_by_product = _first_order_by_product(active_orders)
        if active_by_product:
            product_order_summary = "; ".join(
                f"{product_id}: {order.order_number} ({order.status})"
                for product_id, order in sorted(active_by_product.items())
            )
            raise ConflictError(
                "An active order already exists for this phone number and product.",
                code="active_order_exists",
                field_errors={"active_orders": product_order_summary},
            )

        duplicate_window = await _duplicate_window_hours(db)
        now = await inventory_repository.get_db_now(db)
        recent_orders = await order_repository.list_orders_for_phone_products(
            db,
            phone=normalized_phone,
            product_ids=product_ids,
            created_after=now - timedelta(hours=duplicate_window),
        )
        # Active statuses were already hard-blocked above; this query is only for non-active orders.
        recent_orders = [
            (order, product_id)
            for order, product_id in recent_orders
            if order.status not in _ACTIVE_ORDER_STATUSES
        ]
        latest_duplicate_by_product = _first_order_by_product(recent_orders)
        duplicate_warnings = [
            DuplicateOrderWarning(
                product_id=product_id,
                order_number=order.order_number,
                status=order.status,
            )
            for product_id, order in sorted(latest_duplicate_by_product.items())
        ]
        if duplicate_warnings and not payload.duplicate_override:
            warning_details = "; ".join(
                f"product {warning.product_id}: {warning.order_number} ({warning.status})"
                for warning in duplicate_warnings
            )
            raise ConflictError(
                "A recent order for this product was found. "
                "Confirm the duplicate override to continue.",
                code="duplicate_warning",
                field_errors={"duplicate_orders": warning_details},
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

        applied_coupon: Coupon | None = None
        coupon_discount = Decimal("0.00")
        if payload.coupon_code is not None:
            subtotal_after_offers = (cart.subtotal - cart.discount).quantize(Decimal("0.01"))
            applied_coupon, coupon_discount = await evaluate_coupon_discount(
                db,
                code=payload.coupon_code,
                subtotal_after_offers=subtotal_after_offers,
                for_update=True,
            )

        total_discount = min(cart.subtotal, cart.discount + coupon_discount).quantize(
            Decimal("0.01")
        )
        order_total = max(
            Decimal("0.00"),
            cart.subtotal - total_discount + cart.delivery_charge,
        ).quantize(Decimal("0.01"))

        profile = await order_repository.upsert_customer_profile(
            db,
            phone=normalized_phone,
            name=payload.name,
            opt_in=payload.offers_opt_in,
        )
        latest_duplicate = (
            max(
                latest_duplicate_by_product.values(),
                key=lambda order: (order.created_at, order.id),
            )
            if latest_duplicate_by_product
            else None
        )
        order = Order(
            order_number=_new_order_number(),
            status="Pending",
            customer_profile_id=profile.id,
            user_id=user_id,
            name=payload.name,
            phone=normalized_phone,
            district=payload.district,
            thana=payload.thana,
            address=payload.address,
            note=payload.note,
            offers_opt_in=payload.offers_opt_in,
            subtotal=cart.subtotal,
            discount=total_discount,
            delivery_charge=cart.delivery_charge,
            delivery_reason=cart.delivery_reason,
            total=order_total,
            payment_method="cod",
            ip=ip,
            user_agent=user_agent,
            fbp=payload.fbp,
            fbc=payload.fbc,
            duplicate_of_id=latest_duplicate.id if latest_duplicate is not None else None,
        )
        await order_repository.create_order(db, order)

        if applied_coupon is not None:
            if (
                applied_coupon.usage_limit is not None
                and applied_coupon.usage_count >= applied_coupon.usage_limit
            ):
                raise ValidationDomainError(
                    "Coupon usage limit reached.",
                    field_errors={"coupon_code": "This coupon has reached its usage limit."},
                )
            applied_coupon.usage_count += 1
            await coupon_repository.create_coupon_redemption(
                db,
                coupon_id=applied_coupon.id,
                order_id=order.id,
                phone=normalized_phone,
                discount_amount=coupon_discount,
            )

        blacklist_entry = await blacklist_repository.get_by_phone(db, normalized_phone)
        is_blacklisted = blacklist_entry is not None and not blacklist_entry.is_whitelisted
        is_whitelisted = blacklist_entry is not None and blacklist_entry.is_whitelisted

        order_stock_items = [
            OrderStockItem(variant_id=item.variant_id, qty=item.quantity)
            for item in payload.items
        ]
        await reserve_stock_for_order(
            db,
            order_id=order.id,
            phone=normalized_phone,
            items=order_stock_items,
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
                note="Order placed.",
            ),
        )
        if should_persist_cache and fraud_result is not None:
            await persist_fraud_cache_result(
                db,
                phone=normalized_phone,
                result=fraud_result,
            )
        assessment = await assess_and_store_order_risk(
            db,
            order,
            duplicate_override=payload.duplicate_override,
            is_blacklisted=is_blacklisted,
            is_whitelisted=is_whitelisted,
            fraud_result=fraud_result,
        )
        if (
            await _auto_confirm_low_risk_enabled(db)
            and assessment.band == "Low"
            and order.total < Decimal("10000.00")
        ):
            confirm_result = await confirm_deduct_stock_for_order(
                db,
                order_id=order.id,
                items=order_stock_items,
                admin_id=None,
            )
            if confirm_result.success:
                order.status = "Confirmed"
                await order_repository.create_status_history(
                    db,
                    OrderStatusHistory(
                        order_id=order.id,
                        from_status="Pending",
                        to_status="Confirmed",
                        admin_id=None,
                        note="Auto-confirmed (Low risk band).",
                    ),
                )
            else:
                order.status = "Hold"
                await order_repository.create_status_history(
                    db,
                    OrderStatusHistory(
                        order_id=order.id,
                        from_status="Pending",
                        to_status="Hold",
                        admin_id=None,
                        note=confirm_result.note or "Insufficient stock for auto-confirm.",
                    ),
                )
        resolved_meta_event_id = payload.meta_event_id or f"order-{order.order_number}"
        response = OrderCreateResponse(
            order_number=order.order_number,
            status=cast(Literal["Pending", "Confirmed", "Hold"], order.status),
            subtotal=cart.subtotal,
            discount=total_discount,
            coupon_code=applied_coupon.code if applied_coupon is not None else None,
            coupon_discount=coupon_discount.quantize(Decimal("0.01")),
            delivery_charge=cart.delivery_charge,
            delivery_reason=cart.delivery_reason,
            total=order_total,
            items=[
                OrderCreateItemResponse(
                    product_name=item.product_name,
                    sku=item.sku,
                    options=dict(item.options),
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    line_total=item.line_total,
                )
                for item in cart.items
            ],
            duplicate_warnings=duplicate_warnings,
            meta_event_id=resolved_meta_event_id,
        )
        record = await order_repository.get_idempotency_key(db, idempotency_key)
        if record is None:
            raise RuntimeError("Idempotency record disappeared during order creation.")
        record.response = response.model_dump(mode="json")
        await incomplete_order_repository.mark_converted_for_phone(
            db,
            phone=normalized_phone,
            order_id=order.id,
        )
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        replay = await _load_idempotent_response(db, key=idempotency_key)
        if replay is not None:
            return replay
        raise ConflictError("Order could not be created due to conflicting data.") from exc
    except Exception:
        await db.rollback()
        raise

    # Fail-open post-commit Meta CAPI Purchase dispatch (never blocks or rolls back checkout).
    if (
        meta_capi_adapter is not None
        and not is_blacklisted
        and order.status != _ORDER_STATUS_FAKE
    ):
        try:
            meta_pixel_id, meta_capi_enabled, meta_test_event_code = (
                await get_meta_capi_settings(db)
            )
            if meta_capi_enabled and meta_pixel_id:
                event_time = int(
                    (
                        order.created_at
                        if order.created_at is not None
                        else datetime.now(UTC)
                    ).timestamp()
                )
                await meta_capi_adapter.send_purchase_event(
                    MetaPurchaseEventInput(
                        pixel_id=meta_pixel_id,
                        event_id=resolved_meta_event_id,
                        event_time=event_time,
                        phone=normalized_phone,
                        city=order.district,
                        order_number=order.order_number,
                        value=order.total,
                        currency="BDT",
                        content_ids=tuple(item.sku for item in response.items),
                        num_items=sum(item.quantity for item in response.items),
                        fbp=order.fbp,
                        fbc=order.fbc,
                        client_ip_address=order.ip,
                        client_user_agent=order.user_agent,
                        event_source_url=event_source_url,
                        test_event_code=meta_test_event_code or None,
                    )
                )
        except Exception as exc:
            log_json_event(
                logger,
                "meta_capi.purchase_failed",
                order_number=order.order_number,
                error_type=type(exc).__name__,
            )

    # Fail-open post-commit admin Web Push alert (never blocks or rolls back checkout).
    if (
        push_adapter is not None
        and not is_blacklisted
        and order.status != _ORDER_STATUS_FAKE
    ):
        await notify_admins_of_new_order(
            db,
            order_id=order.id,
            order_number=order.order_number,
            customer_name=order.name,
            total=order.total,
            push_adapter=push_adapter,
        )

    return response