"""Tests for T24 Incomplete Order Capture, conversion, cleanup, isolation, and RBAC."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    CSRF_HEADER_NAME,
    INCOMPLETE_ORDER_IP_RATE_LIMIT_MAX_ATTEMPTS,
    INCOMPLETE_ORDER_PHONE_RATE_LIMIT_MAX_ATTEMPTS,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
    SETTING_DELIVERY_RATE_DHAKA,
    SETTING_DELIVERY_RATE_OUTSIDE_DHAKA,
)
from core.security import rate_limiter
from models.audit_log import AuditLog
from models.base import utc_now
from models.category import Category
from models.incomplete_order import IncompleteOrder
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from models.risk_assessment import RiskAssessment
from models.stock_reservation import StockReservation
from repositories import setting_repository
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _login_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    actor_kind: str,
    email_prefix: str,
) -> str:
    if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        email = f"{email_prefix}-{actor_kind}@aethertech.local"
        await make_admin(
            db_session,
            name=f"Test {actor_kind}",
            email=email,
            password="RolePassword123!",
            role=actor_kind,
        )
        res = await client.post(
            "/api/v1/admin/auth/login",
            json={"email": email, "password": "RolePassword123!"},
        )
        assert res.status_code == 200
        return str(res.json()["csrf_token"])

    if actor_kind == "customer":
        phone_tail = f"{abs(hash(email_prefix)) % 100000000:08d}"
        phone = f"018{phone_tail}"
        await make_customer(
            db_session,
            phone=phone,
            email=f"{email_prefix}-cust@example.com",
            password="CustPassword123!",
        )
        res = await client.post(
            "/api/v1/auth/login",
            json={"identifier": phone, "password": "CustPassword123!"},
        )
        assert res.status_code == 200
        return str(res.json()["csrf_token"])

    csrf_res = await client.get("/api/v1/admin/auth/csrf")
    return str(csrf_res.json()["csrf_token"])


async def _seed_active_variant(
    db: AsyncSession,
    *,
    sku: str = "AT-INC-001",
    stock: int = 10,
    price: str = "1500.00",
) -> ProductVariant:
    category = Category(
        name="Incomplete Test Cat",
        slug=f"incomplete-test-cat-{sku.lower()}",
        is_active=True,
    )
    db.add(category)
    await db.flush()

    product = Product(
        name="AetherTech Wireless Mouse",
        slug=f"aethertech-wireless-mouse-{sku.lower()}",
        category_id=category.id,
        price=Decimal(price),
        is_active=True,
    )
    db.add(product)
    await db.flush()

    variant = ProductVariant(
        product_id=product.id,
        sku=sku,
        options={"color": "Black"},
        price=Decimal(price),
        stock=stock,
        is_active=True,
        track_stock=True,
    )
    db.add(variant)
    await setting_repository.upsert_setting(
        db,
        key=SETTING_DELIVERY_RATE_DHAKA,
        value="60.00",
    )
    await setting_repository.upsert_setting(
        db,
        key=SETTING_DELIVERY_RATE_OUTSIDE_DHAKA,
        value="120.00",
    )
    await db.commit()
    await db.refresh(variant)
    return variant


async def test_capture_rejects_partial_or_invalid_phone_and_upserts_in_place(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Partial/invalid phones return 422; valid phone upserts one row per (session_id, phone)."""
    partial_res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-12345678",
            "phone": "0171234",
            "name": "Rahim",
            "cart": [],
        },
    )
    assert partial_res.status_code == 422

    invalid_prefix_res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-12345678",
            "phone": "01212345678",
            "name": "Rahim",
            "cart": [],
        },
    )
    assert invalid_prefix_res.status_code == 422

    count_after_invalid = await db_session.scalar(select(func.count(IncompleteOrder.id)))
    assert count_after_invalid == 0

    first_res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-12345678",
            "phone": "+8801712345678",
            "name": "Rahim",
            "district": "Dhaka",
            "thana": "Dhanmondi",
            "address": "House 10",
            "cart": [
                {
                    "variant_id": 1,
                    "product_id": 1,
                    "product_name": "Gaming Mouse",
                    "sku": "GM-01",
                    "quantity": 1,
                    "unit_price": "1500.00",
                }
            ],
        },
    )
    assert first_res.status_code == 200
    first_body = first_res.json()
    assert first_body["saved"] is True
    assert isinstance(first_body["id"], int)

    second_res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-12345678",
            "phone": "01712345678",
            "name": "Rahim Uddin",
            "district": "Dhaka",
            "thana": "Mirpur",
            "address": "House 22, Block C",
            "cart": [
                {
                    "variant_id": 1,
                    "product_id": 1,
                    "product_name": "Gaming Mouse",
                    "sku": "GM-01",
                    "quantity": 2,
                    "unit_price": "1500.00",
                }
            ],
        },
    )
    assert second_res.status_code == 200
    second_body = second_res.json()
    assert second_body["saved"] is True
    assert second_body["id"] == first_body["id"]

    rows = list((await db_session.scalars(select(IncompleteOrder))).all())
    assert len(rows) == 1
    assert rows[0].phone == "01712345678"
    assert rows[0].name == "Rahim Uddin"
    assert rows[0].thana == "Mirpur"
    assert rows[0].cart[0]["quantity"] == 2


