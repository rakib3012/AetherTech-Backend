"""Tests for T12 customer account: profile, addresses, logged-in orders, cancel request, RBAC."""

from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import CSRF_HEADER_NAME, ROLE_ADMIN
from models.category import Category
from models.order import Order
from models.order_note import OrderNote
from models.product import Product
from models.product_variant import ProductVariant
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _make_product(
    db: AsyncSession,
    *,
    slug: str,
    stock: int = 10,
    price: str = "1500.00",
) -> Product:
    category = Category(name=f"{slug} Cat", slug=f"{slug}-cat", is_active=True)
    db.add(category)
    await db.flush()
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
        variants=[
            ProductVariant(
                sku=f"SKU-{slug}",
                options={"color": "Black"},
                price=Decimal(price),
                stock=stock,
                track_stock=True,
                low_stock_alert=2,
                is_active=True,
            )
        ],
    )
    db.add(product)
    await db.flush()
    return product


async def _login_customer(
    client: AsyncClient,
    *,
    identifier: str,
    password: str = "StrongPass123!",
) -> str:
    res = await client.post(
        "/api/v1/auth/login",
        json={"identifier": identifier, "password": password},
    )
    assert res.status_code == 200
    return str(res.json()["csrf_token"])


async def _login_admin(
    client: AsyncClient,
    *,
    email: str,
    password: str = "AdminPass123!",
) -> str:
    res = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": password},
    )
    assert res.status_code == 200
    return str(res.json()["csrf_token"])


def _checkout_payload(variant_id: int, *, phone: str) -> dict[str, object]:
    return {
        "name": "Account Customer",
        "phone": phone,
        "district": "Dhaka",
        "thana": "Dhanmondi",
        "address": "House 10, Road 5",
        "delivery_zone": "dhaka",
        "items": [{"variant_id": variant_id, "quantity": 1}],
        "offers_opt_in": False,
    }


