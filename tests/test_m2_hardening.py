"""T26 M2 Hardening & Acceptance test suite: end-to-end M2 flows with fake providers."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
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
    ROLE_ADMIN,
    ROLE_OPERATOR,
    TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS,
)
from core.database import get_db
from core.exceptions import IntegrationError
from core.security import rate_limiter
from integrations.fraud_provider import (
    FAIL_OPEN_NOTE,
    FakeFraudProvider,
    FraudCheckResult,
    get_fraud_provider_dependency,
)
from integrations.steadfast import FakeCourierAdapter, get_courier_dependency
from main import create_app
from models.audit_log import AuditLog
from models.blacklist import BlacklistEntry
from models.category import Category
from models.courier_event import CourierEvent
from models.customer import CustomerProfile
from models.fraud_check_cache import FraudCheckCache
from models.incomplete_order import IncompleteOrder
from models.order import Order
from models.order_history import OrderStatusHistory
from models.product import Product
from models.product_variant import ProductVariant
from models.risk_assessment import RiskAssessment
from models.stock_ledger import StockLedger
from models.stock_reservation import StockReservation
from repositories import fraud_cache_repository
from services import settings_service
from services.order_service import TRACK_ORDER_NOT_FOUND_MESSAGE
from tests.conftest import make_admin

pytestmark = pytest.mark.anyio

WEBHOOK_SECRET = "m2-hardening-steadfast-secret-32c"


@asynccontextmanager
async def _m2_client(
    db_session: AsyncSession,
    base_settings: Settings,
    *,
    courier_adapter: FakeCourierAdapter | None,
    fraud_provider: FakeFraudProvider,
    webhook_secret: str = WEBHOOK_SECRET,
) -> AsyncGenerator[AsyncClient]:
    """Create an isolated AsyncClient with fake courier and fraud providers (zero network)."""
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
    app.dependency_overrides[get_fraud_provider_dependency] = lambda: fraud_provider

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client

    app.dependency_overrides.clear()
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()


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
    csrf = str(res.json()["csrf_token"])
    cookies = {
        ADMIN_AUTH_COOKIE: res.cookies[ADMIN_AUTH_COOKIE],
        ADMIN_CSRF_COOKIE: res.cookies[ADMIN_CSRF_COOKIE],
    }
    client.cookies.clear()
    return csrf, cookies


async def _make_variant(
    db: AsyncSession,
    *,
    slug: str,
    stock: int,
    price: str,
    free_delivery: bool = True,
    always_reserve: bool = False,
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
        delivery_charge=Decimal("0.00") if free_delivery else Decimal("60.00"),
        always_charge_delivery=False,
        free_delivery=free_delivery,
        always_reserve=always_reserve,
        is_active=True,
        variants=[variant],
    )
    db.add(product)
    await db.commit()
    await db.refresh(variant)
    return variant


def _checkout_payload(
    *,
    variant_id: int,
    phone: str,
    name: str = "Rakibuzzaman Rakib",
    qty: int = 1,
    duplicate_override: bool = False,
) -> dict[str, object]:
    return {
        "name": name,
        "phone": phone,
        "district": "Dhaka",
        "thana": "Dhanmondi",
        "address": "House 42, Road 9/A, Secret Apartment 5B",
        "delivery_zone": "dhaka",
        "items": [{"variant_id": variant_id, "quantity": qty}],
        "offers_opt_in": False,
        "duplicate_override": duplicate_override,
    }


# ---------------------------------------------------------------------------
# 1. Full M2 Order Lifecycle End-to-End
# ---------------------------------------------------------------------------


async def test_m2_full_order_lifecycle_end_to_end(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Incomplete -> Risk/Fraud -> Call log -> Confirm/Steadfast -> Webhook -> Track -> COD."""
    await make_admin(
        db_session,
        name="M2 Admin",
        email="m2-admin@aethertech.local",
        role=ROLE_ADMIN,
    )
    await make_admin(
        db_session,
        name="M2 Operator",
        email="m2-operator@aethertech.local",
        role=ROLE_OPERATOR,
    )
    variant = await _make_variant(
        db_session,
        slug="m2-e2e-laptop",
        stock=5,
        price="12500.00",
        free_delivery=True,
    )

    phone = "01711223344"
    fake_courier = FakeCourierAdapter()
    fake_fraud = FakeFraudProvider()
    fake_fraud.set_result(
        phone,
        FraudCheckResult(
            phone=phone,
            total_parcels=10,
            delivered_parcels=6,
            cancelled_parcels=4,
            delivery_ratio=Decimal("60.00"),
            provider_name="fake_fraud_provider",
            raw_payload={"phone": phone, "total_parcels": 10, "delivered_parcels": 6},
            checked_at=datetime.now(UTC),
        ),
    )

    async with _m2_client(
        db_session,
        test_settings,
        courier_adapter=fake_courier,
        fraud_provider=fake_fraud,
    ) as client:
        admin_csrf, admin_cookies = await _login_admin(client, email="m2-admin@aethertech.local")
        op_csrf, op_cookies = await _login_admin(client, email="m2-operator@aethertech.local")

        dash_before = await client.get(
            "/api/v1/admin/dashboard?range=today",
            cookies=admin_cookies,
        )
        assert dash_before.status_code == 200, dash_before.text

        # Step 1: Capture incomplete checkout -> Admin Incomplete tab, isolated from KPIs/stock.
        capture_res = await client.post(
            "/api/v1/incomplete-orders",
            json={
                "session_id": "m2-e2e-sess-01",
                "phone": phone,
                "name": "Rakibuzzaman Rakib",
                "district": "Dhaka",
                "thana": "Dhanmondi",
                "address": "House 42, Road 9/A, Secret Apartment 5B",
                "cart": [
                    {
                        "variant_id": variant.id,
                        "product_id": variant.product_id,
                        "product_name": "m2-e2e-laptop Product",
                        "sku": variant.sku,
                        "quantity": 1,
                        "unit_price": "12500.00",
                    }
                ],
            },
        )
        assert capture_res.status_code == 200, capture_res.text
        assert capture_res.json()["saved"] is True
        incomplete_id = int(capture_res.json()["id"])

        inc_list_before = await client.get(
            "/api/v1/admin/incomplete-orders",
            cookies=admin_cookies,
        )
        assert inc_list_before.status_code == 200
        assert inc_list_before.json()["total"] == 1
        assert inc_list_before.json()["items"][0]["id"] == incomplete_id

        dash_after_capture = await client.get(
            "/api/v1/admin/dashboard?range=today",
            cookies=admin_cookies,
        )
        assert dash_after_capture.status_code == 200
        assert dash_after_capture.json() == dash_before.json()
        await db_session.refresh(variant)
        assert variant.stock == 5
        assert (await db_session.scalar(select(func.count(StockReservation.id)))) == 0

        # Step 2: Place high-value (>= 10,000, < 30,000) COD order with FakeFraudProvider.
        order_res = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-e2e-order-1"},
            json=_checkout_payload(
                variant_id=variant.id,
                phone=phone,
                name="Rakibuzzaman Rakib",
                qty=1,
            ),
        )
        assert order_res.status_code == 201, order_res.text
        order_number = str(order_res.json()["order_number"])

        order = await db_session.scalar(
            select(Order).where(Order.order_number == order_number)
        )
        assert order is not None
        order_id = order.id

        # Verify stored RiskAssessment & hashed fraud_check_cache entry.
        assessment = await db_session.scalar(
            select(RiskAssessment).where(RiskAssessment.order_id == order_id)
        )
        assert assessment is not None
        assert assessment.score == 60  # Base 20 + high-value 15 + low external ratio 25
        assert assessment.band == "Medium"
        assert assessment.external_ratio == Decimal("60.00")
        reason_codes = {str(r["code"]) for r in assessment.reasons}
        assert "low_external_ratio" in reason_codes
        assert all(bool(r.get("label")) for r in assessment.reasons)

        phone_hash = fraud_cache_repository.hash_phone_for_cache(phone)
        cache_row = await db_session.scalar(
            select(FraudCheckCache).where(FraudCheckCache.phone_hash == phone_hash)
        )
        assert cache_row is not None
        assert cache_row.result["delivery_ratio"] == "60.00"
        assert phone not in json.dumps(cache_row.result)

        # Verify incomplete checkout converted and hidden from Admin Incomplete tab.
        inc_list_after = await client.get(
            "/api/v1/admin/incomplete-orders",
            cookies=admin_cookies,
        )
        assert inc_list_after.status_code == 200
        assert inc_list_after.json()["total"] == 0

        inc_row = await db_session.get(IncompleteOrder, incomplete_id)
        assert inc_row is not None
        assert inc_row.converted_order_id == order_id

        # Verify Dashboard Action Queue includes this order in high_value_pending_count.
        dash_with_order = await client.get(
            "/api/v1/admin/dashboard?range=today",
            cookies=admin_cookies,
        )
        assert dash_with_order.status_code == 200
        aq = dash_with_order.json()["action_queue"]
        assert aq["high_value_pending_count"] == 1
        assert [o["order_number"] for o in aq["high_value_pending_orders"]] == [order_number]

        # Step 3: Confirm without call log blocked; adding call log allows Confirm + Steadfast.
        blocked_confirm = await client.post(
            f"/api/v1/admin/orders/{order_id}/status",
            headers={CSRF_HEADER_NAME: op_csrf},
            cookies=op_cookies,
            json={"status": "Confirmed"},
        )
        assert blocked_confirm.status_code == 409
        assert blocked_confirm.json()["code"] == "call_log_required"

        call_log_res = await client.post(
            f"/api/v1/admin/orders/{order_id}/call-logs",
            headers={CSRF_HEADER_NAME: op_csrf},
            cookies=op_cookies,
            json={"outcome": "confirmed", "note": "Verified COD order by phone."},
        )
        assert call_log_res.status_code == 201, call_log_res.text

        confirm_res = await client.post(
            f"/api/v1/admin/orders/{order_id}/status",
            headers={CSRF_HEADER_NAME: op_csrf},
            cookies=op_cookies,
            json={"status": "Confirmed"},
        )
        assert confirm_res.status_code == 200, confirm_res.text
        confirm_body = confirm_res.json()
        assert confirm_body["status"] == "Sent to courier"

        await db_session.refresh(variant)
        assert variant.stock == 4

        consignment = confirm_body["consignment"]
        assert isinstance(consignment, dict)
        assert consignment["courier"] == "steadfast"
        assert len(fake_courier._by_cid) == 1
        cid = str(consignment["consignment_id"])
        consignment_pk = int(str(consignment["id"]))
        tracking_code = str(consignment["tracking_code"])

        # Step 4: Unknown Steadfast webhook status saved in courier_events; order stays unchanged.
        unknown_wh = await client.post(
            "/api/v1/courier/steadfast/webhook",
            headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
            json={"consignment_id": cid, "status": "customs_clearance_unknown"},
        )
        assert unknown_wh.status_code == 200, unknown_wh.text
        assert unknown_wh.json()["mapped_status"] is None
        assert unknown_wh.json()["order_status"] == "Sent to courier"

        unknown_event = await db_session.scalar(
            select(CourierEvent).where(
                CourierEvent.consignment_id == consignment_pk,
                CourierEvent.raw_status == "customs_clearance_unknown",
            )
        )
        assert unknown_event is not None
        await db_session.refresh(order)
        assert order.status == "Sent to courier"

        # Step 5: 'delivered' webhook moves order to Delivered and repeat is strictly idempotent.
        delivered_wh = await client.post(
            "/api/v1/courier/steadfast/webhook",
            headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
            json={
                "consignment_id": cid,
                "status": "delivered",
                "tracking_message": "Parcel delivered to customer.",
            },
        )
        assert delivered_wh.status_code == 200, delivered_wh.text
        assert delivered_wh.json()["mapped_status"] == "Delivered"
        assert delivered_wh.json()["order_status"] == "Delivered"

        history_after_deliver = await db_session.scalar(
            select(func.count(OrderStatusHistory.id)).where(
                OrderStatusHistory.order_id == order_id
            )
        )
        events_after_deliver = await db_session.scalar(
            select(func.count(CourierEvent.id)).where(
                CourierEvent.consignment_id == consignment_pk
            )
        )

        delivered_wh_repeat = await client.post(
            "/api/v1/courier/steadfast/webhook",
            headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
            json={"consignment_id": cid, "status": "delivered"},
        )
        assert delivered_wh_repeat.status_code == 200
        assert delivered_wh_repeat.json()["order_status"] == "Delivered"
        assert (
            await db_session.scalar(
                select(func.count(OrderStatusHistory.id)).where(
                    OrderStatusHistory.order_id == order_id
                )
            )
            == history_after_deliver
        )
        assert (
            await db_session.scalar(
                select(func.count(CourierEvent.id)).where(
                    CourierEvent.consignment_id == consignment_pk
                )
            )
            == events_after_deliver
        )

        # Step 6: Public track returns Delivered, masked name (no raw PII/risk), courier, timeline.
        track_res = await client.get(
            "/api/v1/orders/track",
            params={"order_number": order_number, "phone": phone},
        )
        assert track_res.status_code == 200, track_res.text
        track_body = track_res.json()
        assert track_body["order_number"] == order_number
        assert track_body["status_label"] == "Delivered"
        assert track_body["masked_name"] == "Ra*** Ra***"
        assert track_body["courier_name"] == "Steadfast"
        assert track_body["tracking_code"] == tracking_code
        assert [step["key"] for step in track_body["timeline"]] == [
            "placed",
            "confirmed",
            "handed_to_courier",
            "in_transit",
            "delivered",
        ]
        assert track_body["timeline"][-1]["completed"] is True
        assert track_body["timeline"][-1]["current"] is True

        for forbidden in (
            "Rakibuzzaman",
            phone,
            "Secret Apartment",
            "risk_score",
            "risk_band",
        ):
            assert forbidden not in track_res.text

        # Step 7: Reconcile COD -> Decimal collected_amount, discrepancy, and audit_logs entry.
        reconcile_res = await client.post(
            f"/api/v1/admin/courier/consignments/{consignment_pk}/reconcile",
            headers={CSRF_HEADER_NAME: admin_csrf},
            cookies=admin_cookies,
            json={"collected_amount": "12400.00", "note": "Tk 100 shortage reported"},
        )
        assert reconcile_res.status_code == 200, reconcile_res.text
        rec_body = reconcile_res.json()
        assert Decimal(str(rec_body["cod_amount"])) == Decimal("12500.00")
        assert Decimal(str(rec_body["collected_amount"])) == Decimal("12400.00")
        assert Decimal(str(rec_body["discrepancy_amount"])) == Decimal("-100.00")

        audit = await db_session.scalar(
            select(AuditLog).where(
                AuditLog.action == "courier.cod_reconciled",
                AuditLog.entity == f"consignment:{consignment_pk}",
            )
        )
        assert audit is not None
        assert audit.after is not None
        assert audit.after["discrepancy_amount"] == "-100.00"


