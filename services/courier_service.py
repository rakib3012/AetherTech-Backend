"""Steadfast courier dispatch, webhook receiver, polling sync, and COD reconciliation."""

from __future__ import annotations

import hmac
import logging
from decimal import Decimal
from typing import Any, cast

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.exceptions import (
    AuthenticationError,
    ConfigurationError,
    IntegrationError,
    NotFoundError,
    ValidationDomainError,
)
from integrations.steadfast import (
    ConsignmentCreateRequest,
    CourierInterface,
    map_steadfast_status,
)
from models.admin import AdminUser
from models.base import utc_now
from models.consignment import Consignment
from models.courier_event import CourierEvent
from models.order import Order
from models.order_history import OrderStatusHistory
from repositories import audit_repository, courier_repository, order_repository
from repositories.courier_repository import FINAL_ORDER_STATUSES
from schemas.courier import (
    ConsignmentCodSummary,
    ConsignmentListItem,
    ConsignmentListResponse,
    ConsignmentRead,
    CourierEventRead,
    CourierEventSource,
    ReconcileConsignmentRequest,
    ReconciledFilter,
    SteadfastWebhookPayload,
    SteadfastWebhookResponse,
    SyncActiveResponse,
)

logger = logging.getLogger(__name__)


def _compute_discrepancy(
    cod_amount: Decimal,
    collected_amount: Decimal | None,
) -> Decimal | None:
    if collected_amount is None:
        return None
    return (collected_amount - cod_amount).quantize(Decimal("0.01"))


def serialize_consignment(consignment: Consignment) -> ConsignmentRead:
    """Serialize an ORM Consignment (with eagerly loaded events and reconciler) to schema."""
    events = [
        CourierEventRead(
            id=event.id,
            consignment_id=event.consignment_id,
            source=cast(CourierEventSource, event.source),
            raw_status=event.raw_status,
            mapped_status=event.mapped_status,
            payload=dict(event.payload) if event.payload is not None else None,
            received_at=event.received_at,
        )
        for event in consignment.events
    ]
    reconciled_by_name = (
        consignment.reconciled_by.name if consignment.reconciled_by is not None else None
    )
    return ConsignmentRead(
        id=consignment.id,
        order_id=consignment.order_id,
        courier=consignment.courier,
        consignment_id=consignment.consignment_id,
        tracking_code=consignment.tracking_code,
        raw_status=consignment.raw_status,
        mapped_status=consignment.mapped_status,
        cod_amount=consignment.cod_amount,
        collected_amount=consignment.collected_amount,
        discrepancy_amount=_compute_discrepancy(
            consignment.cod_amount,
            consignment.collected_amount,
        ),
        reconciled_at=consignment.reconciled_at,
        reconciled_by_admin_id=consignment.reconciled_by_admin_id,
        reconciled_by_name=reconciled_by_name,
        reconciliation_note=consignment.reconciliation_note,
        last_synced_at=consignment.last_synced_at,
        created_at=consignment.created_at,
        updated_at=consignment.updated_at,
        events=events,
    )


def _require_configured_adapter(
    courier_adapter: CourierInterface | None,
) -> CourierInterface:
    if courier_adapter is None:
        raise IntegrationError(
            "Steadfast courier credentials are not configured.",
            status_code=503,
            code="integration_unconfigured",
            provider="steadfast",
        )
    return courier_adapter


