"""T25: Duplicate order merge and cancel quick action tests (behavior, stock, RBAC, CSRF, audit)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
from models.audit_log import AuditLog
from models.base import utc_now
from models.category import Category
from models.customer import CustomerProfile
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from models.product import Product
from models.product_variant import ProductVariant
from models.stock_ledger import StockLedger
from models.stock_reservation import StockReservation
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _login_admin(
    client: AsyncClient,
    *,
    email: str,
    password: str = "AdminPass123!",
) -> tuple[str, dict[str, str]]:
    response = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": password},
    )
    assert response.status_code == 200
    csrf_token = response.json()["csrf_token"]
    cookies = {
        ADMIN_AUTH_COOKIE: response.cookies[ADMIN_AUTH_COOKIE],
        ADMIN_CSRF_COOKIE: response.cookies[ADMIN_CSRF_COOKIE],
    }
    return csrf_token, cookies


async def _login_customer(
    client: AsyncClient,
    *,
    phone: str = "01711111111",
    password: str = "StrongPass123!",
) -> tuple[str, dict[str, str]]:
    response = await client.post(
        "/api/v1/auth/login",
        json={"identifier": phone, "password": password},
    )
    assert response.status_code == 200
    csrf_token = response.json()["csrf_token"]
    cookies = {
        CUSTOMER_AUTH_COOKIE: response.cookies[CUSTOMER_AUTH_COOKIE],
        CUSTOMER_CSRF_COOKIE: response.cookies[CUSTOMER_CSRF_COOKIE],
    }
    return csrf_token, cookies


async def _seed_catalog(
    db: AsyncSession,
    *,
    stock: int = 10,
    track_stock: bool = True,
    sku: str = "AT-T25-001",
    slug_suffix: str = "1",
) -> tuple[Product, ProductVariant]:
    category = Category(
        name=f"Audio {slug_suffix}",
        slug=f"audio-{slug_suffix}",
        is_active=True,
    )
    db.add(category)
    await db.flush()

    product = Product(
        name=f"Aether Buds {slug_suffix}",
        slug=f"aether-buds-{slug_suffix}",
        category_id=category.id,
        price=Decimal("2500.00"),
        is_active=True,
        always_reserve=True,
    )
    db.add(product)
    await db.flush()

    variant = ProductVariant(
        product_id=product.id,
        sku=sku,
        price=Decimal("2500.00"),
        stock=stock,
        track_stock=track_stock,
        low_stock_alert=3,
        is_active=True,
    )
    db.add(variant)
    await db.flush()
    return product, variant


async def _seed_order(
    db: AsyncSession,
    *,
    order_number: str,
    variant: ProductVariant,
    product_id: int,
    phone: str = "01712345678",
    status: str = "Pending",
    qty: int = 2,
    duplicate_of_id: int | None = None,
    with_soft_lock: bool = False,
    with_confirm_deduction: bool = False,
    admin_id: int | None = None,
) -> Order:
    profile = await db.scalar(select(CustomerProfile).where(CustomerProfile.phone == phone))
    if profile is None:
        profile = CustomerProfile(phone=phone, name="Rahim Uddin", opt_in=False)
        db.add(profile)
        await db.flush()

    subtotal = (variant.price * qty).quantize(Decimal("0.01"))
    delivery_charge = Decimal("60.00")
    total = (subtotal + delivery_charge).quantize(Decimal("0.01"))
    order = Order(
        order_number=order_number,
        status=status,
        customer_profile_id=profile.id,
        name="Rahim Uddin",
        phone=phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="House 12, Road 4",
        subtotal=subtotal,
        discount=Decimal("0.00"),
        delivery_charge=delivery_charge,
        delivery_reason="zone_rate",
        total=total,
        payment_method="cod",
        duplicate_of_id=duplicate_of_id,
    )
    db.add(order)
    await db.flush()

    db.add(
        OrderItem(
            order_id=order.id,
            variant_id=variant.id,
            name="Aether Buds",
            sku=variant.sku,
            attributes={"color": "black"},
            price=variant.price,
            qty=qty,
        )
    )
    db.add(
        OrderStatusHistory(
            order_id=order.id,
            from_status=None,
            to_status=status,
            admin_id=admin_id,
            note="Initial seed",
        )
    )

    if with_soft_lock:
        db.add(
            StockReservation(
                variant_id=variant.id,
                product_id=product_id,
                order_id=order.id,
                phone=phone,
                qty=qty,
                expires_at=utc_now() + timedelta(hours=2),
                released_at=None,
            )
        )

    if with_confirm_deduction and variant.track_stock:
        variant.stock -= qty
        db.add(
            StockLedger(
                variant_id=variant.id,
                delta=-qty,
                reason="order_confirm",
                order_id=order.id,
                admin_id=admin_id,
                stock_after=variant.stock,
            )
        )

    await db.commit()
    await db.refresh(order)
    return order


async def test_merge_duplicate_links_both_orders_releases_soft_lock_and_audits(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin = await make_admin(db_session, email="admin-merge@aethertech.local", role=ROLE_ADMIN)
    product, variant = await _seed_catalog(db_session, stock=8, sku="AT-T25-M1")

    original = await _seed_order(
        db_session,
        order_number="AT-250101",
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=1,
    )
    duplicate = await _seed_order(
        db_session,
        order_number="AT-250102",
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=2,
        duplicate_of_id=original.id,
        with_soft_lock=True,
    )

    csrf, cookies = await _login_admin(client, email=admin.email)
    resp = await client.post(
        f"/api/v1/admin/orders/{duplicate.id}/duplicate/merge",
        json={"note": "Customer confirmed single order only"},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert resp.status_code == 200
    dup_detail = resp.json()
    assert dup_detail["status"] == "Cancelled"
    assert dup_detail["duplicate_of_id"] == original.id
    assert dup_detail["duplicate_of_order_number"] == original.order_number
    assert any(
        original.order_number in (n["note"] or "")
        for n in dup_detail["notes"]
    )
    assert any(
        ev["event_type"] == "status_change"
        and ev["to_status"] == "Cancelled"
        and original.order_number in (ev["detail"] or "")
        for ev in dup_detail["timeline"]
    )

    # Original order shows linked duplicate, keeps its own status/total, and has a merge note
    orig_resp = await client.get(
        f"/api/v1/admin/orders/{original.id}",
        cookies=cookies,
    )
    assert orig_resp.status_code == 200
    orig_detail = orig_resp.json()
    assert orig_detail["status"] == "Pending"
    assert Decimal(orig_detail["total"]) == original.total
    assert len(orig_detail["linked_duplicates"]) == 1
    assert orig_detail["linked_duplicates"][0]["id"] == duplicate.id
    assert orig_detail["linked_duplicates"][0]["order_number"] == duplicate.order_number
    assert orig_detail["linked_duplicates"][0]["status"] == "Cancelled"
    assert any(
        duplicate.order_number in (n["note"] or "")
        for n in orig_detail["notes"]
    )

    # Soft lock released and physical stock unchanged (order was never confirmed)
    reservation = await db_session.scalar(
        select(StockReservation).where(StockReservation.order_id == duplicate.id)
    )
    assert reservation is not None
    assert reservation.released_at is not None

    await db_session.refresh(variant)
    assert variant.stock == 8

    # Audit log recorded
    audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.action == "order.duplicate_merged",
            AuditLog.entity == f"order:{duplicate.id}",
        )
    )
    assert audit is not None
    assert audit.after is not None
    assert audit.after["duplicate_of_id"] == original.id
    assert audit.after["target_order_number"] == original.order_number
    assert audit.after["status"] == "Cancelled"


async def test_merge_confirmed_duplicate_restores_stock_once_and_allows_explicit_target(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin = await make_admin(db_session, email="admin-merge2@aethertech.local", role=ROLE_ADMIN)
    product, variant = await _seed_catalog(db_session, stock=10, sku="AT-T25-M2")

    original = await _seed_order(
        db_session,
        order_number="AT-250201",
        variant=variant,
        product_id=product.id,
        status="Confirmed",
        qty=1,
        with_confirm_deduction=True,
        admin_id=admin.id,
    )
    # Not initially linked via duplicate_of_id; staff passes explicit target_order_id
    duplicate = await _seed_order(
        db_session,
        order_number="AT-250202",
        variant=variant,
        product_id=product.id,
        status="Confirmed",
        qty=3,
        duplicate_of_id=None,
        with_confirm_deduction=True,
        admin_id=admin.id,
    )
    await db_session.refresh(variant)
    assert variant.stock == 6  # 10 - 1 - 3

    csrf, cookies = await _login_admin(client, email=admin.email)
    resp = await client.post(
        f"/api/v1/admin/orders/{duplicate.id}/duplicate/merge",
        json={"target_order_id": original.id, "note": "Manual merge"},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "Cancelled"
    assert resp.json()["duplicate_of_id"] == original.id

    await db_session.refresh(variant)
    assert variant.stock == 9  # restored 3 units

    restore_rows = (
        await db_session.scalars(
            select(StockLedger).where(
                StockLedger.order_id == duplicate.id,
                StockLedger.reason == "order_cancel_restore",
            )
        )
    ).all()
    assert len(restore_rows) == 1
    assert restore_rows[0].delta == 3

    # Attempting to merge again is rejected with 409 and never double-restores
    second = await client.post(
        f"/api/v1/admin/orders/{duplicate.id}/duplicate/merge",
        json={"target_order_id": original.id},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert second.status_code == 409
    await db_session.refresh(variant)
    assert variant.stock == 9


async def test_merge_rejects_self_missing_target_and_non_cancellable_statuses(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin = await make_admin(db_session, email="admin-merge3@aethertech.local", role=ROLE_ADMIN)
    product, variant = await _seed_catalog(db_session, stock=20, sku="AT-T25-M3")

    original = await _seed_order(
        db_session,
        order_number="AT-250301",
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=1,
    )
    unlinked = await _seed_order(
        db_session,
        order_number="AT-250302",
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=1,
        duplicate_of_id=None,
    )
    original_id = original.id
    unlinked_id = unlinked.id
    product_id = product.id

    csrf, cookies = await _login_admin(client, email=admin.email)

    # Missing target
    r_missing = await client.post(
        f"/api/v1/admin/orders/{unlinked_id}/duplicate/merge",
        json={},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert r_missing.status_code == 422

    # Self-merge
    r_self = await client.post(
        f"/api/v1/admin/orders/{unlinked_id}/duplicate/merge",
        json={"target_order_id": unlinked_id},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert r_self.status_code == 422

    # Non-existent target
    r_not_found = await client.post(
        f"/api/v1/admin/orders/{unlinked_id}/duplicate/merge",
        json={"target_order_id": 999999},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert r_not_found.status_code == 404

    # Non-cancellable statuses must return 409 Conflict
    for idx, bad_status in enumerate(
        ("Sent to courier", "Shipped", "Delivered", "Returned", "Cancelled", "Fake"),
        start=1,
    ):
        await db_session.refresh(variant)
        bad_order = await _seed_order(
            db_session,
            order_number=f"AT-25039{idx}",
            variant=variant,
            product_id=product_id,
            status=bad_status,
            qty=1,
            duplicate_of_id=original_id,
        )
        bad_order_id = bad_order.id
        r_bad = await client.post(
            f"/api/v1/admin/orders/{bad_order_id}/duplicate/merge",
            json={},
            headers={CSRF_HEADER_NAME: csrf},
            cookies=cookies,
        )
        assert r_bad.status_code == 409, (
            f"Expected 409 for status {bad_status}, got {r_bad.status_code}"
        )


async def test_cancel_duplicate_obeys_state_machine_stock_rules_and_audits(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin = await make_admin(db_session, email="admin-cancel@aethertech.local", role=ROLE_ADMIN)
    product, variant = await _seed_catalog(db_session, stock=10, sku="AT-T25-C1")

    original = await _seed_order(
        db_session,
        order_number="AT-250401",
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=1,
    )
    pending_dup = await _seed_order(
        db_session,
        order_number="AT-250402",
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=2,
        duplicate_of_id=original.id,
        with_soft_lock=True,
    )
    confirmed_dup = await _seed_order(
        db_session,
        order_number="AT-250403",
        variant=variant,
        product_id=product.id,
        status="Confirmed",
        qty=3,
        duplicate_of_id=original.id,
        with_confirm_deduction=True,
        admin_id=admin.id,
    )
    shipped_dup = await _seed_order(
        db_session,
        order_number="AT-250404",
        variant=variant,
        product_id=product.id,
        status="Shipped",
        qty=1,
        duplicate_of_id=original.id,
    )

    await db_session.refresh(variant)
    assert variant.stock == 7  # 10 - 3 from confirmed_dup

    original_id = original.id
    pending_dup_id = pending_dup.id
    confirmed_dup_id = confirmed_dup.id
    shipped_dup_id = shipped_dup.id

    csrf, cookies = await _login_admin(client, email=admin.email)

    # 1. Non-duplicate order rejected with 422
    r_non_dup = await client.post(
        f"/api/v1/admin/orders/{original_id}/duplicate/cancel",
        json={},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert r_non_dup.status_code == 422

    # 2. Pending duplicate: releases soft lock, does not alter physical stock, writes audit
    r_pending = await client.post(
        f"/api/v1/admin/orders/{pending_dup_id}/duplicate/cancel",
        json={"note": "Duplicate checkout"},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert r_pending.status_code == 200
    assert r_pending.json()["status"] == "Cancelled"
    res = await db_session.scalar(
        select(StockReservation).where(StockReservation.order_id == pending_dup_id)
    )
    assert res is not None and res.released_at is not None
    await db_session.refresh(variant)
    assert variant.stock == 7

    audit_pending = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.action == "order.duplicate_cancelled",
            AuditLog.entity == f"order:{pending_dup_id}",
        )
    )
    assert audit_pending is not None
    assert audit_pending.after is not None
    assert audit_pending.after["status"] == "Cancelled"

    # 3. Confirmed duplicate: restores stock once
    r_confirmed = await client.post(
        f"/api/v1/admin/orders/{confirmed_dup_id}/duplicate/cancel",
        json={"note": "Confirmed duplicate"},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert r_confirmed.status_code == 200
    assert r_confirmed.json()["status"] == "Cancelled"
    await db_session.refresh(variant)
    assert variant.stock == 10

    ledger_rows = (
        await db_session.scalars(
            select(StockLedger).where(
                StockLedger.order_id == confirmed_dup_id,
                StockLedger.reason == "order_cancel_restore",
            )
        )
    ).all()
    assert len(ledger_rows) == 1
    assert ledger_rows[0].delta == 3

    # 4. Shipped duplicate: rejected with 409
    r_shipped = await client.post(
        f"/api/v1/admin/orders/{shipped_dup_id}/duplicate/cancel",
        json={},
        headers={CSRF_HEADER_NAME: csrf},
        cookies=cookies,
    )
    assert r_shipped.status_code == 409


@pytest.mark.parametrize("endpoint_action", ["merge", "cancel"])
@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 200),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_duplicate_actions_rbac_matrix_and_csrf(
    client: AsyncClient,
    db_session: AsyncSession,
    endpoint_action: str,
    actor_kind: str,
    expected_status: int,
) -> None:
    product, variant = await _seed_catalog(
        db_session,
        stock=10,
        sku=f"AT-T25-RBAC-{endpoint_action}-{actor_kind}",
        slug_suffix=f"{endpoint_action}-{actor_kind}",
    )
    original = await _seed_order(
        db_session,
        order_number=f"AT-RB1-{endpoint_action[:2]}-{actor_kind[:2]}".upper(),
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=1,
    )
    duplicate = await _seed_order(
        db_session,
        order_number=f"AT-RB2-{endpoint_action[:2]}-{actor_kind[:2]}".upper(),
        variant=variant,
        product_id=product.id,
        status="Pending",
        qty=1,
        duplicate_of_id=original.id,
    )

    url = f"/api/v1/admin/orders/{duplicate.id}/duplicate/{endpoint_action}"
    headers: dict[str, str] = {}
    cookies: dict[str, str] = {}

    if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        admin = await make_admin(
            db_session,
            email=f"{actor_kind}-{endpoint_action}@aethertech.local",
            role=actor_kind,
        )
        csrf, cookies = await _login_admin(client, email=admin.email)

        # Verify CSRF is enforced before sending valid CSRF header
        no_csrf_resp = await client.post(url, json={}, cookies=cookies)
        assert no_csrf_resp.status_code == 403

        headers = {CSRF_HEADER_NAME: csrf}
    elif actor_kind == "customer":
        customer = await make_customer(
            db_session,
            phone="01755556666",
            email=f"cust-{endpoint_action}@example.com",
        )
        csrf, cookies = await _login_customer(client, phone=customer.phone)
        headers = {CSRF_HEADER_NAME: csrf}

    response = await client.post(url, json={}, headers=headers, cookies=cookies)
    assert response.status_code == expected_status
