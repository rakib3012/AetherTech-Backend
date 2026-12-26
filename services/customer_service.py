"""Transactional customer dashboard services for addresses, orders, and cancel requests."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from models.address import Address
from models.order_history import OrderStatusHistory
from repositories import address_repository, coupon_repository, order_repository
from schemas.customer import (
    AddressCreateRequest,
    AddressResponse,
    AddressUpdateRequest,
    CustomerCancelRequestPayload,
    CustomerCancelRequestResponse,
    CustomerOrderDetailResponse,
    CustomerOrderItemResponse,
    CustomerOrderListResponse,
    CustomerOrderSummaryItem,
    CustomerOrderTimelineEntry,
)
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.customer")

CANCEL_REQUEST_NOTE_PREFIX = "Customer cancel request"
_CANCELLABLE_ORDER_STATUSES = frozenset({"Pending", "Confirmed"})


def _is_cancel_request_entry(entry: OrderStatusHistory) -> bool:
    return (
        entry.admin_id is None
        and entry.note is not None
        and entry.note.startswith(CANCEL_REQUEST_NOTE_PREFIX)
    )


async def list_addresses(db: AsyncSession, *, user_id: int) -> list[AddressResponse]:
    """Return all saved delivery addresses owned by the customer."""
    addresses = await address_repository.list_addresses_by_user(db, user_id)
    return [AddressResponse.model_validate(item) for item in addresses]


async def create_address(
    db: AsyncSession,
    *,
    user_id: int,
    payload: AddressCreateRequest,
) -> AddressResponse:
    """Create a saved address; first address defaults to is_default=True."""
    try:
        existing_count = await address_repository.count_addresses_for_user(db, user_id)
        make_default = payload.is_default or existing_count == 0
        if make_default:
            await address_repository.clear_default_addresses(db, user_id=user_id)

        address = Address(
            user_id=user_id,
            district=payload.district,
            thana=payload.thana,
            address=payload.address,
            is_default=make_default,
        )
        await address_repository.create_address(db, address)
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return AddressResponse.model_validate(address)


async def update_address(
    db: AsyncSession,
    *,
    user_id: int,
    address_id: int,
    payload: AddressUpdateRequest,
) -> AddressResponse:
    """Update a customer-owned saved address and maintain single default semantics."""
    try:
        address = await address_repository.get_address_for_user(
            db,
            address_id=address_id,
            user_id=user_id,
        )
        if address is None:
            raise NotFoundError("Address not found.")

        if payload.district is not None:
            address.district = payload.district
        if payload.thana is not None:
            address.thana = payload.thana
        if payload.address is not None:
            address.address = payload.address
        if payload.is_default is True:
            await address_repository.clear_default_addresses(
                db,
                user_id=user_id,
                exclude_id=address.id,
            )
            address.is_default = True
        elif payload.is_default is False:
            address.is_default = False

        await db.flush()
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return AddressResponse.model_validate(address)


async def delete_address(
    db: AsyncSession,
    *,
    user_id: int,
    address_id: int,
) -> None:
    """Delete a customer-owned saved address and promote a fallback default if needed."""
    try:
        address = await address_repository.get_address_for_user(
            db,
            address_id=address_id,
            user_id=user_id,
        )
        if address is None:
            raise NotFoundError("Address not found.")

        was_default = address.is_default
        await address_repository.delete_address(db, address)

        if was_default:
            fallback = await address_repository.get_most_recent_address_for_user(
                db,
                user_id=user_id,
            )
            if fallback is not None:
                fallback.is_default = True
                await db.flush()

        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def list_customer_orders(
    db: AsyncSession,
    *,
    user_id: int,
    page: int,
    page_size: int,
) -> CustomerOrderListResponse:
    """Return paginated logged-in orders owned by the customer (never guest orders)."""
    rows, total = await order_repository.list_customer_orders(
        db,
        user_id=user_id,
        page=page,
        page_size=page_size,
    )
    return CustomerOrderListResponse(
        items=[
            CustomerOrderSummaryItem(
                id=order.id,
                order_number=order.order_number,
                status=order.status,
                item_count=item_count,
                subtotal=order.subtotal,
                discount=order.discount,
                delivery_charge=order.delivery_charge,
                total=order.total,
                payment_method=order.payment_method,
                created_at=order.created_at,
            )
            for order, item_count in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


async def get_customer_order_detail(
    db: AsyncSession,
    *,
    user_id: int,
    order_number: str,
) -> CustomerOrderDetailResponse:
    """Return customer-safe order detail and timeline for an order owned by the customer."""
    order = await order_repository.get_customer_order_by_number(
        db,
        user_id=user_id,
        order_number=order_number,
    )
    if order is None:
        raise NotFoundError("Order not found.")

    items = await order_repository.get_order_items(db, order.id)
    history = await order_repository.get_order_history_entries(db, order.id)
    coupon_redemption = await coupon_repository.get_order_coupon_redemption(db, order.id)
    coupon_code = coupon_redemption[0] if coupon_redemption is not None else None
    coupon_discount = (
        coupon_redemption[1] if coupon_redemption is not None else Decimal("0.00")
    )
    cancel_requested = any(_is_cancel_request_entry(entry) for entry in history)
    can_request_cancel = order.status in _CANCELLABLE_ORDER_STATUSES and not cancel_requested

    return CustomerOrderDetailResponse(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        name=order.name,
        phone=order.phone,
        district=order.district,
        thana=order.thana,
        address=order.address,
        note=order.note,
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
        created_at=order.created_at,
        updated_at=order.updated_at,
        items=[
            CustomerOrderItemResponse(
                id=item.id,
                name=item.name,
                sku=item.sku,
                attributes=dict(item.attributes),
                price=item.price,
                qty=item.qty,
                line_total=item.price * item.qty,
            )
            for item in items
        ],
        timeline=[
            CustomerOrderTimelineEntry(
                id=entry.id,
                from_status=entry.from_status,
                to_status=entry.to_status,
                # Omit staff-authored notes so internal remarks never leak to customers.
                note=entry.note if entry.admin_id is None else None,
                created_at=entry.created_at,
            )
            for entry in history
        ],
        can_request_cancel=can_request_cancel,
        cancel_requested=cancel_requested,
    )


async def request_order_cancel(
    db: AsyncSession,
    *,
    user_id: int,
    order_number: str,
    payload: CustomerCancelRequestPayload,
    ip: str | None = None,
) -> CustomerCancelRequestResponse:
    """Record a cancel request on a Pending/Confirmed order without mutating status."""
    try:
        order = await order_repository.get_customer_order_by_number(
            db,
            user_id=user_id,
            order_number=order_number,
            for_update=True,
        )
        if order is None:
            raise NotFoundError("Order not found.")

        if order.status not in _CANCELLABLE_ORDER_STATUSES:
            raise ValidationDomainError(
                "Cancel requests are only allowed while an order is Pending or Confirmed.",
                field_errors={
                    "status": f"Cannot request cancellation when order is '{order.status}'."
                },
            )

        history = await order_repository.get_order_history_entries(db, order.id)
        if any(_is_cancel_request_entry(entry) for entry in history):
            raise ConflictError(
                "A cancellation request has already been submitted for this order.",
                code="cancel_request_exists",
            )

        note = (
            f"{CANCEL_REQUEST_NOTE_PREFIX}: {payload.reason}"
            if payload.reason
            else f"{CANCEL_REQUEST_NOTE_PREFIX}."
        )
        await order_repository.create_status_history(
            db,
            OrderStatusHistory(
                order_id=order.id,
                from_status=order.status,
                to_status=order.status,
                admin_id=None,
                note=note,
            ),
        )
        await db.flush()
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "customer.order_cancel_requested",
        user_id=user_id,
        order_id=order.id,
        order_number=order.order_number,
        ip=ip,
    )
    return CustomerCancelRequestResponse(
        order_number=order.order_number,
        status=order.status,
        cancel_requested=True,
        message="Cancellation request submitted.",
    )