async def dispatch_order_to_courier(
    db: AsyncSession,
    *,
    order_id: int,
    actor: AdminUser,
    ip: str,
    courier_adapter: CourierInterface | None,
) -> ConsignmentRead:
    """Create a Steadfast consignment for a Confirmed order (idempotent on retry)."""
    order = await order_repository.get_order_by_id(db, order_id)
    if order is None:
        raise NotFoundError("Order not found.")

    existing = await courier_repository.get_consignment_by_order_id(
        db,
        order_id,
        load_events=True,
    )
    if existing is not None:
        return serialize_consignment(existing)

    if order.status != "Confirmed":
        raise ValidationDomainError(
            "Only Confirmed orders can be dispatched to courier "
            f"(current status: '{order.status}')."
        )

    adapter = _require_configured_adapter(courier_adapter)

    full_address = f"{order.address}, {order.thana}, {order.district}"
    request_dto = ConsignmentCreateRequest(
        invoice=order.order_number,
        recipient_name=order.name,
        recipient_phone=order.phone,
        recipient_address=full_address,
        cod_amount=order.total,
        note=order.note,
    )
    result = await adapter.create_consignment(request_dto)

    try:
        locked_order = await order_repository.get_order_by_id(db, order_id, for_update=True)
        if locked_order is None:
            raise NotFoundError("Order not found.")

        concurrent = await courier_repository.get_consignment_by_order_id(
            db,
            order_id,
            load_events=True,
        )
        if concurrent is not None:
            await db.rollback()
            return serialize_consignment(concurrent)

        now = utc_now()
        consignment = Consignment(
            order_id=locked_order.id,
            courier="steadfast",
            consignment_id=result.consignment_id,
            tracking_code=result.tracking_code,
            raw_status=result.raw_status,
            mapped_status=result.mapped_status,
            cod_amount=locked_order.total,
            last_synced_at=now,
        )
        await courier_repository.create_consignment(db, consignment)

        await courier_repository.create_courier_event(
            db,
            CourierEvent(
                consignment_id=consignment.id,
                source="create",
                raw_status=result.raw_status,
                mapped_status=result.mapped_status,
                payload=result.raw_payload,
                received_at=now,
            ),
        )

        before_status = locked_order.status
        if locked_order.status == "Confirmed":
            locked_order.status = "Sent to courier"
            locked_order.updated_at = now
            await order_repository.create_status_history(
                db,
                OrderStatusHistory(
                    order_id=locked_order.id,
                    from_status=before_status,
                    to_status="Sent to courier",
                    admin_id=actor.id,
                    note=f"Dispatched to Steadfast (CID {result.consignment_id})",
                ),
            )

        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="order.dispatched_to_courier",
            entity=f"order:{locked_order.id}",
            before={"status": before_status},
            after={
                "status": locked_order.status,
                "consignment_id": result.consignment_id,
                "tracking_code": result.tracking_code,
                "cod_amount": str(locked_order.total),
            },
            ip=ip,
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_after_race = await courier_repository.get_consignment_by_order_id(
            db,
            order_id,
            load_events=True,
        )
        if existing_after_race is not None:
            return serialize_consignment(existing_after_race)
        raise
    except Exception:
        await db.rollback()
        raise

    loaded = await courier_repository.get_consignment_by_order_id(
        db,
        order_id,
        load_events=True,
    )
    if loaded is None:
        raise RuntimeError("Consignment disappeared after commit.")
    return serialize_consignment(loaded)


async def apply_courier_status_update(
    db: AsyncSession,
    *,
    consignment: Consignment,
    order: Order,
    raw_status: str,
    source: CourierEventSource,
    payload: dict[str, Any] | None,
    actor_admin_id: int | None = None,
) -> bool:
    """Apply a courier status update within the caller's transaction (never commits).

    Returns True when the consignment status or order status changed.
    """
    clean_raw = raw_status.strip()
    mapped = map_steadfast_status(clean_raw)
    now = utc_now()

    same_raw = consignment.raw_status.strip().lower() == clean_raw.lower()
    order_already_aligned = (
        mapped is None or order.status == mapped or order.status in FINAL_ORDER_STATUSES
    )

    # Repeated identical webhooks are strictly idempotent: no duplicate events or timeline rows.
    if source == "webhook" and same_raw and order_already_aligned:
        consignment.last_synced_at = now
        consignment.updated_at = now
        await db.flush()
        return False

    await courier_repository.create_courier_event(
        db,
        CourierEvent(
            consignment_id=consignment.id,
            source=source,
            raw_status=clean_raw,
            mapped_status=mapped,
            payload=payload,
            received_at=now,
        ),
    )

    status_changed = not same_raw
    consignment.raw_status = clean_raw
    consignment.mapped_status = mapped
    consignment.last_synced_at = now
    consignment.updated_at = now

    # Unknown raw statuses MUST NOT mutate the order or timeline.
    # Final order statuses MUST NEVER regress, and Steadfast 'cancelled' -> 'Returned'
    # never auto-restores stock (physical inspection / RMA required).
    if mapped is not None and order.status not in FINAL_ORDER_STATUSES and order.status != mapped:
        before_status = order.status
        order.status = mapped
        order.updated_at = now
        await order_repository.create_status_history(
            db,
            OrderStatusHistory(
                order_id=order.id,
                from_status=before_status,
                to_status=mapped,
                admin_id=actor_admin_id,
                note=f"Steadfast {source}: {clean_raw}",
            ),
        )
        status_changed = True

    await db.flush()
    return status_changed


def _extract_bearer_token(authorization_header: str | None) -> str | None:
    if not authorization_header:
        return None
    parts = authorization_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


