"""Admin orders RBAC, state machine, value rules, stock, RMA, custom order tests (T11)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN
from models.admin import AdminUser
from models.audit_log import AuditLog
from models.category import Category
from models.customer import CustomerProfile
from models.order import Order
from models.order_history import OrderStatusHistory
from models.order_item import OrderItem
from models.order_return import OrderReturn
from models.product import Product
from models.product_variant import ProductVariant
from models.risk_assessment import RiskAssessment
from models.stock_ledger import StockLedger
from models.stock_reservation import StockReservation
from repositories import inventory_repository, order_repository
from tests.conftest import make_admin, make_customer
from utils.phone import normalize_bd_phone

pytestmark = pytest.mark.anyio


async def _make_product(
    db: AsyncSession,
    *,
    slug: str,
    stock: int = 10,
    price: str = "500.00",
    offer_price: str | None = None,
) -> tuple[Product, ProductVariant]:
    category = Category(name=f"{slug} Category", slug=f"{slug}-category", is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name=f"{slug} Product",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        offer_price=Decimal(offer_price) if offer_price is not None else None,
        specs={"color": "Black"},
        delivery_charge=Decimal("50.00"),
        always_charge_delivery=False,
        free_delivery=False,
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


async def _create_order_direct(
    db: AsyncSession,
    *,
    variant: ProductVariant,
    phone: str | None = None,
    status: str = "Pending",
    qty: int = 1,
    price: str = "500.00",
    delivery_charge: str = "0.00",
    reserve: bool = False,
) -> tuple[Order, OrderItem]:
    resolved_phone = phone or f"018{uuid.uuid4().int % 100000000:08d}"
    unit_price = Decimal(price)
    delivery = Decimal(delivery_charge)
    subtotal = unit_price * qty
    profile = await order_repository.upsert_customer_profile(
        db,
        phone=resolved_phone,
        name="Order Customer",
        opt_in=False,
    )
    order = Order(
        order_number=f"AT-{uuid.uuid4().hex[:8].upper()}",
        status=status,
        customer_profile_id=profile.id,
        name="Order Customer",
        phone=resolved_phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="House 1, Road 2",
        subtotal=subtotal,
        discount=Decimal("0.00"),
        delivery_charge=delivery,
        delivery_reason="zone_rate" if delivery > 0 else "free",
        total=subtotal + delivery,
        payment_method="cod",
    )
    await order_repository.create_order(db, order)
    item = await order_repository.create_order_item(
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
        ),
    )
    if reserve:
        await inventory_repository.create_stock_reservation(
            db,
            order_id=order.id,
            product_id=variant.product_id,
            variant_id=variant.id,
            phone=resolved_phone,
            qty=qty,
            expires_at=datetime_now() + timedelta(minutes=120),
        )
    await db.commit()
    return order, item


def datetime_now() -> Any:
    from models.base import utc_now

    return utc_now()


async def _variant_stock(db: AsyncSession, variant_id: int) -> int:
    value = await db.scalar(select(ProductVariant.stock).where(ProductVariant.id == variant_id))
    assert value is not None
    return int(value)


async def _refetch_order(db: AsyncSession, order_id: int) -> Order:
    order = await db.scalar(
        select(Order)
        .where(Order.id == order_id)
        .execution_options(populate_existing=True)
    )
    assert order is not None
    return order


async def _login_admin(
    client: AsyncClient,
    db: AsyncSession,
    *,
    role: str,
    suffix: str,
) -> tuple[AdminUser, dict[str, str]]:
    email = f"{role}-{suffix}@aethertech.local"
    admin = await make_admin(
        db,
        name=f"Test {role}",
        email=email,
        password="AdminPass123!",
        role=role,
    )
    response = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": "AdminPass123!"},
    )
    assert response.status_code == 200
    return admin, {"X-CSRF-Token": str(response.json()["csrf_token"])}


async def _login_actor(
    client: AsyncClient,
    db: AsyncSession,
    *,
    actor_kind: str,
    suffix: str,
) -> tuple[AdminUser | None, dict[str, str]]:
    safe_suffix = suffix.replace("_", "-")
    if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        return await _login_admin(client, db, role=actor_kind, suffix=safe_suffix)
    if actor_kind == "customer":
        phone = f"016{uuid.uuid4().int % 100000000:08d}"
        await make_customer(
            db,
            phone=phone,
            email=f"customer-{safe_suffix}@example.com",
            password="CustPassword123!",
        )
        response = await client.post(
            "/api/v1/auth/login",
            json={"identifier": phone, "password": "CustPassword123!"},
        )
        assert response.status_code == 200
        return None, {"X-CSRF-Token": str(response.json()["csrf_token"])}
    csrf_response = await client.get("/api/v1/admin/auth/csrf")
    return None, {"X-CSRF-Token": str(csrf_response.json()["csrf_token"])}


_ALLOWED_SUCCESS: dict[str, int] = {
    "list": 200,
    "detail": 200,
    "custom": 201,
    "edit": 200,
    "delete": 200,
    "status_hold": 200,
    "status_cancel": 200,
    "status_fake": 200,
    "dispatch": 200,
    "notes": 200,
    "returns": 201,
    "returns_patch": 200,
    "approve_restock": 200,
    "export": 200,
}


def _expected_status(actor_kind: str, endpoint: str) -> int:
    if actor_kind not in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        return 401
    if actor_kind == ROLE_SUPER_ADMIN:
        return _ALLOWED_SUCCESS[endpoint]
    if actor_kind == ROLE_ADMIN:
        return 403 if endpoint == "delete" else _ALLOWED_SUCCESS[endpoint]
    if endpoint in ("delete", "export", "approve_restock"):
        return 403
    return _ALLOWED_SUCCESS[endpoint]


@pytest.mark.parametrize(
    "actor_kind",
    [ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR, "customer", "anonymous"],
)
@pytest.mark.parametrize("endpoint", list(_ALLOWED_SUCCESS))
async def test_admin_orders_rbac_matrix(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    endpoint: str,
) -> None:
    safe_endpoint = endpoint.replace("_", "-")
    seed_admin = await make_admin(
        db_session,
        name="Seed Admin",
        email=f"seed-{safe_endpoint}-{actor_kind}@aethertech.local",
        password="AdminPass123!",
        role=ROLE_ADMIN,
    )
    _, variant = await _make_product(
        db_session,
        slug=f"rbac-{safe_endpoint}-{actor_kind}",
        stock=10,
    )
    await db_session.commit()
    order, item = await _create_order_direct(db_session, variant=variant, phone="01812345678")

    return_record: OrderReturn | None = None
    if endpoint in ("returns_patch", "approve_restock"):
        return_record = await order_repository.create_order_return(
            db_session,
            OrderReturn(
                order_id=order.id,
                order_item_id=item.id,
                reason="doa",
                note=None,
                outcome="pending",
                created_by=seed_admin.id,
            ),
        )
        await db_session.commit()
    if endpoint == "dispatch":
        order.status = "Confirmed"
        await db_session.commit()
    if endpoint == "approve_restock":
        order.status = "Returned"
        await inventory_repository.create_stock_ledger_entry(
            db_session,
            variant_id=variant.id,
            delta=-item.qty,
            reason="order_confirm",
            stock_after=9,
            order_id=order.id,
            admin_id=seed_admin.id,
        )
        await db_session.commit()

    _, headers = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        suffix=f"{safe_endpoint}-{actor_kind}",
    )
    base = "/api/v1/admin/orders"
    response = None
    if endpoint == "list":
        response = await client.get(base)
    elif endpoint == "detail":
        response = await client.get(f"{base}/{order.id}")
    elif endpoint == "export":
        response = await client.get(f"{base}/export")
    elif endpoint == "custom":
        response = await client.post(
            f"{base}/custom",
            headers=headers,
            json={
                "name": "Custom Customer",
                "phone": "01912345678",
                "district": "Dhaka",
                "thana": "Gulshan",
                "address": "House 9, Road 4",
                "delivery_zone": "dhaka",
                "items": [{"variant_id": variant.id, "quantity": 1}],
            },
        )
    elif endpoint == "edit":
        response = await client.patch(
            f"{base}/{order.id}",
            headers=headers,
            json={"address": "Updated delivery address"},
        )
    elif endpoint == "delete":
        response = await client.delete(f"{base}/{order.id}", headers=headers)
    elif endpoint == "status_hold":
        response = await client.post(
            f"{base}/{order.id}/status",
            headers=headers,
            json={"status": "Hold"},
        )
    elif endpoint == "status_cancel":
        response = await client.post(
            f"{base}/{order.id}/status",
            headers=headers,
            json={"status": "Cancelled"},
        )
    elif endpoint == "status_fake":
        response = await client.post(
            f"{base}/{order.id}/status",
            headers=headers,
            json={"status": "Fake"},
        )
    elif endpoint == "dispatch":
        response = await client.post(
            f"{base}/{order.id}/status",
            headers=headers,
            json={"status": "Sent to courier"},
        )
    elif endpoint == "notes":
        response = await client.post(
            f"{base}/{order.id}/notes",
            headers=headers,
            json={"note": "Internal note"},
        )
    elif endpoint == "returns":
        response = await client.post(
            f"{base}/{order.id}/returns",
            headers=headers,
            json={"order_item_id": item.id, "reason": "doa", "outcome": "pending"},
        )
    elif endpoint == "returns_patch":
        assert return_record is not None
        response = await client.patch(
            f"{base}/{order.id}/returns/{return_record.id}",
            headers=headers,
            json={"outcome": "replaced"},
        )
    elif endpoint == "approve_restock":
        assert return_record is not None
        response = await client.post(
            f"{base}/{order.id}/returns/{return_record.id}/approve-restock",
            headers=headers,
        )

    assert response is not None
    assert response.status_code == _expected_status(actor_kind, endpoint), response.text


async def test_every_allowed_transition_and_invalid_transition(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, headers = await _login_admin(client, db_session, role=ROLE_SUPER_ADMIN, suffix="transitions")
    allowed_transitions = {
        "Pending": ("Confirmed", "Hold", "Cancelled", "Fake"),
        "Hold": ("Confirmed", "Cancelled"),
        "Confirmed": ("Sent to courier", "Hold", "Cancelled"),
        "Sent to courier": ("Shipped", "Delivered", "Returned", "Hold", "Cancelled"),
        "Shipped": ("Delivered", "Returned", "Hold"),
    }
    for from_status, targets in allowed_transitions.items():
        for target in targets:
            suffix = uuid.uuid4().hex[:8]
            _, variant = await _make_product(
                db_session,
                slug=f"tr-{suffix}",
                stock=10,
            )
            order, _ = await _create_order_direct(
                db_session,
                variant=variant,
                status=from_status,
            )
            response = await client.post(
                f"/api/v1/admin/orders/{order.id}/status",
                headers=headers,
                json={"status": target},
            )
            assert response.status_code == 200, (from_status, target, response.text)
            assert response.json()["status"] == target

    invalid_cases = [
        ("Pending", "Shipped"),
        ("Pending", "Delivered"),
        ("Pending", "Returned"),
        ("Pending", "Sent to courier"),
        ("Hold", "Fake"),
        ("Hold", "Hold"),
        ("Confirmed", "Confirmed"),
        ("Confirmed", "Delivered"),
        ("Confirmed", "Fake"),
        ("Sent to courier", "Confirmed"),
        ("Shipped", "Cancelled"),
        ("Shipped", "Confirmed"),
        ("Delivered", "Confirmed"),
        ("Delivered", "Returned"),
        ("Returned", "Cancelled"),
        ("Cancelled", "Pending"),
        ("Fake", "Hold"),
    ]
    for from_status, target in invalid_cases:
        suffix = uuid.uuid4().hex[:8]
        _, variant = await _make_product(db_session, slug=f"bad-{suffix}", stock=10)
        order, _ = await _create_order_direct(db_session, variant=variant, status=from_status)
        response = await client.post(
            f"/api/v1/admin/orders/{order.id}/status",
            headers=headers,
            json={"status": target},
        )
        assert response.status_code == 422, (from_status, target, response.text)


async def test_value_rules_for_operator_and_admin_confirmations(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, operator_headers = await _login_admin(
        client,
        db_session,
        role=ROLE_OPERATOR,
        suffix="value-operator",
    )
    _, variant_10k = await _make_product(db_session, slug="value-10k-op", stock=10)
    order_10k, _ = await _create_order_direct(
        db_session,
        variant=variant_10k,
        phone="01810000001",
        price="10000.00",
    )
    _, variant_30k = await _make_product(db_session, slug="value-30k-op", stock=10)
    order_30k, _ = await _create_order_direct(
        db_session,
        variant=variant_30k,
        phone="01810000002",
        price="30000.00",
    )
    order_10k_id = order_10k.id
    order_30k_id = order_30k.id
    denied_10k = await client.post(
        f"/api/v1/admin/orders/{order_10k_id}/status",
        headers=operator_headers,
        json={"status": "Confirmed"},
    )
    assert denied_10k.status_code == 409
    assert (await _refetch_order(db_session, order_10k_id)).status == "Pending"

    denied_30k = await client.post(
        f"/api/v1/admin/orders/{order_30k_id}/status",
        headers=operator_headers,
        json={"status": "Confirmed"},
    )
    assert denied_30k.status_code == 403
    assert (await _refetch_order(db_session, order_30k_id)).status == "Pending"

    operator_cancel = await client.post(
        f"/api/v1/admin/orders/{order_30k_id}/status",
        headers=operator_headers,
        json={"status": "Cancelled"},
    )
    assert operator_cancel.status_code == 200
    assert operator_cancel.json()["status"] == "Cancelled"

    admin, admin_headers = await _login_admin(
        client,
        db_session,
        role=ROLE_ADMIN,
        suffix="value-admin",
    )
    for index, price in enumerate(("10000.00", "30000.00"), start=1):
        _, variant = await _make_product(
            db_session,
            slug=f"value-admin-{index}",
            stock=10,
        )
        order, _ = await _create_order_direct(
            db_session,
            variant=variant,
            phone=f"0181000010{index}",
            price=price,
        )
        call_res = await client.post(
            f"/api/v1/admin/orders/{order.id}/call-logs",
            headers=admin_headers,
            json={"outcome": "confirmed", "note": "Verified by phone."},
        )
        assert call_res.status_code == 201, call_res.text
        admin_confirm = await client.post(
            f"/api/v1/admin/orders/{order.id}/status",
            headers=admin_headers,
            json={"status": "Confirmed"},
        )
        assert admin_confirm.status_code == 200, admin_confirm.text
        assert admin_confirm.json()["status"] == "Confirmed"
        assert await _variant_stock(db_session, variant.id) == 9

    audit_count = await db_session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.action == "order.high_value_confirm",
            AuditLog.actor_id == admin.id,
        )
    )
    assert audit_count == 2


async def test_confirm_deducts_once_short_stock_holds_and_restore_rules(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, headers = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="stock")

    # Confirm deducts once; Hold then Confirm does not deduct again.
    _, variant = await _make_product(db_session, slug="stock-once", stock=5)
    order, _ = await _create_order_direct(db_session, variant=variant, qty=2, phone="01820000001")
    confirmed = await client.post(
        f"/api/v1/admin/orders/{order.id}/status",
        headers=headers,
        json={"status": "Confirmed"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "Confirmed"
    assert await _variant_stock(db_session, variant.id) == 3
    confirmed_rows = await db_session.scalars(
        select(StockLedger).where(
            StockLedger.order_id == order.id,
            StockLedger.reason == "order_confirm",
        )
    )
    assert len(list(confirmed_rows.all())) == 1

    on_hold = await client.post(
        f"/api/v1/admin/orders/{order.id}/status",
        headers=headers,
        json={"status": "Hold"},
    )
    assert on_hold.status_code == 200
    assert await _variant_stock(db_session, variant.id) == 3
    reconfirmed = await client.post(
        f"/api/v1/admin/orders/{order.id}/status",
        headers=headers,
        json={"status": "Confirmed"},
    )
    assert reconfirmed.status_code == 200
    assert await _variant_stock(db_session, variant.id) == 3
    confirmed_rows = await db_session.scalars(
        select(StockLedger).where(
            StockLedger.order_id == order.id,
            StockLedger.reason == "order_confirm",
        )
    )
    assert len(list(confirmed_rows.all())) == 1

    # Short physical stock keeps order in Hold with a note and deducts nothing.
    _, short_variant = await _make_product(db_session, slug="stock-short", stock=1)
    short_order, _ = await _create_order_direct(
        db_session,
        variant=short_variant,
        qty=2,
        phone="01820000002",
    )
    short_result = await client.post(
        f"/api/v1/admin/orders/{short_order.id}/status",
        headers=headers,
        json={"status": "Confirmed"},
    )
    assert short_result.status_code == 200
    short_body = short_result.json()
    assert short_body["status"] == "Hold"
    assert "Insufficient usable stock" in short_body["timeline"][-1]["note"]
    assert await _variant_stock(db_session, short_variant.id) == 1
    short_ledger = await db_session.scalar(
        select(func.count(StockLedger.id)).where(
            StockLedger.order_id == short_order.id,
            StockLedger.reason == "order_confirm",
        )
    )
    assert short_ledger == 0

    # Other active holds reduce usable stock; the order's own hold does not count.
    _, reserved_variant = await _make_product(db_session, slug="stock-reserved", stock=3)
    other_order, _ = await _create_order_direct(
        db_session,
        variant=reserved_variant,
        qty=2,
        phone="01820000003",
        reserve=True,
    )
    competing_order, _ = await _create_order_direct(
        db_session,
        variant=reserved_variant,
        qty=2,
        phone="01820000004",
    )
    competing_result = await client.post(
        f"/api/v1/admin/orders/{competing_order.id}/status",
        headers=headers,
        json={"status": "Confirmed"},
    )
    assert competing_result.status_code == 200
    assert competing_result.json()["status"] == "Hold"
    assert await _variant_stock(db_session, reserved_variant.id) == 3
    assert (await _refetch_order(db_session, other_order.id)).status == "Pending"

    # Confirmed then Cancelled restores once; final state blocks further changes.
    _, cancel_variant = await _make_product(db_session, slug="stock-cancel", stock=10)
    cancel_order, _ = await _create_order_direct(
        db_session,
        variant=cancel_variant,
        qty=2,
        phone="01820000005",
    )
    assert (
        await client.post(
            f"/api/v1/admin/orders/{cancel_order.id}/status",
            headers=headers,
            json={"status": "Confirmed"},
        )
    ).status_code == 200
    assert await _variant_stock(db_session, cancel_variant.id) == 8
    cancelled = await client.post(
        f"/api/v1/admin/orders/{cancel_order.id}/status",
        headers=headers,
        json={"status": "Cancelled"},
    )
    assert cancelled.status_code == 200
    assert await _variant_stock(db_session, cancel_variant.id) == 10
    cancel_restores = await db_session.scalars(
        select(StockLedger).where(
            StockLedger.order_id == cancel_order.id,
            StockLedger.reason == "order_cancel_restore",
        )
    )
    assert len(list(cancel_restores.all())) == 1
    blocked_fake = await client.post(
        f"/api/v1/admin/orders/{cancel_order.id}/status",
        headers=headers,
        json={"status": "Fake"},
    )
    assert blocked_fake.status_code == 422

    # Fake from Pending releases the hold with no deduction; final state blocks changes.
    _, fake_variant = await _make_product(db_session, slug="stock-fake", stock=10)
    fake_order, _ = await _create_order_direct(
        db_session,
        variant=fake_variant,
        qty=2,
        phone="01820000006",
        reserve=True,
    )
    fake_order_id = fake_order.id
    fake_variant_id = fake_variant.id
    faked = await client.post(
        f"/api/v1/admin/orders/{fake_order_id}/status",
        headers=headers,
        json={"status": "Fake"},
    )
    assert faked.status_code == 200
    assert faked.json()["status"] == "Fake"
    assert await _variant_stock(db_session, fake_variant_id) == 10
    fake_ledger = await db_session.scalar(
        select(func.count(StockLedger.id)).where(StockLedger.order_id == fake_order_id)
    )
    assert fake_ledger == 0
    fake_reservation = await db_session.scalar(
        select(StockReservation).where(StockReservation.order_id == fake_order_id)
    )
    assert fake_reservation is not None
    assert fake_reservation.released_at is not None
    blocked_fake_final = await client.post(
        f"/api/v1/admin/orders/{fake_order_id}/status",
        headers=headers,
        json={"status": "Hold"},
    )
    assert blocked_fake_final.status_code == 422

    # Never-confirmed order only releases its hold on Cancel, with no stock restore.
    _, hold_variant = await _make_product(db_session, slug="stock-hold-release", stock=10)
    hold_order, _ = await _create_order_direct(
        db_session,
        variant=hold_variant,
        qty=2,
        phone="01820000007",
        reserve=True,
    )
    hold_cancel = await client.post(
        f"/api/v1/admin/orders/{hold_order.id}/status",
        headers=headers,
        json={"status": "Cancelled"},
    )
    assert hold_cancel.status_code == 200
    assert await _variant_stock(db_session, hold_variant.id) == 10
    restore_rows = await db_session.scalar(
        select(func.count(StockLedger.id)).where(StockLedger.order_id == hold_order.id)
    )
    assert restore_rows == 0
    reservation = await db_session.scalar(
        select(StockReservation).where(StockReservation.order_id == hold_order.id)
    )
    assert reservation is not None
    assert reservation.released_at is not None


async def test_rma_never_changes_status_and_restock_needs_returned_admin(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin, headers = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="rma")
    _, variant = await _make_product(db_session, slug="rma-order", stock=8)
    order, item = await _create_order_direct(
        db_session,
        variant=variant,
        status="Delivered",
        qty=2,
        phone="01830000001",
    )
    await inventory_repository.create_stock_ledger_entry(
        db_session,
        variant_id=variant.id,
        delta=-2,
        reason="order_confirm",
        stock_after=8,
        order_id=order.id,
        admin_id=admin.id,
    )
    original_history_count = await db_session.scalar(
        select(func.count(OrderStatusHistory.id)).where(OrderStatusHistory.order_id == order.id)
    )
    order_id = order.id
    item_id = item.id
    variant_id = variant.id
    await db_session.commit()

    created = await client.post(
        f"/api/v1/admin/orders/{order_id}/returns",
        headers=headers,
        json={
            "order_item_id": item_id,
            "reason": "doa",
            "note": "Dead pixel on arrival",
            "outcome": "pending",
        },
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    assert created_body["status"] == "Delivered"
    assert len(created_body["returns"]) == 1
    assert created_body["returns"][0]["restocked"] is False
    return_id = int(created_body["returns"][0]["id"])
    assert (
        await db_session.scalar(
            select(func.count(OrderStatusHistory.id)).where(
                OrderStatusHistory.order_id == order_id
            )
        )
        == original_history_count
    )

    updated = await client.patch(
        f"/api/v1/admin/orders/{order_id}/returns/{return_id}",
        headers=headers,
        json={"outcome": "replaced"},
    )
    assert updated.status_code == 200
    assert updated.json()["status"] == "Delivered"
    assert updated.json()["returns"][0]["outcome"] == "replaced"

    early_restock = await client.post(
        f"/api/v1/admin/orders/{order_id}/returns/{return_id}/approve-restock",
        headers=headers,
    )
    assert early_restock.status_code == 422
    assert await _variant_stock(db_session, variant_id) == 8

    order_row = await _refetch_order(db_session, order_id)
    order_row.status = "Returned"
    await db_session.commit()

    restocked = await client.post(
        f"/api/v1/admin/orders/{order_id}/returns/{return_id}/approve-restock",
        headers=headers,
    )
    assert restocked.status_code == 200, restocked.text
    assert restocked.json()["status"] == "Returned"
    assert restocked.json()["returns"][0]["restocked"] is True
    assert await _variant_stock(db_session, variant_id) == 10

    duplicate_approval = await client.post(
        f"/api/v1/admin/orders/{order_id}/returns/{return_id}/approve-restock",
        headers=headers,
    )
    assert duplicate_approval.status_code == 200
    assert await _variant_stock(db_session, variant_id) == 10
    restock_ledger = await db_session.scalar(
        select(func.count(StockLedger.id)).where(
            StockLedger.order_id == order_id,
            StockLedger.reason == "return_restock",
            StockLedger.approval_id == return_id,
        )
    )
    assert restock_ledger == 1

    # RMA is also allowed on a Cancelled order and never changes status.
    _, cancel_variant = await _make_product(db_session, slug="rma-cancelled", stock=5)
    cancelled_order, cancelled_item = await _create_order_direct(
        db_session,
        variant=cancel_variant,
        status="Cancelled",
        phone="01830000002",
    )
    cancelled_return = await client.post(
        f"/api/v1/admin/orders/{cancelled_order.id}/returns",
        headers=headers,
        json={"order_item_id": cancelled_item.id, "reason": "other", "outcome": "pending"},
    )
    assert cancelled_return.status_code == 201
    assert cancelled_return.json()["status"] == "Cancelled"
    assert len(cancelled_return.json()["returns"]) == 1


async def test_custom_order_edit_notes_delete_export_and_csrf(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin, admin_headers = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="custom")
    admin_id = admin.id
    _, variant = await _make_product(
        db_session,
        slug="custom-order",
        stock=10,
        price="1000.00",
        offer_price="900.00",
    )
    await db_session.commit()

    custom_payload: dict[str, object] = {
        "name": "Custom Customer",
        "phone": "01912345678",
        "district": "Dhaka",
        "thana": "Gulshan",
        "address": "House 9, Road 4",
        "delivery_zone": "dhaka",
        "items": [{"variant_id": variant.id, "quantity": 1}],
    }
    created = await client.post(
        "/api/v1/admin/orders/custom",
        headers=admin_headers,
        json=custom_payload,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "Pending"
    assert body["subtotal"] == "1000.00"
    assert body["discount"] == "100.00"
    assert body["delivery_charge"] == "50.00"
    assert body["total"] == "950.00"
    assert body["items"][0]["line_total"] == "900.00"
    assert body["timeline"][0]["note"] == "Custom order created by staff."
    order_id = int(body["id"])

    duplicate_custom = await client.post(
        "/api/v1/admin/orders/custom",
        headers=admin_headers,
        json=custom_payload,
    )
    assert duplicate_custom.status_code == 409
    assert duplicate_custom.json()["code"] == "active_order_exists"

    # Operator may edit only address and note.
    _, operator_headers = await _login_admin(
        client,
        db_session,
        role=ROLE_OPERATOR,
        suffix="custom-operator",
    )
    operator_name_edit = await client.patch(
        f"/api/v1/admin/orders/{order_id}",
        headers=operator_headers,
        json={"name": "Not Allowed"},
    )
    assert operator_name_edit.status_code == 403
    operator_edit = await client.patch(
        f"/api/v1/admin/orders/{order_id}",
        headers=operator_headers,
        json={"address": "House 10, Road 5", "note": "Call before delivery"},
    )
    assert operator_edit.status_code == 200, operator_edit.text
    assert operator_edit.json()["address"] == "House 10, Road 5"
    assert operator_edit.json()["note"] == "Call before delivery"

    # Admin may edit customer fields; profile follows the normalized phone.
    _, admin_headers = await _login_admin(
        client,
        db_session,
        role=ROLE_ADMIN,
        suffix="custom-admin2",
    )
    edited = await client.patch(
        f"/api/v1/admin/orders/{order_id}",
        headers=admin_headers,
        json={
            "name": "Updated Customer",
            "phone": "+8801811111111",
            "district": "Chattogram",
            "thana": "Panchlaish",
            "address": "Updated address",
            "note": "Updated note",
        },
    )
    assert edited.status_code == 200, edited.text
    edited_body = edited.json()
    assert edited_body["name"] == "Updated Customer"
    assert edited_body["phone"] == normalize_bd_phone("+8801811111111")
    assert edited_body["district"] == "Chattogram"
    profile = await db_session.scalar(
        select(CustomerProfile).where(
            CustomerProfile.phone == normalize_bd_phone("+8801811111111")
        )
    )
    assert profile is not None
    assert profile.name == "Updated Customer"

    missing_csrf = await client.post(
        f"/api/v1/admin/orders/{order_id}/notes",
        json={"note": "Should fail without CSRF"},
    )
    assert missing_csrf.status_code == 403
    assert missing_csrf.json()["code"] == "csrf_invalid"

    note_response = await client.post(
        f"/api/v1/admin/orders/{order_id}/notes",
        headers=admin_headers,
        json={"note": "Customer prefers evening call."},
    )
    assert note_response.status_code == 200, note_response.text
    notes = note_response.json()["notes"]
    assert len(notes) == 1
    assert notes[0]["note"] == "Customer prefers evening call."
    assert notes[0]["admin_name"] == "Test admin"

    exported = await client.get("/api/v1/admin/orders/export", headers=admin_headers)
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    assert "Order Number" in exported.text
    assert edited_body["order_number"] in exported.text

    export_audit = await db_session.scalar(
        select(func.count(AuditLog.id)).where(AuditLog.action == "order.export")
    )
    assert export_audit == 1

    admin_delete = await client.delete(
        f"/api/v1/admin/orders/{order_id}",
        headers=admin_headers,
    )
    assert admin_delete.status_code == 403

    _, super_headers = await _login_admin(
        client,
        db_session,
        role=ROLE_SUPER_ADMIN,
        suffix="custom-super",
    )
    deleted = await client.delete(
        f"/api/v1/admin/orders/{order_id}",
        headers=super_headers,
    )
    assert deleted.status_code == 200
    detail_after_delete = await client.get(
        f"/api/v1/admin/orders/{order_id}",
        headers=super_headers,
    )
    assert detail_after_delete.status_code == 404
    listing = await client.get("/api/v1/admin/orders", headers=super_headers)
    assert listing.status_code == 200
    assert listing.json()["total"] == 0

    audit_actions = set(
        (await db_session.scalars(select(AuditLog.action))).all()
    )
    assert {
        "order.custom_created",
        "order.edit",
        "order.note_added",
        "order.export",
        "order.delete",
    }.issubset(audit_actions)
    assert admin_id > 0


async def test_public_checkout_stores_ip_and_admin_detail(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, variant = await _make_product(db_session, slug="detail-ip", stock=5, price="950.00")
    await db_session.commit()
    checkout = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "detail-ip-order-key"},
        json={
            "name": "Detail Customer",
            "phone": "01712345678",
            "district": "Dhaka",
            "thana": "Dhanmondi",
            "address": "House 3, Road 7",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant.id, "quantity": 1}],
        },
    )
    assert checkout.status_code == 201, checkout.text
    order = await db_session.scalar(
        select(Order).where(Order.order_number == checkout.json()["order_number"])
    )
    assert order is not None
    assert order.ip is not None
    assert order.user_agent is not None

    _, headers = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="detail")
    detail = await client.get(f"/api/v1/admin/orders/{order.id}", headers=headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["order_number"] == checkout.json()["order_number"]
    assert body["ip"] is not None
    assert body["user_agent"] is not None
    assert body["items"][0]["sku"] == variant.sku
    assert body["allowed_transitions"] == ["Confirmed", "Hold", "Cancelled", "Fake"]
    assert len(body["timeline"]) == 1
    assert body["duplicate_of_order_number"] is None
    assert body["payment_method"] == "cod"


async def test_admin_order_list_exposes_risk_score_and_external_ratio(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, variant = await _make_product(db_session, slug="list-risk", stock=10, price="750.00")
    order_with_risk, _ = await _create_order_direct(
        db_session,
        variant=variant,
        phone="01890000001",
    )
    order_without_risk, _ = await _create_order_direct(
        db_session,
        variant=variant,
        phone="01890000002",
    )
    db_session.add(
        RiskAssessment(
            order_id=order_with_risk.id,
            score=72,
            band="High",
            reasons=[{"code": "low_external_ratio", "label": "Low courier delivery ratio"}],
            external_ratio=Decimal("42.50"),
        )
    )
    await db_session.commit()

    _, headers = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="list-risk")
    response = await client.get("/api/v1/admin/orders", headers=headers)
    assert response.status_code == 200, response.text
    items_by_id = {item["id"]: item for item in response.json()["items"]}

    assert items_by_id[order_with_risk.id]["risk_score"] == 72
    assert items_by_id[order_with_risk.id]["external_ratio"] == "42.50"
    assert items_by_id[order_without_risk.id]["risk_score"] is None
    assert items_by_id[order_without_risk.id]["external_ratio"] is None