# ---------------------------------------------------------------------------
# 2. High-Value >= 30,000 Admin-Only Gate & Fraud Provider Fail-Open
# ---------------------------------------------------------------------------


async def test_m2_high_value_30k_admin_only_and_fraud_fail_open(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Failing fraud provider fails open; >= 30k forces High band & Admin-only confirm + audit."""
    admin = await make_admin(
        db_session,
        name="HV Admin",
        email="hv-admin@aethertech.local",
        role=ROLE_ADMIN,
    )
    await make_admin(
        db_session,
        name="HV Operator",
        email="hv-operator@aethertech.local",
        role=ROLE_OPERATOR,
    )
    variant = await _make_variant(
        db_session,
        slug="m2-hv-30k-monitor",
        stock=5,
        price="32000.00",
        free_delivery=True,
    )

    fake_courier = FakeCourierAdapter()
    failing_fraud = FakeFraudProvider()
    failing_fraud.set_error(
        IntegrationError(
            "Upstream fraud provider timed out",
            status_code=504,
            code="integration_timeout",
            provider="fake_fraud_provider",
        )
    )

    async with _m2_client(
        db_session,
        test_settings,
        courier_adapter=fake_courier,
        fraud_provider=failing_fraud,
    ) as client:
        # Order placement MUST succeed (fail-open) despite IntegrationError from FraudProvider.
        order_res = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-hv-30k-order-1"},
            json=_checkout_payload(
                variant_id=variant.id,
                phone="01722334455",
                name="High Value Buyer",
                qty=1,
            ),
        )
        assert order_res.status_code == 201, order_res.text
        order_number = str(order_res.json()["order_number"])

        order = await db_session.scalar(
            select(Order).where(Order.order_number == order_number)
        )
        assert order is not None
        order_id = order.id

        assessment = await db_session.scalar(
            select(RiskAssessment).where(RiskAssessment.order_id == order_id)
        )
        assert assessment is not None
        assert assessment.external_ratio is None
        assert assessment.band == "High"

        fail_open_reasons = [
            r for r in assessment.reasons if r.get("code") == "fraud_provider_failed_open"
        ]
        assert len(fail_open_reasons) == 1
        assert fail_open_reasons[0]["points"] == 0
        assert FAIL_OPEN_NOTE in str(fail_open_reasons[0]["label"])

        # Operator logs a call but is STILL forbidden (403) from confirming >= 30,000.
        op_csrf, op_cookies = await _login_admin(client, email="hv-operator@aethertech.local")
        call_res = await client.post(
            f"/api/v1/admin/orders/{order_id}/call-logs",
            headers={CSRF_HEADER_NAME: op_csrf},
            cookies=op_cookies,
            json={"outcome": "confirmed", "note": "Operator verified buyer."},
        )
        assert call_res.status_code == 201

        op_confirm = await client.post(
            f"/api/v1/admin/orders/{order_id}/status",
            headers={CSRF_HEADER_NAME: op_csrf},
            cookies=op_cookies,
            json={"status": "Confirmed"},
        )
        assert op_confirm.status_code == 403

        # Admin confirms -> succeeds and writes order.high_value_confirm audit log.
        admin_csrf, admin_cookies = await _login_admin(client, email="hv-admin@aethertech.local")
        admin_confirm = await client.post(
            f"/api/v1/admin/orders/{order_id}/status",
            headers={CSRF_HEADER_NAME: admin_csrf},
            cookies=admin_cookies,
            json={"status": "Confirmed"},
        )
        assert admin_confirm.status_code == 200, admin_confirm.text
        assert admin_confirm.json()["status"] == "Sent to courier"

        audit = await db_session.scalar(
            select(AuditLog).where(
                AuditLog.action == "order.high_value_confirm",
                AuditLog.entity == f"order:{order_id}",
                AuditLog.actor_id == admin.id,
            )
        )
        assert audit is not None
        assert audit.after is not None
        assert audit.after["order_total"] == "32000.00"


# ---------------------------------------------------------------------------
# 3. Blacklist No Soft Hold & Last-Unit Protection
# ---------------------------------------------------------------------------


async def test_m2_blacklist_no_soft_hold_and_last_unit_protection(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Blacklisted phone gets neutral 201, score 100, 0 holds; genuine buyer holds last unit."""
    admin = await make_admin(
        db_session,
        name="BL Admin",
        email="bl-admin@aethertech.local",
        role=ROLE_ADMIN,
    )
    variant = await _make_variant(
        db_session,
        slug="m2-last-unit-gpu",
        stock=1,
        price="4500.00",
        free_delivery=True,
    )

    blacklisted_phone = "01799001122"
    db_session.add(
        BlacklistEntry(
            phone=blacklisted_phone,
            is_whitelisted=False,
            reason="Repeated fake COD orders",
            added_by=admin.id,
        )
    )
    await db_session.commit()

    fake_courier = FakeCourierAdapter()
    fake_fraud = FakeFraudProvider()

    async with _m2_client(
        db_session,
        test_settings,
        courier_adapter=fake_courier,
        fraud_provider=fake_fraud,
    ) as client:
        # 1. Blacklisted phone places order -> neutral 201, risk_score == 100, ZERO soft holds.
        bl_res = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-bl-order-1"},
            json=_checkout_payload(
                variant_id=variant.id,
                phone=blacklisted_phone,
                name="Blocked Buyer",
                qty=1,
            ),
        )
        assert bl_res.status_code == 201, bl_res.text
        bl_order = await db_session.scalar(
            select(Order).where(Order.order_number == str(bl_res.json()["order_number"]))
        )
        assert bl_order is not None

        bl_assessment = await db_session.scalar(
            select(RiskAssessment).where(RiskAssessment.order_id == bl_order.id)
        )
        assert bl_assessment is not None
        assert bl_assessment.score == 100
        assert bl_assessment.band == "High"

        active_holds_after_bl = await db_session.scalar(
            select(func.count(StockReservation.id)).where(
                StockReservation.variant_id == variant.id,
                StockReservation.released_at.is_(None),
            )
        )
        assert active_holds_after_bl == 0

        # 2. First genuine customer claims the last unit -> 201 + 1 active soft hold.
        genuine_1_res = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-genuine-1"},
            json=_checkout_payload(
                variant_id=variant.id,
                phone="01788001111",
                name="Genuine Customer One",
                qty=1,
            ),
        )
        assert genuine_1_res.status_code == 201, genuine_1_res.text
        g1_order = await db_session.scalar(
            select(Order).where(Order.order_number == str(genuine_1_res.json()["order_number"]))
        )
        assert g1_order is not None

        active_holds_after_g1 = list(
            (
                await db_session.scalars(
                    select(StockReservation).where(
                        StockReservation.variant_id == variant.id,
                        StockReservation.released_at.is_(None),
                    )
                )
            ).all()
        )
        assert len(active_holds_after_g1) == 1
        assert active_holds_after_g1[0].order_id == g1_order.id
        assert active_holds_after_g1[0].qty == 1

        # 3. Second genuine customer attempts to order the last unit -> blocked (422).
        genuine_2_res = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-genuine-2"},
            json=_checkout_payload(
                variant_id=variant.id,
                phone="01788002222",
                name="Genuine Customer Two",
                qty=1,
            ),
        )
        assert genuine_2_res.status_code == 422