async def process_steadfast_webhook(
    db: AsyncSession,
    *,
    authorization_header: str | None,
    payload: SteadfastWebhookPayload,
    settings: Settings,
) -> SteadfastWebhookResponse:
    """Authenticate and idempotently process a Steadfast status webhook."""
    expected_secret = settings.STEADFAST_WEBHOOK_SECRET.strip()
    if not expected_secret:
        raise ConfigurationError("Steadfast webhook secret is not configured.")

    provided_token = _extract_bearer_token(authorization_header)
    if provided_token is None or not hmac.compare_digest(
        provided_token.encode("utf-8"),
        expected_secret.encode("utf-8"),
    ):
        raise AuthenticationError("Invalid webhook authentication token.")

    raw_status = (payload.status or payload.delivery_status or "").strip()
    if not raw_status:
        raise ValidationDomainError(
            "Webhook payload must include a non-empty status.",
            field_errors={"status": "Status is required."},
        )

    try:
        consignment: Consignment | None = None
        if payload.consignment_id is not None and str(payload.consignment_id).strip():
            consignment = await courier_repository.get_consignment_by_external_id(
                db,
                str(payload.consignment_id).strip(),
                for_update=True,
            )
        if consignment is None and payload.tracking_code and payload.tracking_code.strip():
            consignment = await courier_repository.get_consignment_by_tracking_code(
                db,
                payload.tracking_code.strip(),
                for_update=True,
            )
        if consignment is None and payload.invoice and payload.invoice.strip():
            consignment = await courier_repository.get_consignment_by_order_number(
                db,
                payload.invoice.strip(),
                for_update=True,
            )
        if consignment is None:
            raise NotFoundError("Consignment not found for webhook payload.")

        order = await order_repository.get_order_by_id(
            db,
            consignment.order_id,
            for_update=True,
        )
        if order is None:
            raise NotFoundError("Linked order not found.")

        await apply_courier_status_update(
            db,
            consignment=consignment,
            order=order,
            raw_status=raw_status,
            source="webhook",
            payload=payload.model_dump(mode="json"),
            actor_admin_id=None,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return SteadfastWebhookResponse(
        status="ok",
        consignment_id=consignment.consignment_id,
        raw_status=consignment.raw_status,
        mapped_status=consignment.mapped_status,
        order_status=order.status,
    )


async def sync_consignment_status(
    db: AsyncSession,
    *,
    consignment_id: int,
    actor: AdminUser,
    courier_adapter: CourierInterface | None,
) -> ConsignmentRead:
    """Poll Steadfast for one consignment's latest delivery status and apply it."""
    adapter = _require_configured_adapter(courier_adapter)
    consignment = await courier_repository.get_consignment_by_id(db, consignment_id)
    if consignment is None:
        raise NotFoundError("Consignment not found.")

    status_result = await adapter.get_status_by_cid(consignment.consignment_id)

    try:
        locked_consignment = await courier_repository.get_consignment_by_id(
            db,
            consignment_id,
            for_update=True,
        )
        if locked_consignment is None:
            raise NotFoundError("Consignment not found.")
        locked_order = await order_repository.get_order_by_id(
            db,
            locked_consignment.order_id,
            for_update=True,
        )
        if locked_order is None:
            raise NotFoundError("Linked order not found.")

        await apply_courier_status_update(
            db,
            consignment=locked_consignment,
            order=locked_order,
            raw_status=status_result.raw_status,
            source="poll",
            payload=status_result.raw_payload,
            actor_admin_id=actor.id,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    loaded = await courier_repository.get_consignment_by_id(
        db,
        consignment_id,
        load_events=True,
    )
    if loaded is None:
        raise NotFoundError("Consignment not found.")
    return serialize_consignment(loaded)


async def sync_active_consignments(
    db: AsyncSession,
    *,
    actor: AdminUser,
    courier_adapter: CourierInterface | None,
) -> SyncActiveResponse:
    """Poll all active (non-final) consignments and apply status updates safely."""
    adapter = _require_configured_adapter(courier_adapter)
    actor_id = actor.id
    active = await courier_repository.list_active_consignments(db)
    targets = [(item.id, item.consignment_id, item.order_id) for item in active]
    checked = 0
    updated = 0
    failed = 0

    for item_pk, external_cid, item_order_id in targets:
        checked += 1
        try:
            status_result = await adapter.get_status_by_cid(external_cid)
        except IntegrationError:
            failed += 1
            logger.warning(
                "Steadfast status poll failed",
                extra={"consignment_id": external_cid, "order_id": item_order_id},
            )
            continue

        try:
            locked_consignment = await courier_repository.get_consignment_by_id(
                db,
                item_pk,
                for_update=True,
            )
            if locked_consignment is None:
                continue
            locked_order = await order_repository.get_order_by_id(
                db,
                locked_consignment.order_id,
                for_update=True,
            )
            if locked_order is None:
                continue

            changed = await apply_courier_status_update(
                db,
                consignment=locked_consignment,
                order=locked_order,
                raw_status=status_result.raw_status,
                source="poll",
                payload=status_result.raw_payload,
                actor_admin_id=actor_id,
            )
            await db.commit()
            if changed:
                updated += 1
        except Exception:
            await db.rollback()
            failed += 1
            logger.exception(
                "Failed to persist courier poll update",
                extra={"consignment_id": external_cid, "order_id": item_order_id},
            )

    return SyncActiveResponse(checked=checked, updated=updated, failed=failed)


async def list_consignments(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    status_filter: str | None = None,
    reconciled_filter: ReconciledFilter | None = None,
    search: str | None = None,
) -> ConsignmentListResponse:
    """Return paginated consignments and Decimal COD reconciliation summary."""
    normalized_reconciled = (
        None if reconciled_filter in (None, "all") else reconciled_filter
    )
    rows, total, summary_data = await courier_repository.list_consignments(
        db,
        page=page,
        page_size=page_size,
        status_filter=status_filter,
        reconciled_filter=normalized_reconciled,
        search=search,
    )
    items = [
        ConsignmentListItem(
            id=consignment.id,
            order_id=order.id,
            order_number=order.order_number,
            order_status=order.status,
            customer_name=order.name,
            customer_phone=order.phone,
            courier=consignment.courier,
            consignment_id=consignment.consignment_id,
            tracking_code=consignment.tracking_code,
            raw_status=consignment.raw_status,
            mapped_status=consignment.mapped_status,
            cod_amount=consignment.cod_amount,
            collected_amount=consignment.collected_amount,
            discrepancy_amount=_compute_discrepancy(
                consignment.cod_amount,
                consignment.collected_amount,
            ),
            reconciled_at=consignment.reconciled_at,
            reconciled_by_name=reconciled_by_name,
            reconciliation_note=consignment.reconciliation_note,
            last_synced_at=consignment.last_synced_at,
            created_at=consignment.created_at,
        )
        for consignment, order, reconciled_by_name in rows
    ]
    summary = ConsignmentCodSummary(
        total_cod_amount=cast(Decimal, summary_data["total_cod_amount"]),
        total_collected_amount=cast(Decimal, summary_data["total_collected_amount"]),
        pending_cod_amount=cast(Decimal, summary_data["pending_cod_amount"]),
        unreconciled_count=int(summary_data["unreconciled_count"]),
        reconciled_count=int(summary_data["reconciled_count"]),
        discrepancy_count=int(summary_data["discrepancy_count"]),
    )
    return ConsignmentListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        summary=summary,
    )


async def reconcile_consignment_cod(
    db: AsyncSession,
    *,
    consignment_id: int,
    payload: ReconcileConsignmentRequest,
    actor: AdminUser,
    ip: str,
) -> ConsignmentRead:
    """Record collected COD amount for a consignment and write an audit log entry."""
    collected = payload.collected_amount.quantize(Decimal("0.01"))
    try:
        consignment = await courier_repository.get_consignment_by_id(
            db,
            consignment_id,
            for_update=True,
        )
        if consignment is None:
            raise NotFoundError("Consignment not found.")

        before: dict[str, object] = {
            "collected_amount": (
                str(consignment.collected_amount)
                if consignment.collected_amount is not None
                else None
            ),
            "reconciled_at": (
                consignment.reconciled_at.isoformat()
                if consignment.reconciled_at is not None
                else None
            ),
            "reconciliation_note": consignment.reconciliation_note,
        }
        now = utc_now()
        discrepancy = (collected - consignment.cod_amount).quantize(Decimal("0.01"))

        consignment.collected_amount = collected
        consignment.reconciled_at = now
        consignment.reconciled_by_admin_id = actor.id
        consignment.reconciliation_note = payload.note
        consignment.updated_at = now

        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="courier.cod_reconciled",
            entity=f"consignment:{consignment.id}",
            before=before,
            after={
                "order_id": consignment.order_id,
                "consignment_id": consignment.consignment_id,
                "cod_amount": str(consignment.cod_amount),
                "collected_amount": str(collected),
                "discrepancy_amount": str(discrepancy),
                "reconciliation_note": payload.note,
            },
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    loaded = await courier_repository.get_consignment_by_id(
        db,
        consignment_id,
        load_events=True,
    )
    if loaded is None:
        raise NotFoundError("Consignment not found.")
    return serialize_consignment(loaded)