async def test_token_separation_between_customer_and_admin_routes(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_admin(db_session, email="sep-admin@aethertech.local", role=ROLE_ADMIN)
    await make_customer(db_session, phone="01722222221", email="sep-cust@example.com")

    # 1) Admin token must be rejected (401) on customer profile & /me/* endpoints,
    # even when accompanied by a valid customer CSRF token.
    await _login_admin(client, email="sep-admin@aethertech.local")
    cust_csrf_res = await client.get("/api/v1/auth/csrf")
    assert cust_csrf_res.status_code == 200
    cust_csrf_headers = {CSRF_HEADER_NAME: str(cust_csrf_res.json()["csrf_token"])}

    assert (await client.get("/api/v1/auth/me")).status_code == 401
    assert (
        await client.patch(
            "/api/v1/auth/me",
            headers=cust_csrf_headers,
            json={"name": "Nope", "email": None},
        )
    ).status_code == 401
    assert (await client.get("/api/v1/me/addresses")).status_code == 401
    assert (
        await client.post(
            "/api/v1/me/addresses",
            headers=cust_csrf_headers,
            json={"district": "Dhaka", "thana": "Mirpur", "address": "Block A"},
        )
    ).status_code == 401
    assert (
        await client.patch(
            "/api/v1/me/addresses/1",
            headers=cust_csrf_headers,
            json={"district": "Dhaka"},
        )
    ).status_code == 401
    assert (
        await client.delete(
            "/api/v1/me/addresses/1",
            headers=cust_csrf_headers,
        )
    ).status_code == 401
    assert (await client.get("/api/v1/me/orders")).status_code == 401
    assert (await client.get("/api/v1/me/orders/AT-12345678")).status_code == 401
    assert (
        await client.post(
            "/api/v1/me/orders/AT-12345678/cancel-request",
            headers=cust_csrf_headers,
            json={"reason": "test"},
        )
    ).status_code == 401

    # Clear admin cookies and log in as customer; admin routes must reject customer token.
    client.cookies.clear()
    await _login_customer(client, identifier="01722222221")
    assert (await client.get("/api/v1/admin/orders")).status_code == 401


async def test_customer_profile_update_csrf_and_email_conflict(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_customer(
        db_session, name="Alice One", phone="01733333331", email="alice@example.com"
    )
    await make_customer(
        db_session, name="Bob Two", phone="01733333332", email="bob@example.com"
    )

    csrf = await _login_customer(client, identifier="01733333331")

    # Missing CSRF rejected.
    no_csrf = await client.patch(
        "/api/v1/auth/me",
        json={"name": "Alice Updated", "email": "alice.new@example.com"},
    )
    assert no_csrf.status_code == 403

    # Phone field rejected (immutable, extra="forbid").
    phone_attempt = await client.patch(
        "/api/v1/auth/me",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Alice Updated", "phone": "01799999999"},
    )
    assert phone_attempt.status_code == 422

    # Duplicate email returns 409.
    conflict = await client.patch(
        "/api/v1/auth/me",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Alice Updated", "email": "BOB@EXAMPLE.COM"},
    )
    assert conflict.status_code == 409

    # Valid update succeeds and normalizes email to lowercase.
    updated = await client.patch(
        "/api/v1/auth/me",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Alice Updated", "email": "Alice.New@Example.COM"},
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["name"] == "Alice Updated"
    assert body["email"] == "alice.new@example.com"
    assert body["phone"] == "01733333331"


async def test_saved_addresses_crud_default_switching_and_ownership_isolation(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_customer(db_session, name="Cust A", phone="01744444441", email="custa@example.com")
    await make_customer(db_session, name="Cust B", phone="01744444442", email="custb@example.com")

    csrf_a = await _login_customer(client, identifier="01744444441")
    headers_a = {CSRF_HEADER_NAME: csrf_a}

    # CSRF required on create.
    assert (
        await client.post(
            "/api/v1/me/addresses",
            json={"district": "Dhaka", "thana": "Banani", "address": "Road 11"},
        )
    ).status_code == 403

    # First address automatically becomes default.
    r1 = await client.post(
        "/api/v1/me/addresses",
        headers=headers_a,
        json={"district": "Dhaka", "thana": "Banani", "address": "Road 11"},
    )
    assert r1.status_code == 201
    addr1 = r1.json()
    assert addr1["is_default"] is True

    # Second address with is_default=False does not unset first.
    r2 = await client.post(
        "/api/v1/me/addresses",
        headers=headers_a,
        json={
            "district": "Chattogram",
            "thana": "Agrabad",
            "address": "House 20",
            "is_default": False,
        },
    )
    assert r2.status_code == 201
    addr2 = r2.json()
    assert addr2["is_default"] is False

    # Switching second address to default clears default on first.
    switched = await client.patch(
        f"/api/v1/me/addresses/{addr2['id']}",
        headers=headers_a,
        json={"thana": "Nasirabad", "is_default": True},
    )
    assert switched.status_code == 200
    assert switched.json()["is_default"] is True
    assert switched.json()["thana"] == "Nasirabad"

    listed = await client.get("/api/v1/me/addresses")
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 2
    assert items[0]["id"] == addr2["id"]
    assert items[0]["is_default"] is True
    assert items[1]["id"] == addr1["id"]
    assert items[1]["is_default"] is False

    # Customer B cannot see, update, or delete Customer A's addresses.
    client.cookies.clear()
    csrf_b = await _login_customer(client, identifier="01744444442")
    headers_b = {CSRF_HEADER_NAME: csrf_b}

    assert (await client.get("/api/v1/me/addresses")).json() == []
    assert (
        await client.patch(
            f"/api/v1/me/addresses/{addr1['id']}",
            headers=headers_b,
            json={"address": "Hijacked"},
        )
    ).status_code == 404
    assert (
        await client.delete(
            f"/api/v1/me/addresses/{addr1['id']}",
            headers=headers_b,
        )
    ).status_code == 404

    # Customer A deletes default address -> remaining address is promoted to default.
    client.cookies.clear()
    csrf_a2 = await _login_customer(client, identifier="01744444441")
    deleted = await client.delete(
        f"/api/v1/me/addresses/{addr2['id']}",
        headers={CSRF_HEADER_NAME: csrf_a2},
    )
    assert deleted.status_code == 200

    remaining = (await client.get("/api/v1/me/addresses")).json()
    assert len(remaining) == 1
    assert remaining[0]["id"] == addr1["id"]
    assert remaining[0]["is_default"] is True


async def test_logged_in_orders_isolation_and_never_links_guest_orders(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cust_a = await make_customer(
        db_session, name="Order Cust A", phone="01755555551", email="ordera@example.com"
    )
    await make_customer(
        db_session, name="Order Cust B", phone="01755555552", email="orderb@example.com"
    )
    admin = await make_admin(db_session, email="order-note-admin@aethertech.local", role=ROLE_ADMIN)
    prod1 = await _make_product(db_session, slug="logged-in-item")
    prod2 = await _make_product(db_session, slug="guest-same-phone-item")
    await db_session.commit()

    # 1) Guest places order with Customer A's exact phone number -> user_id MUST stay None.
    guest_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "guest-same-phone-1"},
        json=_checkout_payload(prod2.variants[0].id, phone=cust_a.phone),
    )
    assert guest_res.status_code == 201
    guest_order_number = guest_res.json()["order_number"]

    guest_order = await db_session.scalar(
        select(Order).where(Order.order_number == guest_order_number)
    )
    assert guest_order is not None
    assert guest_order.user_id is None

    # 2) Customer A logs in and places an order -> user_id MUST be set to cust_a.id.
    await _login_customer(client, identifier=cust_a.phone)
    logged_in_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "logged-in-order-1"},
        json=_checkout_payload(prod1.variants[0].id, phone=cust_a.phone),
    )
    assert logged_in_res.status_code == 201
    own_order_number = logged_in_res.json()["order_number"]

    own_order = await db_session.scalar(
        select(Order).where(Order.order_number == own_order_number)
    )
    assert own_order is not None
    assert own_order.user_id == cust_a.id

    # Add an internal admin note to verify it never leaks to customer detail.
    db_session.add(
        OrderNote(
            order_id=own_order.id,
            admin_id=admin.id,
            note="Internal fraud check note - do not show customer",
        )
    )
    await db_session.commit()

    # 3) Customer A sees ONLY the logged-in order, NOT the guest order with the same phone.
    orders_list = await client.get("/api/v1/me/orders")
    assert orders_list.status_code == 200
    data = orders_list.json()
    assert data["total"] == 1
    assert [item["order_number"] for item in data["items"]] == [own_order_number]

    # Guest order detail is 404 for Customer A.
    assert (await client.get(f"/api/v1/me/orders/{guest_order_number}")).status_code == 404

    # Own order detail returns items, customer-safe timeline, and cancel flags.
    detail_res = await client.get(f"/api/v1/me/orders/{own_order_number}")
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert detail["order_number"] == own_order_number
    assert detail["can_request_cancel"] is True
    assert detail["cancel_requested"] is False
    assert len(detail["items"]) == 1
    assert "Internal fraud check note" not in detail_res.text
    assert "notes" not in detail
    assert "ip" not in detail

    # 4) Customer B sees 0 orders and gets 404 on Customer A's order.
    client.cookies.clear()
    await _login_customer(client, identifier="01755555552")
    assert (await client.get("/api/v1/me/orders")).json()["total"] == 0
    assert (await client.get(f"/api/v1/me/orders/{own_order_number}")).status_code == 404


async def test_cancel_request_lifecycle_and_visibility_in_admin_timeline(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cust = await make_customer(
        db_session, name="Cancel Cust", phone="01766666661", email="cancel@example.com"
    )
    await make_admin(db_session, email="cancel-admin@aethertech.local", role=ROLE_ADMIN)
    prod_pending = await _make_product(db_session, slug="cancel-pending-prod")
    prod_confirmed = await _make_product(db_session, slug="cancel-confirmed-prod")
    prod_shipped = await _make_product(db_session, slug="cancel-shipped-prod")
    await db_session.commit()

    csrf = await _login_customer(client, identifier=cust.phone)
    headers = {CSRF_HEADER_NAME: csrf}

    # Place 3 logged-in orders.
    r_pending = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "cancel-ord-1"},
        json=_checkout_payload(prod_pending.variants[0].id, phone=cust.phone),
    )
    r_confirmed = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "cancel-ord-2"},
        json=_checkout_payload(prod_confirmed.variants[0].id, phone=cust.phone),
    )
    r_shipped = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "cancel-ord-3"},
        json=_checkout_payload(prod_shipped.variants[0].id, phone=cust.phone),
    )
    assert r_pending.status_code == 201
    assert r_confirmed.status_code == 201
    assert r_shipped.status_code == 201

    pending_num = r_pending.json()["order_number"]
    confirmed_num = r_confirmed.json()["order_number"]
    shipped_num = r_shipped.json()["order_number"]

    # Move statuses directly for Confirmed and Shipped test cases.
    pending_order = await db_session.scalar(select(Order).where(Order.order_number == pending_num))
    confirmed_order = await db_session.scalar(
        select(Order).where(Order.order_number == confirmed_num)
    )
    shipped_order = await db_session.scalar(select(Order).where(Order.order_number == shipped_num))
    assert pending_order is not None
    assert confirmed_order is not None
    assert shipped_order is not None
    pending_order_id = pending_order.id
    shipped_order_id = shipped_order.id
    confirmed_order.status = "Confirmed"
    shipped_order.status = "Shipped"
    await db_session.commit()

    # 1) Cancel request succeeds on Pending without mutating order.status.
    cancel_pending = await client.post(
        f"/api/v1/me/orders/{pending_num}/cancel-request",
        headers=headers,
        json={"reason": "Ordered wrong color"},
    )
    assert cancel_pending.status_code == 200
    assert cancel_pending.json()["status"] == "Pending"
    assert cancel_pending.json()["cancel_requested"] is True

    # Duplicate cancel request returns 409.
    dup = await client.post(
        f"/api/v1/me/orders/{pending_num}/cancel-request",
        headers=headers,
        json={"reason": "Second try"},
    )
    assert dup.status_code == 409

    # Customer detail reflects cancel_requested=True and can_request_cancel=False.
    detail = (await client.get(f"/api/v1/me/orders/{pending_num}")).json()
    assert detail["status"] == "Pending"
    assert detail["cancel_requested"] is True
    assert detail["can_request_cancel"] is False

    # 2) Cancel request succeeds on Confirmed without mutating order.status.
    cancel_confirmed = await client.post(
        f"/api/v1/me/orders/{confirmed_num}/cancel-request",
        headers=headers,
        json={"reason": "Need to change delivery date"},
    )
    assert cancel_confirmed.status_code == 200
    assert cancel_confirmed.json()["status"] == "Confirmed"

    # 3) Cancel request rejected (422) on Shipped, Delivered, Cancelled.
    for blocked_status in ("Shipped", "Delivered", "Cancelled"):
        order_to_block = await db_session.get(Order, shipped_order_id)
        assert order_to_block is not None
        order_to_block.status = blocked_status
        await db_session.commit()
        blocked = await client.post(
            f"/api/v1/me/orders/{shipped_num}/cancel-request",
            headers=headers,
            json={"reason": "Too late"},
        )
        assert blocked.status_code == 422

    # 4) Cancel request appears in Admin Orders list and detail (`GET /api/v1/admin/orders`).
    client.cookies.clear()
    await _login_admin(client, email="cancel-admin@aethertech.local")

    admin_list = await client.get("/api/v1/admin/orders")
    assert admin_list.status_code == 200
    list_by_id = {item["id"]: item for item in admin_list.json()["items"]}
    assert list_by_id[pending_order_id]["cancel_requested"] is True
    assert list_by_id[shipped_order_id]["cancel_requested"] is False

    admin_detail = await client.get(f"/api/v1/admin/orders/{pending_order_id}")
    assert admin_detail.status_code == 200
    admin_detail_body = admin_detail.json()
    assert admin_detail_body["cancel_requested"] is True
    assert admin_detail_body["cancel_request_note"] is not None
    assert "Ordered wrong color" in admin_detail_body["cancel_request_note"]
    timeline = admin_detail_body["timeline"]
    assert any(
        entry["admin_id"] is None
        and entry["note"] == "Customer cancel request: Ordered wrong color"
        for entry in timeline
    )

    admin_shipped_detail = await client.get(f"/api/v1/admin/orders/{shipped_order_id}")
    assert admin_shipped_detail.status_code == 200
    assert admin_shipped_detail.json()["cancel_requested"] is False
    assert admin_shipped_detail.json()["cancel_request_note"] is None
