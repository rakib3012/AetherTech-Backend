"""T21 Steadfast Courier & Status Sync tests (dispatch, webhook, polling, COD, RBAC, CSRF)."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.constants import (
    ADMIN_AUTH_COOKIE,
    ADMIN_CSRF_COOKIE,
    CSRF_HEADER_NAME,
    CUSTOMER_AUTH_COOKIE,
    CUSTOMER_CSRF_COOKIE,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from core.database import get_db
from core.exceptions import IntegrationError
from core.security import rate_limiter
from integrations.steadfast import FakeCourierAdapter, get_courier_dependency
from main import create_app
from models.audit_log import AuditLog
from models.category import Category
from models.consignment import Consignment
from models.courier_event import CourierEvent
from models.order import Order
from models.order_history import OrderStatusHistory
from models.product import Product
from models.product_variant import ProductVariant
from models.stock_ledger import StockLedger
from services import settings_service
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio

WEBHOOK_SECRET = "test-steadfast-webhook-secret-32chars"


async def _make_client_with_courier(
    db_session: AsyncSession,
    base_settings: Settings,
    *,
    courier_adapter: FakeCourierAdapter | None,
    webhook_secret: str = WEBHOOK_SECRET,
) -> AsyncGenerator[AsyncClient]:
    """Build an isolated AsyncClient with optional FakeCourierAdapter and webhook secret."""
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()
    app = create_app()

    custom_settings = base_settings.model_copy(
        update={"STEADFAST_WEBHOOK_SECRET": webhook_secret}
    )

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: custom_settings
    app.dependency_overrides[get_courier_dependency] = lambda: courier_adapter

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


@pytest.fixture()
def fake_courier() -> FakeCourierAdapter:
    return FakeCourierAdapter()


@pytest.fixture()
async def courier_client(
    db_session: AsyncSession,
    test_settings: Settings,
    fake_courier: FakeCourierAdapter,
) -> AsyncGenerator[AsyncClient]:
    async for async_client in _make_client_with_courier(
        db_session,
        test_settings,
        courier_adapter=fake_courier,
    ):
        yield async_client


async def _login_admin(
    client: AsyncClient,
    *,
    email: str,
    password: str = "AdminPass123!",
) -> tuple[str, dict[str, str]]:
    res = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": password},
    )
    assert res.status_code == 200, res.text
    csrf = res.json()["csrf_token"]
    cookies = {
        ADMIN_AUTH_COOKIE: res.cookies[ADMIN_AUTH_COOKIE],
        ADMIN_CSRF_COOKIE: res.cookies[ADMIN_CSRF_COOKIE],
    }
    client.cookies.clear()
    return csrf, cookies


async def _login_customer(
    client: AsyncClient,
    *,
    phone: str = "01711111111",
    password: str = "StrongPass123!",
) -> tuple[str, dict[str, str]]:
    res = await client.post(
        "/api/v1/auth/login",
        json={"identifier": phone, "password": password},
    )
    assert res.status_code == 200, res.text
    csrf = res.json()["csrf_token"]
    cookies = {
        CUSTOMER_AUTH_COOKIE: res.cookies[CUSTOMER_AUTH_COOKIE],
        CUSTOMER_CSRF_COOKIE: res.cookies[CUSTOMER_CSRF_COOKIE],
    }
    client.cookies.clear()
    return csrf, cookies


async def _setup_actors(
    client: AsyncClient,
    db: AsyncSession,
) -> dict[str, tuple[str, dict[str, str]]]:
    await make_admin(db, name="Super", email="super@aethertech.local", role=ROLE_SUPER_ADMIN)
    await make_admin(db, name="Admin", email="admin@aethertech.local", role=ROLE_ADMIN)
    await make_admin(db, name="Operator", email="operator@aethertech.local", role=ROLE_OPERATOR)
    await make_customer(db, phone="01711111111", email="cust@example.com")

    return {
        "super_admin": await _login_admin(client, email="super@aethertech.local"),
        "admin": await _login_admin(client, email="admin@aethertech.local"),
        "operator": await _login_admin(client, email="operator@aethertech.local"),
        "customer": await _login_customer(client, phone="01711111111"),
        "anonymous": ("", {}),
    }


async def _make_variant(
    db: AsyncSession,
    *,
    slug: str,
    stock: int = 10,
    price: str = "1500.00",
) -> ProductVariant:
    category = Category(name=f"{slug} Cat", slug=f"{slug}-cat", is_active=True)
    db.add(category)
    await db.flush()
    variant = ProductVariant(
        sku=f"SKU-{slug.upper()}",
        options={"color": "Black"},
        price=Decimal(price),
        stock=stock,
        track_stock=True,
        low_stock_alert=3,
        is_active=True,
    )
    product = Product(
        name=f"{slug} Product",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        offer_price=None,
        specs={"color": "Black"},
        delivery_charge=Decimal("60.00"),
        always_charge_delivery=False,
        free_delivery=False,
        is_active=True,
        variants=[variant],
    )
    db.add(product)
    await db.commit()
    await db.refresh(variant)
    return variant


async def _place_order(
    client: AsyncClient,
    db: AsyncSession,
    *,
    variant_id: int,
    phone: str,
    idempotency_key: str,
    qty: int = 1,
) -> dict[str, object]:
    res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": idempotency_key},
        json={
            "name": "Buyer One",
            "phone": phone,
            "district": "Dhaka",
            "thana": "Dhanmondi",
            "address": "House 12, Road 5",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": qty}],
        },
    )
    assert res.status_code == 201, res.text
    payload = dict(res.json())
    order_id = await db.scalar(
        select(Order.id).where(Order.order_number == str(payload["order_number"]))
    )
    assert order_id is not None
    payload["id"] = order_id
    return payload


async def _confirm_order(
    client: AsyncClient,
    *,
    order_id: int,
    csrf: str,
    cookies: dict[str, str],
) -> dict[str, object]:
    res = await client.post(
        f"/api/v1/admin/orders/{order_id}/status",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
        json={"status": "Confirmed", "note": "Confirmed by staff"},
    )
    assert res.status_code == 200, res.text
    return dict(res.json())


# ---------------------------------------------------------------------------
# 1. Auto-dispatch on Confirm + Idempotent Retry
# ---------------------------------------------------------------------------


async def test_confirm_creates_one_consignment_and_retry_creates_no_duplicate(
    courier_client: AsyncClient,
    db_session: AsyncSession,
    fake_courier: FakeCourierAdapter,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["admin"]
    variant = await _make_variant(db_session, slug="confirm-dispatch", stock=10)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000001",
        idempotency_key="t21-confirm-1",
    )
    order_id = int(str(placed["id"]))

    detail = await _confirm_order(
        courier_client,
        order_id=order_id,
        csrf=csrf,
        cookies=cookies,
    )
    assert detail["status"] == "Sent to courier"
    consignment = detail["consignment"]
    assert isinstance(consignment, dict)
    assert consignment["courier"] == "steadfast"
    assert consignment["raw_status"] == "in_review"
    assert consignment["mapped_status"] == "Sent to courier"
    assert Decimal(str(consignment["cod_amount"])) == Decimal("1560.00")
    assert len(consignment["events"]) == 1
    assert consignment["events"][0]["source"] == "create"

    # Retrying dispatch MUST return the existing consignment with zero duplicate bookings.
    retry = await courier_client.post(
        f"/api/v1/admin/orders/{order_id}/dispatch",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["consignment_id"] == consignment["consignment_id"]
    assert retry.json()["tracking_code"] == consignment["tracking_code"]

    count = await db_session.scalar(select(func.count(Consignment.id)))
    assert count == 1
    assert len(fake_courier._by_cid) == 1


# ---------------------------------------------------------------------------
# 2. Failure Isolation on Confirm + Manual Retry Recovery
# ---------------------------------------------------------------------------


async def test_confirm_commits_stock_when_steadfast_fails_and_manual_retry_succeeds(
    courier_client: AsyncClient,
    db_session: AsyncSession,
    fake_courier: FakeCourierAdapter,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["admin"]
    variant = await _make_variant(db_session, slug="fail-retry", stock=5)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000002",
        idempotency_key="t21-fail-retry",
        qty=2,
    )
    order_id = int(str(placed["id"]))

    fake_courier.set_error(
        IntegrationError("Steadfast timeout", status_code=504, code="integration_timeout")
    )
    detail = await _confirm_order(
        courier_client,
        order_id=order_id,
        csrf=csrf,
        cookies=cookies,
    )
    # Order stays Confirmed, stock deduction is preserved, no consignment yet.
    assert detail["status"] == "Confirmed"
    assert detail["consignment"] is None
    await db_session.refresh(variant)
    assert variant.stock == 3

    # Steadfast recovers -> manual dispatch succeeds and moves to Sent to courier.
    fake_courier.set_error(None)
    dispatched = await courier_client.post(
        f"/api/v1/admin/orders/{order_id}/dispatch",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert dispatched.status_code == 200, dispatched.text
    assert dispatched.json()["mapped_status"] == "Sent to courier"

    order = await db_session.get(Order, order_id)
    assert order is not None
    assert order.status == "Sent to courier"


async def test_manual_dispatch_returns_503_when_steadfast_unconfigured(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    async for unconfigured_client in _make_client_with_courier(
        db_session,
        test_settings,
        courier_adapter=None,
    ):
        actors = await _setup_actors(unconfigured_client, db_session)
        csrf, cookies = actors["admin"]
        variant = await _make_variant(db_session, slug="uncfg-dispatch", stock=5)
        placed = await _place_order(
            unconfigured_client,
            db_session,
            variant_id=variant.id,
            phone="01722000003",
            idempotency_key="t21-uncfg",
        )
        order_id = int(str(placed["id"]))

        detail = await _confirm_order(
            unconfigured_client,
            order_id=order_id,
            csrf=csrf,
            cookies=cookies,
        )
        assert detail["status"] == "Confirmed"
        assert detail["consignment"] is None

        manual = await unconfigured_client.post(
            f"/api/v1/admin/orders/{order_id}/dispatch",
            headers={CSRF_HEADER_NAME: csrf},
            cookies=cookies,
        )
        assert manual.status_code == 503
        assert manual.json()["code"] == "integration_unconfigured"


# ---------------------------------------------------------------------------
# 3. Webhook Auth, Status Mapping, Timeline Update & Idempotency
# ---------------------------------------------------------------------------


async def test_webhook_auth_mapping_and_idempotency(
    courier_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["admin"]
    variant = await _make_variant(db_session, slug="webhook-flow", stock=8)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000004",
        idempotency_key="t21-webhook",
    )
    order_id = int(str(placed["id"]))
    detail = await _confirm_order(
        courier_client,
        order_id=order_id,
        csrf=csrf,
        cookies=cookies,
    )
    consignment = detail["consignment"]
    assert isinstance(consignment, dict)
    cid = str(consignment["consignment_id"])
    consignment_pk = int(str(consignment["id"]))

    # Missing Bearer token -> 401
    no_auth = await courier_client.post(
        "/api/v1/courier/steadfast/webhook",
        json={"consignment_id": cid, "status": "pending"},
    )
    assert no_auth.status_code == 401

    # Wrong Bearer token -> 401
    bad_auth = await courier_client.post(
        "/api/v1/courier/steadfast/webhook",
        headers={"Authorization": "Bearer wrong-secret"},
        json={"consignment_id": cid, "status": "pending"},
    )
    assert bad_auth.status_code == 401

    # Valid Bearer token -> updates to Shipped + adds timeline entry
    ok1 = await courier_client.post(
        "/api/v1/courier/steadfast/webhook",
        headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
        json={
            "consignment_id": cid,
            "status": "pending",
            "tracking_message": "Parcel picked up by Steadfast hub",
        },
    )
    assert ok1.status_code == 200, ok1.text
    assert ok1.json()["mapped_status"] == "Shipped"
    assert ok1.json()["order_status"] == "Shipped"

    history_count_after_first = await db_session.scalar(
        select(func.count(OrderStatusHistory.id)).where(
            OrderStatusHistory.order_id == order_id
        )
    )
    events_count_after_first = await db_session.scalar(
        select(func.count(CourierEvent.id)).where(
            CourierEvent.consignment_id == consignment_pk
        )
    )

    # Repeated identical webhook -> strictly idempotent (no new history or event rows)
    ok_dup = await courier_client.post(
        "/api/v1/courier/steadfast/webhook",
        headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
        json={"consignment_id": cid, "status": "pending"},
    )
    assert ok_dup.status_code == 200, ok_dup.text
    assert ok_dup.json()["order_status"] == "Shipped"

    history_count_after_dup = await db_session.scalar(
        select(func.count(OrderStatusHistory.id)).where(
            OrderStatusHistory.order_id == order_id
        )
    )
    events_count_after_dup = await db_session.scalar(
        select(func.count(CourierEvent.id)).where(
            CourierEvent.consignment_id == consignment_pk
        )
    )
    assert history_count_after_dup == history_count_after_first
    assert events_count_after_dup == events_count_after_first


async def test_webhook_returns_503_when_secret_unconfigured(
    db_session: AsyncSession,
    test_settings: Settings,
    fake_courier: FakeCourierAdapter,
) -> None:
    async for no_secret_client in _make_client_with_courier(
        db_session,
        test_settings,
        courier_adapter=fake_courier,
        webhook_secret="",
    ):
        res = await no_secret_client.post(
            "/api/v1/courier/steadfast/webhook",
            headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
            json={"consignment_id": "1001", "status": "pending"},
        )
        assert res.status_code == 503


# ---------------------------------------------------------------------------
# 4. Polling Sync (Single + Batch Active)
# ---------------------------------------------------------------------------


async def test_polling_single_and_sync_active_consignments(
    courier_client: AsyncClient,
    db_session: AsyncSession,
    fake_courier: FakeCourierAdapter,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["operator"]
    variant = await _make_variant(db_session, slug="poll-flow", stock=10)

    p1 = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000005",
        idempotency_key="t21-poll-1",
    )
    p2 = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000006",
        idempotency_key="t21-poll-2",
    )
    d1 = await _confirm_order(
        courier_client,
        order_id=int(str(p1["id"])),
        csrf=csrf,
        cookies=cookies,
    )
    d2 = await _confirm_order(
        courier_client,
        order_id=int(str(p2["id"])),
        csrf=csrf,
        cookies=cookies,
    )
    c1 = d1["consignment"]
    c2 = d2["consignment"]
    assert isinstance(c1, dict) and isinstance(c2, dict)

    # Single consignment poll: pending -> Shipped
    fake_courier.set_status(str(c1["consignment_id"]), "pending")
    single_res = await courier_client.post(
        f"/api/v1/admin/courier/consignments/{c1['id']}/sync",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert single_res.status_code == 200, single_res.text
    assert single_res.json()["mapped_status"] == "Shipped"
    assert single_res.json()["events"][-1]["source"] == "poll"

    # Active batch sync: c1 -> delivered, c2 -> pending
    fake_courier.set_status(str(c1["consignment_id"]), "delivered")
    fake_courier.set_status(str(c2["consignment_id"]), "pending")
    batch_res = await courier_client.post(
        "/api/v1/admin/courier/sync-active",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert batch_res.status_code == 200, batch_res.text
    assert batch_res.json() == {"checked": 2, "updated": 2, "failed": 0}

    o1 = await db_session.get(Order, int(str(p1["id"])))
    o2 = await db_session.get(Order, int(str(p2["id"])))
    assert o1 is not None and o1.status == "Delivered"
    assert o2 is not None and o2.status == "Shipped"

    # Next batch sync should only check c2 because o1 is now in final status Delivered.
    batch_res_2 = await courier_client.post(
        "/api/v1/admin/courier/sync-active",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert batch_res_2.status_code == 200
    assert batch_res_2.json()["checked"] == 1


# ---------------------------------------------------------------------------
# 5. Unknown Raw Status Never Changes Order Status or Timeline
# ---------------------------------------------------------------------------


async def test_unknown_raw_status_never_changes_order_via_webhook_or_poll(
    courier_client: AsyncClient,
    db_session: AsyncSession,
    fake_courier: FakeCourierAdapter,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["admin"]
    variant = await _make_variant(db_session, slug="unknown-status", stock=6)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000007",
        idempotency_key="t21-unknown",
    )
    order_id = int(str(placed["id"]))
    detail = await _confirm_order(
        courier_client,
        order_id=order_id,
        csrf=csrf,
        cookies=cookies,
    )
    consignment = detail["consignment"]
    assert isinstance(consignment, dict)
    cid = str(consignment["consignment_id"])
    consignment_pk = int(str(consignment["id"]))

    history_before = await db_session.scalar(
        select(func.count(OrderStatusHistory.id)).where(
            OrderStatusHistory.order_id == order_id
        )
    )

    # Unknown status via webhook
    wh = await courier_client.post(
        "/api/v1/courier/steadfast/webhook",
        headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
        json={"consignment_id": cid, "status": "customs_clearance_xyz"},
    )
    assert wh.status_code == 200, wh.text
    assert wh.json()["raw_status"] == "customs_clearance_xyz"
    assert wh.json()["mapped_status"] is None
    assert wh.json()["order_status"] == "Sent to courier"

    # Unknown status via poll
    fake_courier.set_status(cid, "future_mystery_status")
    polled = await courier_client.post(
        f"/api/v1/admin/courier/consignments/{consignment_pk}/sync",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert polled.status_code == 200, polled.text
    assert polled.json()["raw_status"] == "future_mystery_status"
    assert polled.json()["mapped_status"] is None

    order = await db_session.get(Order, order_id)
    assert order is not None
    assert order.status == "Sent to courier"

    history_after = await db_session.scalar(
        select(func.count(OrderStatusHistory.id)).where(
            OrderStatusHistory.order_id == order_id
        )
    )
    assert history_after == history_before


# ---------------------------------------------------------------------------
# 6. Final Status Immutability & Courier Cancelled Never Auto-Restores Stock
# ---------------------------------------------------------------------------


async def test_final_status_never_regresses_and_courier_cancelled_never_restores_stock(
    courier_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["admin"]
    variant = await _make_variant(db_session, slug="final-stock", stock=5)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000008",
        idempotency_key="t21-final-stock",
        qty=2,
    )
    order_id = int(str(placed["id"]))
    detail = await _confirm_order(
        courier_client,
        order_id=order_id,
        csrf=csrf,
        cookies=cookies,
    )
    consignment = detail["consignment"]
    assert isinstance(consignment, dict)
    cid = str(consignment["consignment_id"])

    await db_session.refresh(variant)
    assert variant.stock == 3

    # Steadfast reports 'cancelled' -> maps to Returned, MUST NOT auto-restore stock.
    wh_cancel = await courier_client.post(
        "/api/v1/courier/steadfast/webhook",
        headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
        json={"consignment_id": cid, "status": "cancelled"},
    )
    assert wh_cancel.status_code == 200, wh_cancel.text
    assert wh_cancel.json()["mapped_status"] == "Returned"
    assert wh_cancel.json()["order_status"] == "Returned"

    await db_session.refresh(variant)
    assert variant.stock == 3
    restore_ledger_count = await db_session.scalar(
        select(func.count(StockLedger.id)).where(
            StockLedger.order_id == order_id,
            StockLedger.reason.in_(("order_cancel_restore", "return_restock")),
        )
    )
    assert restore_ledger_count == 0

    # Late webhook reporting 'delivered' or 'pending' MUST NOT regress final Returned order.
    late_wh = await courier_client.post(
        "/api/v1/courier/steadfast/webhook",
        headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
        json={"consignment_id": cid, "status": "delivered"},
    )
    assert late_wh.status_code == 200, late_wh.text
    assert late_wh.json()["order_status"] == "Returned"


# ---------------------------------------------------------------------------
# 7. COD Reconciliation + Audit Log + List Summary
# ---------------------------------------------------------------------------


async def test_cod_reconciliation_discrepancy_audit_and_summary(
    courier_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["admin"]
    variant = await _make_variant(db_session, slug="cod-reconcile", stock=10, price="1000.00")

    p1 = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000009",
        idempotency_key="t21-cod-1",
    )
    p2 = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000010",
        idempotency_key="t21-cod-2",
    )
    d1 = await _confirm_order(
        courier_client,
        order_id=int(str(p1["id"])),
        csrf=csrf,
        cookies=cookies,
    )
    d2 = await _confirm_order(
        courier_client,
        order_id=int(str(p2["id"])),
        csrf=csrf,
        cookies=cookies,
    )
    c1 = d1["consignment"]
    c2 = d2["consignment"]
    assert isinstance(c1, dict) and isinstance(c2, dict)

    # Reconcile c1 with Tk 60 shortage (COD 1060.00, collected 1000.00 -> discrepancy -60.00)
    rec = await courier_client.post(
        f"/api/v1/admin/courier/consignments/{c1['id']}/reconcile",
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
        json={"collected_amount": "1000.00", "note": "Customer paid 1000 only"},
    )
    assert rec.status_code == 200, rec.text
    body = rec.json()
    assert Decimal(str(body["cod_amount"])) == Decimal("1060.00")
    assert Decimal(str(body["collected_amount"])) == Decimal("1000.00")
    assert Decimal(str(body["discrepancy_amount"])) == Decimal("-60.00")
    assert body["reconciled_at"] is not None
    assert body["reconciled_by_name"] == "Admin"
    assert body["reconciliation_note"] == "Customer paid 1000 only"

    # Verify audit_logs entry written
    audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.action == "courier.cod_reconciled",
            AuditLog.entity == f"consignment:{c1['id']}",
        )
    )
    assert audit is not None
    assert audit.after is not None
    assert audit.after["discrepancy_amount"] == "-60.00"

    # Verify list endpoint & Decimal COD summary
    listed = await courier_client.get(
        "/api/v1/admin/courier/consignments",
        cookies=cookies,
    )
    assert listed.status_code == 200, listed.text
    list_body = listed.json()
    assert list_body["total"] == 2
    summary = list_body["summary"]
    assert Decimal(str(summary["total_cod_amount"])) == Decimal("2120.00")
    assert Decimal(str(summary["total_collected_amount"])) == Decimal("1000.00")
    assert Decimal(str(summary["pending_cod_amount"])) == Decimal("1060.00")
    assert summary["reconciled_count"] == 1
    assert summary["unreconciled_count"] == 1
    assert summary["discrepancy_count"] == 1

    # Filter by discrepancy returns only c1
    disc_list = await courier_client.get(
        "/api/v1/admin/courier/consignments?reconciled=discrepancy",
        cookies=cookies,
    )
    assert disc_list.status_code == 200
    assert disc_list.json()["total"] == 1
    assert disc_list.json()["items"][0]["id"] == c1["id"]


# ---------------------------------------------------------------------------
# 8. 5-Actor RBAC & CSRF Tests on Every Admin Courier Endpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("actor_key", "expected_status"),
    [
        ("super_admin", 200),
        ("admin", 200),
        ("operator", 200),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_dispatch_and_sync_endpoints_rbac(
    courier_client: AsyncClient,
    db_session: AsyncSession,
    actor_key: str,
    expected_status: int,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    admin_csrf, admin_cookies = actors["admin"]
    variant = await _make_variant(db_session, slug=f"rbac-disp-{actor_key}", stock=10)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000011",
        idempotency_key=f"t21-rbac-disp-{actor_key}",
    )
    order_id = int(str(placed["id"]))
    detail = await _confirm_order(
        courier_client,
        order_id=order_id,
        csrf=admin_csrf,
        cookies=admin_cookies,
    )
    consignment = detail["consignment"]
    assert isinstance(consignment, dict)
    consignment_id = int(str(consignment["id"]))

    csrf, cookies = actors[actor_key]
    headers = {CSRF_HEADER_NAME: csrf} if csrf else {}

    for path in (
        f"/api/v1/admin/orders/{order_id}/dispatch",
        f"/api/v1/admin/courier/consignments/{consignment_id}/sync",
        "/api/v1/admin/courier/sync-active",
    ):
        res = await courier_client.post(path, headers=headers, cookies=cookies)
        assert res.status_code == expected_status, f"{actor_key} -> {path}: {res.text}"


@pytest.mark.parametrize(
    ("actor_key", "expected_status"),
    [
        ("super_admin", 200),
        ("admin", 200),
        ("operator", 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_courier_reconcile_endpoints_rbac(
    courier_client: AsyncClient,
    db_session: AsyncSession,
    actor_key: str,
    expected_status: int,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    admin_csrf, admin_cookies = actors["admin"]
    variant = await _make_variant(db_session, slug=f"rbac-rec-{actor_key}", stock=10)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000012",
        idempotency_key=f"t21-rbac-rec-{actor_key}",
    )
    detail = await _confirm_order(
        courier_client,
        order_id=int(str(placed["id"])),
        csrf=admin_csrf,
        cookies=admin_cookies,
    )
    consignment = detail["consignment"]
    assert isinstance(consignment, dict)
    consignment_id = int(str(consignment["id"]))

    csrf, cookies = actors[actor_key]
    headers = {CSRF_HEADER_NAME: csrf} if csrf else {}

    list_res = await courier_client.get(
        "/api/v1/admin/courier/consignments",
        cookies=cookies,
    )
    assert list_res.status_code == expected_status, f"{actor_key} GET list: {list_res.text}"

    rec_res = await courier_client.post(
        f"/api/v1/admin/courier/consignments/{consignment_id}/reconcile",
        headers=headers,
        cookies=cookies,
        json={"collected_amount": "1560.00"},
    )
    assert rec_res.status_code == expected_status, f"{actor_key} POST reconcile: {rec_res.text}"


async def test_admin_courier_mutating_endpoints_require_csrf(
    courier_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(courier_client, db_session)
    csrf, cookies = actors["admin"]
    variant = await _make_variant(db_session, slug="csrf-courier", stock=5)
    placed = await _place_order(
        courier_client,
        db_session,
        variant_id=variant.id,
        phone="01722000013",
        idempotency_key="t21-csrf",
    )
    order_id = int(str(placed["id"]))
    detail = await _confirm_order(
        courier_client,
        order_id=order_id,
        csrf=csrf,
        cookies=cookies,
    )
    consignment = detail["consignment"]
    assert isinstance(consignment, dict)
    consignment_id = int(str(consignment["id"]))

    for path, body in (
        (f"/api/v1/admin/orders/{order_id}/dispatch", None),
        (f"/api/v1/admin/courier/consignments/{consignment_id}/sync", None),
        ("/api/v1/admin/courier/sync-active", None),
        (
            f"/api/v1/admin/courier/consignments/{consignment_id}/reconcile",
            {"collected_amount": "1560.00"},
        ),
    ):
        res = await courier_client.post(path, cookies=cookies, json=body)
        assert res.status_code == 403, (
            f"Expected 403 without CSRF for {path}, got {res.status_code}"
        )
        assert res.json()["code"] == "csrf_invalid"
