"""Tests for T18: value rules, call confirmation logs, unified timeline, and auto-confirm."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN
from models.admin import AdminUser
from models.audit_log import AuditLog
from models.base import utc_now
from models.call_log import CallLog
from models.category import Category
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from models.order_note import OrderNote
from models.product import Product
from models.product_variant import ProductVariant
from repositories import order_repository
from services.settings_service import invalidate_settings_cache
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _make_product(
    db: AsyncSession,
    *,
    slug: str,
    stock: int = 10,
    price: str = "500.00",
) -> tuple[Product, ProductVariant]:
    category = Category(name=f"{slug} Category", slug=f"{slug}-cat", is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name=f"{slug} Product",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        specs={"color": "Black"},
        delivery_charge=Decimal("0.00"),
        always_charge_delivery=False,
        free_delivery=True,
        is_active=True,
    )
    db.add(product)
    await db.flush()
    variant = ProductVariant(
        product_id=product.id,
        sku=f"SKU-{slug}",
        options={"color": "Black"},
        price=Decimal(price),
        stock=stock,
        track_stock=True,
        low_stock_alert=3,
        is_active=True,
    )
    db.add(variant)
    await db.flush()
    return product, variant


async def _create_order(
    db: AsyncSession,
    *,
    variant: ProductVariant,
    phone: str | None = None,
    status: str = "Pending",
    qty: int = 1,
    price: str = "500.00",
    created_at_offset_minutes: int = 0,
) -> Order:
    resolved_phone = phone or f"018{uuid.uuid4().int % 100000000:08d}"
    unit_price = Decimal(price)
    subtotal = (unit_price * qty).quantize(Decimal("0.01"))
    profile = await order_repository.upsert_customer_profile(
        db,
        phone=resolved_phone,
        name="Test Customer",
        opt_in=False,
    )
    created_at = utc_now() + timedelta(minutes=created_at_offset_minutes)
    order = Order(
        order_number=f"AT-{uuid.uuid4().hex[:8].upper()}",
        status=status,
        customer_profile_id=profile.id,
        name="Test Customer",
        phone=resolved_phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="House 10, Road 5, Dhanmondi",
        subtotal=subtotal,
        discount=Decimal("0.00"),
        delivery_charge=Decimal("0.00"),
        delivery_reason="free",
        total=subtotal,
        payment_method="cod",
        created_at=created_at,
        updated_at=created_at,
    )
    await order_repository.create_order(db, order)
    await order_repository.create_order_item(
        db,
        OrderItem(
            order_id=order.id,
            variant_id=variant.id,
            name=f"Product {variant.sku}",
            sku=variant.sku,
            attributes=dict(variant.options),
            price=unit_price,
            qty=qty,
        ),
    )
    await order_repository.create_status_history(
        db,
        OrderStatusHistory(
            order_id=order.id,
            from_status=None,
            to_status=status,
            admin_id=None,
            note="Order placed.",
            created_at=created_at,
        ),
    )
    await db.commit()
    return order


async def _login_admin(
    client: AsyncClient,
    db: AsyncSession,
    *,
    role: str,
    suffix: str,
) -> tuple[AdminUser, dict[str, str]]:
    email = f"t18-{role}-{suffix}@aethertech.local"
    admin = await make_admin(
        db,
        name=f"T18 {role}",
        email=email,
        password="AdminPass123!",
        role=role,
    )
    response = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": "AdminPass123!"},
    )
    assert response.status_code == 200, response.text
    return admin, {"X-CSRF-Token": str(response.json()["csrf_token"])}


async def _login_actor(
    client: AsyncClient,
    db: AsyncSession,
    *,
    actor_kind: str,
    suffix: str,
) -> dict[str, str]:
    safe_suffix = suffix.replace("_", "-")
    if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        _, headers = await _login_admin(client, db, role=actor_kind, suffix=safe_suffix)
        return headers
    if actor_kind == "customer":
        phone = f"017{uuid.uuid4().int % 100000000:08d}"
        await make_customer(
            db,
            phone=phone,
            email=f"t18-cust-{safe_suffix}@example.com",
            password="CustPassword123!",
        )
        res = await client.post(
            "/api/v1/auth/login",
            json={"identifier": phone, "password": "CustPassword123!"},
        )
        assert res.status_code == 200
        return {"X-CSRF-Token": str(res.json()["csrf_token"])}
    csrf = await client.get("/api/v1/admin/auth/csrf")
    return {"X-CSRF-Token": str(csrf.json()["csrf_token"])}


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 201),
        (ROLE_ADMIN, 201),
        (ROLE_OPERATOR, 201),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_call_log_endpoint_rbac_5_actors(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    _, variant = await _make_product(db_session, slug=f"t18-rbac-{actor_kind}", stock=10)
    order = await _create_order(db_session, variant=variant, price="12000.00")
    headers = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        suffix=f"call-log-{actor_kind}",
    )

    res = await client.post(
        f"/api/v1/admin/orders/{order.id}/call-logs",
        headers=headers,
        json={"outcome": "confirmed", "note": "Customer confirmed address."},
    )
    assert res.status_code == expected_status, res.text
    if expected_status == 201:
        body = res.json()
        assert body["order_id"] == order.id
        assert body["outcome"] == "confirmed"
        assert body["note"] == "Customer confirmed address."


async def test_call_log_requires_csrf(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, variant = await _make_product(db_session, slug="t18-csrf", stock=10)
    order = await _create_order(db_session, variant=variant, price="12000.00")
    await _login_admin(client, db_session, role=ROLE_OPERATOR, suffix="csrf-check")

    res = await client.post(
        f"/api/v1/admin/orders/{order.id}/call-logs",
        json={"outcome": "no_answer"},
    )
    assert res.status_code == 403


async def test_medium_value_order_requires_call_log_then_operator_can_confirm(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    operator, op_headers = await _login_admin(
        client, db_session, role=ROLE_OPERATOR, suffix="med-val"
    )
    operator_id = operator.id
    _, variant = await _make_product(db_session, slug="t18-med-val", stock=10, price="15000.00")
    order = await _create_order(db_session, variant=variant, price="15000.00")
    order_id = order.id

    detail_before = await client.get(f"/api/v1/admin/orders/{order_id}")
    assert detail_before.status_code == 200
    body_before = detail_before.json()
    assert body_before["confirm_requires_call_log"] is True
    assert body_before["confirm_blocked_reason"] is not None

    blocked = await client.post(
        f"/api/v1/admin/orders/{order_id}/status",
        headers=op_headers,
        json={"status": "Confirmed"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "call_log_required"

    call_res = await client.post(
        f"/api/v1/admin/orders/{order_id}/call-logs",
        headers=op_headers,
        json={"outcome": "confirmed", "note": "Spoke with buyer, confirmed COD."},
    )
    assert call_res.status_code == 201, call_res.text

    detail_after_call = await client.get(f"/api/v1/admin/orders/{order_id}")
    assert detail_after_call.status_code == 200
    assert detail_after_call.json()["confirm_requires_call_log"] is False
    assert detail_after_call.json()["confirm_blocked_reason"] is None
    assert len(detail_after_call.json()["call_logs"]) == 1

    confirmed = await client.post(
        f"/api/v1/admin/orders/{order_id}/status",
        headers=op_headers,
        json={"status": "Confirmed"},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "Confirmed"

    call_audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.action == "order.call_logged",
            AuditLog.entity == f"order:{order_id}",
            AuditLog.actor_id == operator_id,
        )
    )
    assert call_audit is not None

    confirm_audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.action == "order.high_value_confirm",
            AuditLog.entity == f"order:{order_id}",
            AuditLog.actor_id == operator_id,
        )
    )
    assert confirm_audit is not None
    assert confirm_audit.after is not None
    assert confirm_audit.after["order_total"] == "15000.00"
    assert "approved_at" in confirm_audit.after


async def test_trusted_customer_skips_call_log_gate_for_medium_value(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, op_headers = await _login_admin(client, db_session, role=ROLE_OPERATOR, suffix="trusted")
    _, variant = await _make_product(db_session, slug="t18-trusted", stock=10, price="12000.00")
    trusted_phone = "01855551234"

    # Two prior Delivered orders make this customer Trusted.
    await _create_order(
        db_session, variant=variant, phone=trusted_phone, status="Delivered", price="2000.00"
    )
    await _create_order(
        db_session, variant=variant, phone=trusted_phone, status="Delivered", price="2500.00"
    )
    order = await _create_order(
        db_session, variant=variant, phone=trusted_phone, status="Pending", price="12000.00"
    )

    detail = await client.get(f"/api/v1/admin/orders/{order.id}")
    assert detail.status_code == 200
    assert detail.json()["confirm_requires_call_log"] is False
    assert detail.json()["confirm_blocked_reason"] is None

    confirmed = await client.post(
        f"/api/v1/admin/orders/{order.id}/status",
        headers=op_headers,
        json={"status": "Confirmed"},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "Confirmed"


async def test_high_value_30k_blocks_operator_even_with_call_log_and_allows_admin(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, op_headers = await _login_admin(client, db_session, role=ROLE_OPERATOR, suffix="hv-op")
    _, variant = await _make_product(db_session, slug="t18-hv-30k", stock=10, price="35000.00")
    order = await _create_order(db_session, variant=variant, price="35000.00")
    order_id = order.id

    # Operator logs a call, still blocked from confirming >= 30,000.
    call_res = await client.post(
        f"/api/v1/admin/orders/{order_id}/call-logs",
        headers=op_headers,
        json={"outcome": "confirmed", "note": "Verified by operator."},
    )
    assert call_res.status_code == 201

    op_detail = await client.get(f"/api/v1/admin/orders/{order_id}")
    assert op_detail.status_code == 200
    assert "Confirmed" not in op_detail.json()["allowed_transitions"]
    assert op_detail.json()["confirm_blocked_reason"] is not None

    op_confirm = await client.post(
        f"/api/v1/admin/orders/{order_id}/status",
        headers=op_headers,
        json={"status": "Confirmed"},
    )
    assert op_confirm.status_code == 403

    # Admin confirms the same >= 30,000 order (call log already exists) and writes audit log.
    admin, admin_headers = await _login_admin(
        client, db_session, role=ROLE_ADMIN, suffix="hv-admin"
    )
    admin_id = admin.id
    admin_confirm = await client.post(
        f"/api/v1/admin/orders/{order_id}/status",
        headers=admin_headers,
        json={"status": "Confirmed"},
    )
    assert admin_confirm.status_code == 200, admin_confirm.text
    assert admin_confirm.json()["status"] == "Confirmed"

    audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.action == "order.high_value_confirm",
            AuditLog.entity == f"order:{order_id}",
            AuditLog.actor_id == admin_id,
        )
    )
    assert audit is not None
    assert audit.after is not None
    assert audit.after["order_total"] == "35000.00"
    assert "approved_at" in audit.after


async def test_unified_timeline_merges_status_notes_and_call_logs_chronologically(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin, _ = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="timeline")
    _, variant = await _make_product(db_session, slug="t18-timeline", stock=10, price="5000.00")
    order = await _create_order(
        db_session,
        variant=variant,
        price="5000.00",
        created_at_offset_minutes=-30,
    )

    t1 = utc_now() - timedelta(minutes=20)
    t2 = utc_now() - timedelta(minutes=10)
    t3 = utc_now() - timedelta(minutes=5)

    db_session.add(
        OrderNote(
            order_id=order.id,
            admin_id=admin.id,
            note="Customer requested evening delivery.",
            created_at=t1,
        )
    )
    db_session.add(
        CallLog(
            order_id=order.id,
            admin_id=admin.id,
            outcome="confirmed",
            note="Confirmed via phone.",
            called_at=t2,
            created_at=t2,
        )
    )
    db_session.add(
        OrderStatusHistory(
            order_id=order.id,
            from_status="Pending",
            to_status="Confirmed",
            admin_id=admin.id,
            note="Ready to pack.",
            created_at=t3,
        )
    )
    await db_session.commit()

    detail = await client.get(f"/api/v1/admin/orders/{order.id}")
    assert detail.status_code == 200, detail.text
    timeline = detail.json()["timeline"]
    assert [e["event_type"] for e in timeline] == [
        "status_change",
        "note",
        "call_log",
        "status_change",
    ]
    assert timeline[1]["detail"] == "Customer requested evening delivery."
    assert timeline[2]["outcome"] == "confirmed"
    assert timeline[2]["detail"] == "Confirmed via phone."
    assert timeline[3]["from_status"] == "Pending"
    assert timeline[3]["to_status"] == "Confirmed"


async def test_auto_confirm_low_risk_setting_and_checkout_behavior(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    invalidate_settings_cache()
    _, sa_headers = await _login_admin(
        client, db_session, role=ROLE_SUPER_ADMIN, suffix="autoconfirm"
    )

    # Toggle auto_confirm_low_risk ON via Super Admin settings endpoint.
    patch_on = await client.patch(
        "/api/v1/admin/settings",
        headers=sa_headers,
        json={"auto_confirm_low_risk": True},
    )
    assert patch_on.status_code == 200, patch_on.text
    assert patch_on.json()["auto_confirm_low_risk"] is True

    # 1. Low-band (< 10,000) order auto-confirms and deducts stock.
    _, low_variant = await _make_product(db_session, slug="t18-ac-low", stock=10, price="1500.00")
    await db_session.commit()
    low_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": f"ac-low-{uuid.uuid4().hex}"},
        json={
            "name": "Low Risk Buyer",
            "phone": "01866660001",
            "district": "Dhaka",
            "thana": "Mirpur",
            "address": "House 12, Road 3, Mirpur",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": low_variant.id, "quantity": 2}],
        },
    )
    assert low_res.status_code == 201, low_res.text
    assert low_res.json()["status"] == "Confirmed"
    remaining_stock = await db_session.scalar(
        select(ProductVariant.stock).where(ProductVariant.id == low_variant.id)
    )
    assert remaining_stock == 8

    # 2. >= 10,000 order stays Pending (never auto-confirmed).
    _, med_variant = await _make_product(db_session, slug="t18-ac-med", stock=10, price="12000.00")
    await db_session.commit()
    med_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": f"ac-med-{uuid.uuid4().hex}"},
        json={
            "name": "Medium Value Buyer",
            "phone": "01866660002",
            "district": "Dhaka",
            "thana": "Banani",
            "address": "House 4, Road 11, Banani",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": med_variant.id, "quantity": 1}],
        },
    )
    assert med_res.status_code == 201, med_res.text
    assert med_res.json()["status"] == "Pending"
    med_stock = await db_session.scalar(
        select(ProductVariant.stock).where(ProductVariant.id == med_variant.id)
    )
    assert med_stock == 10

    # 3. High-risk order (< 10,000, 2 prior Returned/Fake -> High band) stays Pending.
    _, high_variant = await _make_product(db_session, slug="t18-ac-high", stock=10, price="1000.00")
    risky_phone = "01866660003"
    await _create_order(
        db_session, variant=high_variant, phone=risky_phone, status="Returned", price="1000.00"
    )
    await _create_order(
        db_session, variant=high_variant, phone=risky_phone, status="Fake", price="1000.00"
    )
    high_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": f"ac-high-{uuid.uuid4().hex}"},
        json={
            "name": "High Risk Buyer",
            "phone": risky_phone,
            "district": "Dhaka",
            "thana": "Uttara",
            "address": "Sector 7, Uttara",
            "delivery_zone": "dhaka",
            "duplicate_override": True,
            "items": [{"variant_id": high_variant.id, "quantity": 1}],
        },
    )
    assert high_res.status_code == 201, high_res.text
    assert high_res.json()["status"] == "Pending"

    # 4. Toggle auto_confirm_low_risk OFF -> Low-band order stays Pending.
    patch_off = await client.patch(
        "/api/v1/admin/settings",
        headers=sa_headers,
        json={"auto_confirm_low_risk": False},
    )
    assert patch_off.status_code == 200
    assert patch_off.json()["auto_confirm_low_risk"] is False

    _, off_variant = await _make_product(db_session, slug="t18-ac-off", stock=10, price="1500.00")
    await db_session.commit()
    off_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": f"ac-off-{uuid.uuid4().hex}"},
        json={
            "name": "Normal Buyer",
            "phone": "01866660004",
            "district": "Dhaka",
            "thana": "Gulshan",
            "address": "House 9, Road 22, Gulshan",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": off_variant.id, "quantity": 1}],
        },
    )
    assert off_res.status_code == 201, off_res.text
    assert off_res.json()["status"] == "Pending"