# ---------------------------------------------------------------------------
# 4. Duplicate Override, Merge, Link Badges & Stock Restoration
# ---------------------------------------------------------------------------


async def test_m2_duplicate_override_merge_and_stock_restore(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Duplicate override creates linked Pending order; merge releases hold, links both & audits."""
    await make_admin(
        db_session,
        name="Dup Admin",
        email="dup-admin@aethertech.local",
        role=ROLE_ADMIN,
    )
    variant = await _make_variant(
        db_session,
        slug="m2-dup-headset",
        stock=3,
        price="2500.00",
        free_delivery=True,
        always_reserve=True,
    )
    variant_id = variant.id

    phone = "01733445566"
    fake_courier = FakeCourierAdapter()
    fake_fraud = FakeFraudProvider()

    async with _m2_client(
        db_session,
        test_settings,
        courier_adapter=fake_courier,
        fraud_provider=fake_fraud,
    ) as client:
        admin_csrf, admin_cookies = await _login_admin(client, email="dup-admin@aethertech.local")

        # Order A placed and confirmed (stock 3 -> 2, dispatched via Steadfast).
        res_a = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-dup-order-a"},
            json=_checkout_payload(
                variant_id=variant_id,
                phone=phone,
                name="Repeat Buyer",
                qty=1,
            ),
        )
        assert res_a.status_code == 201, res_a.text
        order_a_number = str(res_a.json()["order_number"])
        order_a = await db_session.scalar(
            select(Order).where(Order.order_number == order_a_number)
        )
        assert order_a is not None
        order_a_id = order_a.id

        confirm_a = await client.post(
            f"/api/v1/admin/orders/{order_a_id}/status",
            headers={CSRF_HEADER_NAME: admin_csrf},
            cookies=admin_cookies,
            json={"status": "Confirmed"},
        )
        assert confirm_a.status_code == 200, confirm_a.text
        await db_session.refresh(variant)
        assert variant.stock == 2

        # Active order A hard-blocks same phone + same product even with duplicate_override=True.
        hard_blocked = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-dup-hard-block"},
            json=_checkout_payload(
                variant_id=variant_id,
                phone=phone,
                name="Repeat Buyer",
                qty=1,
                duplicate_override=True,
            ),
        )
        assert hard_blocked.status_code == 409
        assert hard_blocked.json()["code"] == "active_order_exists"

        # Deliver Order A via webhook so it reaches a final status within the 24h duplicate window.
        consignment_a = confirm_a.json()["consignment"]
        assert isinstance(consignment_a, dict)
        deliver_a = await client.post(
            "/api/v1/courier/steadfast/webhook",
            headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
            json={"consignment_id": str(consignment_a["consignment_id"]), "status": "delivered"},
        )
        assert deliver_a.status_code == 200
        assert deliver_a.json()["order_status"] == "Delivered"

        # Soft duplicate warning fires when duplicate_override=False.
        warn_b = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-dup-warn-b"},
            json=_checkout_payload(
                variant_id=variant_id,
                phone=phone,
                name="Repeat Buyer",
                qty=1,
                duplicate_override=False,
            ),
        )
        assert warn_b.status_code == 409
        assert warn_b.json()["code"] == "duplicate_warning"

        # Customer overrides duplicate warning -> Order B created (Pending, duplicate_of_id = A.id).
        res_b = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-dup-order-b"},
            json=_checkout_payload(
                variant_id=variant_id,
                phone=phone,
                name="Repeat Buyer",
                qty=1,
                duplicate_override=True,
            ),
        )
        assert res_b.status_code == 201, res_b.text
        order_b_number = str(res_b.json()["order_number"])
        order_b = await db_session.scalar(
            select(Order).where(Order.order_number == order_b_number)
        )
        assert order_b is not None
        order_b_id = order_b.id
        assert order_b.status == "Pending"
        assert order_b.duplicate_of_id == order_a_id

        # Verify soft hold exists on Order B and Duplicate badge appears on list & detail.
        hold_b = await db_session.scalar(
            select(StockReservation).where(
                StockReservation.order_id == order_b_id,
                StockReservation.released_at.is_(None),
            )
        )
        assert hold_b is not None

        list_resp = await client.get("/api/v1/admin/orders", cookies=admin_cookies)
        assert list_resp.status_code == 200
        by_num = {item["order_number"]: item for item in list_resp.json()["items"]}
        assert by_num[order_b_number]["duplicate_of_id"] == order_a_id
        assert by_num[order_b_number]["duplicate_of_order_number"] == order_a_number

        detail_b_before = await client.get(
            f"/api/v1/admin/orders/{order_b_id}",
            cookies=admin_cookies,
        )
        assert detail_b_before.status_code == 200
        assert detail_b_before.json()["duplicate_of_order_number"] == order_a_number

        # Admin merges Order B into A -> B cancelled, hold released, both linked + timeline + audit.
        merge_resp = await client.post(
            f"/api/v1/admin/orders/{order_b_id}/duplicate/merge",
            headers={CSRF_HEADER_NAME: admin_csrf},
            cookies=admin_cookies,
            json={"note": "Accidental repeat checkout"},
        )
        assert merge_resp.status_code == 200, merge_resp.text
        merged_b = merge_resp.json()
        assert merged_b["status"] == "Cancelled"
        assert merged_b["duplicate_of_order_number"] == order_a_number
        assert any(
            order_a_number in (ev.get("detail") or "")
            for ev in merged_b["timeline"]
        )

        await db_session.refresh(hold_b)
        assert hold_b.released_at is not None

        detail_a_after = await client.get(
            f"/api/v1/admin/orders/{order_a_id}",
            cookies=admin_cookies,
        )
        assert detail_a_after.status_code == 200
        a_body = detail_a_after.json()
        assert any(
            dup["id"] == order_b_id and dup["order_number"] == order_b_number
            for dup in a_body["linked_duplicates"]
        )
        assert any(
            order_b_number in (n.get("note") or "")
            for n in a_body["notes"]
        )

        merge_audit = await db_session.scalar(
            select(AuditLog).where(
                AuditLog.action == "order.duplicate_merged",
                AuditLog.entity == f"order:{order_b_id}",
            )
        )
        assert merge_audit is not None

        # Verify stock restoration when Confirmed duplicate order is cancelled via duplicate action.
        res_c = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "m2-dup-order-c"},
            json=_checkout_payload(
                variant_id=variant_id,
                phone=phone,
                name="Repeat Buyer",
                qty=1,
                duplicate_override=True,
            ),
        )
        assert res_c.status_code == 201, res_c.text
        order_c = await db_session.scalar(
            select(Order).where(Order.order_number == str(res_c.json()["order_number"]))
        )
        assert order_c is not None
        order_c_id = order_c.id

        # Simulate Steadfast temporarily unavailable so Order C stays Confirmed (stock 2 -> 1).
        fake_courier.set_error(
            IntegrationError("Temporary courier outage", status_code=503, code="integration_error")
        )
        confirm_c = await client.post(
            f"/api/v1/admin/orders/{order_c_id}/status",
            headers={CSRF_HEADER_NAME: admin_csrf},
            cookies=admin_cookies,
            json={"status": "Confirmed"},
        )
        assert confirm_c.status_code == 200
        assert confirm_c.json()["status"] == "Confirmed"
        await db_session.refresh(variant)
        assert variant.stock == 1

        cancel_c = await client.post(
            f"/api/v1/admin/orders/{order_c_id}/duplicate/cancel",
            headers={CSRF_HEADER_NAME: admin_csrf},
            cookies=admin_cookies,
            json={"note": "Cancel confirmed duplicate"},
        )
        assert cancel_c.status_code == 200
        assert cancel_c.json()["status"] == "Cancelled"
        await db_session.refresh(variant)
        assert variant.stock == 2

        restore_rows = list(
            (
                await db_session.scalars(
                    select(StockLedger).where(
                        StockLedger.order_id == order_c_id,
                        StockLedger.reason == "order_cancel_restore",
                    )
                )
            ).all()
        )
        assert len(restore_rows) == 1
        assert restore_rows[0].delta == 1


# ---------------------------------------------------------------------------
# 5. Tracking Anti-Enumeration & Public Rate Limits / Honeypot
# ---------------------------------------------------------------------------


async def test_m2_tracking_anti_enumeration_and_public_rate_limits(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Neutral 404 on track mismatches/Fake, 429 on track limit, and 422 on incomplete honeypot."""
    for order_number, phone, status in (
        ("AT-M2REAL1", "01766112233", "Confirmed"),
        ("AT-M2FAKE1", "01766445566", "Fake"),
    ):
        profile = CustomerProfile(phone=phone, name="Track Test", opt_in=False)
        db_session.add(profile)
        await db_session.flush()
        order = Order(
            order_number=order_number,
            status=status,
            customer_profile_id=profile.id,
            name="Track Test",
            phone=phone,
            district="Dhaka",
            thana="Mirpur",
            address="House 1, Road 1",
            offers_opt_in=False,
            subtotal=Decimal("1000.00"),
            discount=Decimal("0.00"),
            delivery_charge=Decimal("60.00"),
            delivery_reason="zone_rate",
            total=Decimal("1060.00"),
            payment_method="cod",
        )
        db_session.add(order)
        await db_session.flush()
        db_session.add(
            OrderStatusHistory(
                order_id=order.id,
                from_status=None,
                to_status=status,
                note="Seeded",
            )
        )
    await db_session.commit()

    # 1. Wrong order number, wrong phone, invalid phone, and Fake order all return identical 404.
    anti_enum_cases = [
        {"order_number": "AT-NOPE9999", "phone": "01766112233"},
        {"order_number": "AT-M2REAL1", "phone": "01799998888"},
        {"order_number": "AT-M2REAL1", "phone": "12345"},
        {"order_number": "AT-M2FAKE1", "phone": "01766445566"},
    ]
    details: set[str] = set()
    for params in anti_enum_cases:
        resp = await client.get("/api/v1/orders/track", params=params)
        assert resp.status_code == 404
        body = resp.json()
        assert body["code"] == "not_found"
        assert body["detail"] == TRACK_ORDER_NOT_FOUND_MESSAGE
        details.add(str(body["detail"]))
    assert len(details) == 1

    # 2. Exceeding TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS returns 429.
    remaining_before_limit = TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS - len(anti_enum_cases)
    for _ in range(remaining_before_limit):
        resp = await client.get(
            "/api/v1/orders/track",
            params={"order_number": "AT-NOPE9999", "phone": "01700000000"},
        )
        assert resp.status_code == 404

    blocked = await client.get(
        "/api/v1/orders/track",
        params={"order_number": "AT-NOPE9999", "phone": "01700000000"},
    )
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "rate_limit_exceeded"

    # 3. Honeypot on /api/v1/incomplete-orders returns 422 without creating any DB row.
    honeypot_res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "m2-honeypot-sess",
            "phone": "01777889900",
            "name": "Spam Bot",
            "website": "https://bot.invalid",
            "cart": [],
        },
    )
    assert honeypot_res.status_code == 422
    assert (await db_session.scalar(select(func.count(IncompleteOrder.id)))) == 0