async def test_capture_rejects_honeypot_and_stores_no_row(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Non-empty honeypot website field is rejected with 422 and creates no DB row."""
    res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-honeypot1",
            "phone": "01799998888",
            "name": "Bot User",
            "website": "https://spam.example",
            "cart": [],
        },
    )
    assert res.status_code == 422

    count = await db_session.scalar(select(func.count(IncompleteOrder.id)))
    assert count == 0


async def test_capture_enforces_per_phone_and_per_ip_rate_limits(
    client: AsyncClient,
) -> None:
    """Per-phone (15/300s) and per-IP (30/300s) rate limits return 429."""
    # Trigger per-phone limit (15 requests for the same phone).
    for idx in range(INCOMPLETE_ORDER_PHONE_RATE_LIMIT_MAX_ATTEMPTS):
        res = await client.post(
            "/api/v1/incomplete-orders",
            json={
                "session_id": f"sess-phone-{idx:04d}",
                "phone": "01755554444",
                "name": "Rate Test",
                "cart": [],
            },
        )
        assert res.status_code == 200

    blocked_phone = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-phone-over",
            "phone": "01755554444",
            "name": "Rate Test",
            "cart": [],
        },
    )
    assert blocked_phone.status_code == 429

    # Reset limiter and verify per-IP limit (30/300s across distinct phones).
    rate_limiter.reset()
    for idx in range(INCOMPLETE_ORDER_IP_RATE_LIMIT_MAX_ATTEMPTS):
        res = await client.post(
            "/api/v1/incomplete-orders",
            json={
                "session_id": f"sess-ip-{idx:04d}",
                "phone": f"0181000{idx:04d}",
                "name": "IP Rate Test",
                "cart": [],
            },
        )
        assert res.status_code == 200

    blocked_ip = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-ip-over",
            "phone": "01999991111",
            "name": "IP Rate Test",
            "cart": [],
        },
    )
    assert blocked_ip.status_code == 429


async def test_order_placement_marks_incomplete_converted_and_hides_from_admin_list(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Placing a COD order converts matching incomplete records and hides them from admin."""
    variant = await _seed_active_variant(db_session, sku="AT-CONV-001", stock=10)
    phone = "01722223333"

    capture_res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-convert-01",
            "phone": phone,
            "name": "Karim Ahmed",
            "district": "Dhaka",
            "thana": "Uttara",
            "address": "Sector 7, Road 12",
            "cart": [
                {
                    "variant_id": variant.id,
                    "product_id": variant.product_id,
                    "product_name": "AetherTech Wireless Mouse",
                    "sku": variant.sku,
                    "quantity": 1,
                    "unit_price": "1500.00",
                }
            ],
        },
    )
    assert capture_res.status_code == 200
    incomplete_id = capture_res.json()["id"]

    await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_OPERATOR,
        email_prefix="conv-op",
    )
    before_list = await client.get("/api/v1/admin/incomplete-orders")
    assert before_list.status_code == 200
    assert before_list.json()["total"] == 1
    assert before_list.json()["items"][0]["id"] == incomplete_id

    order_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "idem-t24-convert-01"},
        json={
            "name": "Karim Ahmed",
            "phone": phone,
            "district": "Dhaka",
            "thana": "Uttara",
            "address": "Sector 7, Road 12",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant.id, "quantity": 1}],
        },
    )
    assert order_res.status_code == 201

    after_list = await client.get("/api/v1/admin/incomplete-orders")
    assert after_list.status_code == 200
    assert after_list.json()["total"] == 0
    assert after_list.json()["items"] == []

    db_row = await db_session.scalar(
        select(IncompleteOrder).where(IncompleteOrder.id == incomplete_id)
    )
    assert db_row is not None
    assert db_row.converted_order_id is not None

    # A stale capture for the same (session_id, phone) does not re-open the converted record.
    stale_res = await client.post(
        "/api/v1/incomplete-orders",
        json={
            "session_id": "sess-convert-01",
            "phone": phone,
            "name": "Stale Update",
            "cart": [],
        },
    )
    assert stale_res.status_code == 200
    assert stale_res.json()["saved"] is False

    still_hidden = await client.get("/api/v1/admin/incomplete-orders")
    assert still_hidden.status_code == 200
    assert still_hidden.json()["total"] == 0


async def test_cleanup_respects_retention_days_and_preserves_converted_records(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Cleanup purges expired unconverted rows per setting while keeping recent & converted."""
    variant = await _seed_active_variant(db_session, sku="AT-CLN-001", stock=10)
    order_res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "idem-t24-cleanup-01"},
        json={
            "name": "Converted Buyer",
            "phone": "01733334444",
            "district": "Dhaka",
            "thana": "Banani",
            "address": "Road 11",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant.id, "quantity": 1}],
        },
    )
    assert order_res.status_code == 201
    converted_order = await db_session.scalar(
        select(Order).where(Order.order_number == order_res.json()["order_number"])
    )
    assert converted_order is not None

    now = utc_now()
    rows = [
        IncompleteOrder(
            session_id="sess-old-40d",
            phone="01710000001",
            name="Old 40 Days",
            cart=[],
            last_seen_at=now - timedelta(days=40),
            created_at=now - timedelta(days=40),
        ),
        IncompleteOrder(
            session_id="sess-mid-12d",
            phone="01710000002",
            name="Mid 12 Days",
            cart=[],
            last_seen_at=now - timedelta(days=12),
            created_at=now - timedelta(days=12),
        ),
        IncompleteOrder(
            session_id="sess-new-2d",
            phone="01710000003",
            name="New 2 Days",
            cart=[],
            last_seen_at=now - timedelta(days=2),
            created_at=now - timedelta(days=2),
        ),
        IncompleteOrder(
            session_id="sess-conv-50d",
            phone="01733334444",
            name="Old Converted",
            cart=[],
            last_seen_at=now - timedelta(days=50),
            created_at=now - timedelta(days=50),
            converted_order_id=converted_order.id,
        ),
    ]
    db_session.add_all(rows)
    await db_session.commit()

    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="cleanup-sa",
    )

    # Default retention is 30 days: deletes only the 40-day unconverted row.
    cleanup_default = await client.post(
        "/api/v1/admin/incomplete-orders/cleanup",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert cleanup_default.status_code == 200
    assert cleanup_default.json() == {"deleted_count": 1, "retention_days": 30}

    # Lower retention to 7 days via Admin Settings API (also verify public throttle setting).
    update_settings = await client.patch(
        "/api/v1/admin/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "incomplete_order_retention_days": 7,
            "incomplete_order_throttle_seconds": 15,
        },
    )
    assert update_settings.status_code == 200
    assert update_settings.json()["incomplete_order_retention_days"] == 7
    assert update_settings.json()["incomplete_order_throttle_seconds"] == 15

    public_settings = await client.get("/api/v1/settings/public")
    assert public_settings.status_code == 200
    assert public_settings.json()["incomplete_order_throttle_seconds"] == 15
    assert "incomplete_order_retention_days" not in public_settings.json()

    # Now cleanup deletes the 12-day unconverted row, keeping the 2-day and converted rows.
    cleanup_custom = await client.post(
        "/api/v1/admin/incomplete-orders/cleanup",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert cleanup_custom.status_code == 200
    assert cleanup_custom.json() == {"deleted_count": 1, "retention_days": 7}

    remaining = list(
        (await db_session.scalars(select(IncompleteOrder).order_by(IncompleteOrder.session_id)))
        .all()
    )
    assert [row.session_id for row in remaining] == ["sess-conv-50d", "sess-new-2d"]

    audit_entries = list(
        (
            await db_session.scalars(
                select(AuditLog).where(AuditLog.action == "incomplete_orders.cleanup")
            )
        ).all()
    )
    assert len(audit_entries) == 2


async def test_incomplete_orders_never_affect_dashboard_stock_or_risk(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Incomplete checkouts never alter dashboard counters, stock/reservations, or risk."""
    variant = await _seed_active_variant(db_session, sku="AT-ISO-001", stock=5)
    await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="iso-sa",
    )

    dash_before = await client.get("/api/v1/admin/dashboard")
    assert dash_before.status_code == 200

    for idx in range(3):
        res = await client.post(
            "/api/v1/incomplete-orders",
            json={
                "session_id": f"sess-iso-{idx:04d}",
                "phone": f"0174444000{idx}",
                "name": f"Visitor {idx}",
                "district": "Dhaka",
                "thana": "Gulshan",
                "cart": [
                    {
                        "variant_id": variant.id,
                        "product_id": variant.product_id,
                        "product_name": "AetherTech Wireless Mouse",
                        "sku": variant.sku,
                        "quantity": 4,
                        "unit_price": "1500.00",
                    }
                ],
            },
        )
        assert res.status_code == 200

    dash_after = await client.get("/api/v1/admin/dashboard")
    assert dash_after.status_code == 200
    assert dash_after.json() == dash_before.json()

    await db_session.refresh(variant)
    assert variant.stock == 5
    assert (await db_session.scalar(select(func.count(Order.id)))) == 0
    assert (await db_session.scalar(select(func.count(StockReservation.id)))) == 0
    assert (await db_session.scalar(select(func.count(RiskAssessment.id)))) == 0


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
async def test_rbac_matrix_list_incomplete_orders(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    """GET /api/v1/admin/incomplete-orders requires order:view (all 3 admin roles allowed)."""
    await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix=f"list-{actor_kind}",
    )
    res = await client.get("/api/v1/admin/incomplete-orders")
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 403),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_matrix_and_csrf_cleanup_incomplete_orders(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    """POST /api/v1/admin/incomplete-orders/cleanup requires settings:manage + CSRF."""
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix=f"clean-{actor_kind}",
    )

    if actor_kind == ROLE_SUPER_ADMIN:
        no_csrf = await client.post("/api/v1/admin/incomplete-orders/cleanup")
        assert no_csrf.status_code == 403

    res = await client.post(
        "/api/v1/admin/incomplete-orders/cleanup",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status
