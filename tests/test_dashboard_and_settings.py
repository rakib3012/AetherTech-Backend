"""RBAC, exact dashboard metrics, and cached/audited settings tests (T14)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    ALL_ORDER_STATUSES,
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from models.audit_log import AuditLog
from models.base import utc_now
from models.category import Category
from models.customer import CustomerProfile
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from services.dashboard_service import DHAKA_TZ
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


async def _seed_order(
    db: AsyncSession,
    *,
    order_number: str,
    status: str,
    total: str,
    created_at: datetime,
    deleted_at: datetime | None = None,
    phone: str = "01711111111",
) -> Order:
    profile = await db.scalar(select(CustomerProfile).where(CustomerProfile.phone == phone))
    if profile is None:
        profile = CustomerProfile(phone=phone, name="Dashboard Customer", opt_in=False)
        db.add(profile)
        await db.flush()

    amount = Decimal(total).quantize(Decimal("0.01"))
    order = Order(
        order_number=order_number,
        status=status,
        customer_profile_id=profile.id,
        user_id=None,
        name=profile.name,
        phone=phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="House 12, Road 4",
        note=None,
        offers_opt_in=False,
        subtotal=amount,
        discount=Decimal("0.00"),
        delivery_charge=Decimal("0.00"),
        delivery_reason="free",
        total=amount,
        payment_method="cod",
        created_at=created_at,
        updated_at=created_at,
        deleted_at=deleted_at,
    )
    db.add(order)
    await db.flush()
    return order


async def _seed_product_variant(
    db: AsyncSession,
    *,
    slug: str = "settings-test-phone",
    price: str = "1000.00",
    stock: int = 10,
) -> ProductVariant:
    cat = Category(name="Smartphones", slug=f"cat-{slug}", is_active=True, sort_order=0)
    db.add(cat)
    await db.flush()
    product = Product(
        name="Settings Test Phone",
        slug=slug,
        category_id=cat.id,
        product_type="single",
        price=Decimal(price),
        specs={"color": "Black"},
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
    await db.commit()
    await db.refresh(variant)
    return variant


@pytest.mark.parametrize(
    ("actor_kind", "expected_status", "expect_limited"),
    [
        (ROLE_SUPER_ADMIN, 200, False),
        (ROLE_ADMIN, 200, False),
        (ROLE_OPERATOR, 200, True),
        ("customer", 401, None),
        ("anonymous", 401, None),
    ],
)
async def test_rbac_admin_dashboard(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
    expect_limited: bool | None,
) -> None:
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="dash-rbac")
    res = await client.get("/api/v1/admin/dashboard?range=all")
    assert res.status_code == expected_status

    if expected_status == 200:
        body = res.json()
        assert body["is_limited_view"] is expect_limited
        if expect_limited:
            assert body["range"] == "today"
            assert body["cash"] is None
        else:
            assert body["range"] == "all"
            assert body["cash"] is not None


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
async def test_rbac_admin_settings_get_and_patch(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix="set-rbac",
    )

    get_res = await client.get("/api/v1/admin/settings")
    assert get_res.status_code == expected_status

    patch_res = await client.patch(
        "/api/v1/admin/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={"announcement_bar_enabled": True, "announcement_bar_text": "Eid Sale"},
    )
    assert patch_res.status_code == expected_status


async def test_admin_settings_csrf_audit_and_validation(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="set-csrf",
    )

    no_csrf = await client.patch(
        "/api/v1/admin/settings",
        json={"announcement_bar_enabled": True},
    )
    assert no_csrf.status_code == 403
    assert no_csrf.json()["code"] == "csrf_invalid"

    for invalid_payload in (
        {"delivery_rate_dhaka": "-10.00"},
        {"free_delivery_threshold": "-1.00"},
        {"contact_email": "not-an-email"},
        {"soft_lock_reserve_window_minutes": 0},
        {"soft_lock_reserve_window_minutes": 1441},
        {"soft_lock_low_stock_threshold": -1},
        {"duplicate_order_window_hours": 0},
        {"announcement_bar_enabled": None},
        {"unknown_key": "value"},
    ):
        bad = await client.patch(
            "/api/v1/admin/settings",
            headers={CSRF_HEADER_NAME: csrf},
            json=invalid_payload,
        )
        assert bad.status_code == 422, f"Expected 422 for {invalid_payload}, got {bad.status_code}"

    ok = await client.patch(
        "/api/v1/admin/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "announcement_bar_enabled": True,
            "announcement_bar_text": "Free delivery above 1500 BDT",
            "contact_phone": "01712345678",
            "contact_whatsapp": "8801712345678",
            "contact_email": "support@aethertech.com.bd",
            "delivery_rate_dhaka": "60.00",
            "delivery_rate_outside_dhaka": "120.00",
            "free_delivery_threshold": "1500.00",
            "soft_lock_reserve_window_minutes": 90,
            "soft_lock_low_stock_threshold": 5,
            "duplicate_order_window_hours": 48,
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["announcement_bar_enabled"] is True
    assert body["delivery_rate_dhaka"] == "60.00"
    assert body["free_delivery_threshold"] == "1500.00"
    assert body["soft_lock_reserve_window_minutes"] == 90
    assert body["duplicate_order_window_hours"] == 48

    audits = list(
        (
            await db_session.scalars(
                select(AuditLog).where(
                    AuditLog.action == "settings.updated",
                    AuditLog.entity == "settings:shop",
                )
            )
        ).all()
    )
    assert len(audits) == 1
    assert audits[0].before is not None
    assert audits[0].after is not None
    assert audits[0].before["announcement_bar_enabled"] is False
    assert audits[0].after["announcement_bar_enabled"] is True
    assert audits[0].after["delivery_rate_dhaka"] == "60.00"


async def test_dashboard_numbers_match_orders_table_across_ranges_and_operator_view(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    now_dhaka = datetime.now(UTC).astimezone(DHAKA_TZ)
    today = now_dhaka.date()

    def dhaka_noon_utc(days_ago: int) -> datetime:
        target = today - timedelta(days=days_ago)
        dhaka_dt = datetime(target.year, target.month, target.day, 12, 0, 0, tzinfo=DHAKA_TZ)
        return dhaka_dt.astimezone(UTC)

    # Today's orders (covering active, courier, realized, lost, plus a soft-deleted order)
    await _seed_order(
        db_session,
        order_number="AT-D00001",
        status="Pending",
        total="1000.00",
        created_at=dhaka_noon_utc(0),
    )
    await _seed_order(
        db_session,
        order_number="AT-D00002",
        status="Confirmed",
        total="2000.00",
        created_at=dhaka_noon_utc(0),
    )
    await _seed_order(
        db_session,
        order_number="AT-D00003",
        status="Sent to courier",
        total="1500.50",
        created_at=dhaka_noon_utc(0),
    )
    await _seed_order(
        db_session,
        order_number="AT-D00004",
        status="Shipped",
        total="500.50",
        created_at=dhaka_noon_utc(0),
    )
    await _seed_order(
        db_session,
        order_number="AT-D00005",
        status="Delivered",
        total="3000.00",
        created_at=dhaka_noon_utc(0),
    )
    await _seed_order(
        db_session,
        order_number="AT-D00006",
        status="Cancelled",
        total="750.00",
        created_at=dhaka_noon_utc(0),
    )
    await _seed_order(
        db_session,
        order_number="AT-D00007",
        status="Fake",
        total="250.00",
        created_at=dhaka_noon_utc(0),
    )
    # Soft-deleted order today must be excluded
    await _seed_order(
        db_session,
        order_number="AT-D00DEL",
        status="Delivered",
        total="9999.00",
        created_at=dhaka_noon_utc(0),
        deleted_at=utc_now(),
    )

    # Yesterday's orders
    await _seed_order(
        db_session,
        order_number="AT-D00008",
        status="Hold",
        total="1200.00",
        created_at=dhaka_noon_utc(1),
    )
    await _seed_order(
        db_session,
        order_number="AT-D00009",
        status="Returned",
        total="800.00",
        created_at=dhaka_noon_utc(1),
    )

    # 5 days ago (inside 7d)
    await _seed_order(
        db_session,
        order_number="AT-D00010",
        status="Delivered",
        total="4000.00",
        created_at=dhaka_noon_utc(5),
    )

    # 45 days ago (outside 7d and current month, included in all & custom)
    old_date = today - timedelta(days=45)
    await _seed_order(
        db_session,
        order_number="AT-D00011",
        status="Delivered",
        total="5000.00",
        created_at=dhaka_noon_utc(45),
    )
    await db_session.commit()

    await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="dash-metrics")

    # 1) Today
    res_today = await client.get("/api/v1/admin/dashboard?range=today")
    assert res_today.status_code == 200
    b_today = res_today.json()
    assert b_today["is_limited_view"] is False
    assert b_today["total_orders"] == 7
    assert set(b_today["counts_by_status"].keys()) == set(ALL_ORDER_STATUSES)
    assert b_today["counts_by_status"] == {
        "Pending": 1,
        "Confirmed": 1,
        "Hold": 0,
        "Cancelled": 1,
        "Fake": 1,
        "Sent to courier": 1,
        "Shipped": 1,
        "Delivered": 1,
        "Returned": 0,
    }
    assert b_today["cash"] == {
        "revenue": "8001.00",
        "courier_cash": "2001.00",
        "advance": "0.00",
        "realized": "3000.00",
        "lost": "1000.00",
    }

    # 2) Yesterday
    res_yest = await client.get("/api/v1/admin/dashboard?range=yesterday")
    assert res_yest.status_code == 200
    b_yest = res_yest.json()
    assert b_yest["total_orders"] == 2
    assert b_yest["counts_by_status"]["Hold"] == 1
    assert b_yest["counts_by_status"]["Returned"] == 1
    assert b_yest["cash"] == {
        "revenue": "2000.00",
        "courier_cash": "0.00",
        "advance": "0.00",
        "realized": "0.00",
        "lost": "800.00",
    }

    # 3) 7d (today + yesterday + 5 days ago = 10 orders)
    res_7d = await client.get("/api/v1/admin/dashboard?range=7d")
    assert res_7d.status_code == 200
    b_7d = res_7d.json()
    assert b_7d["total_orders"] == 10
    assert b_7d["cash"] == {
        "revenue": "14001.00",
        "courier_cash": "2001.00",
        "advance": "0.00",
        "realized": "7000.00",
        "lost": "1800.00",
    }

    # 4) Month (check against exact orders in current Dhaka month)
    month_start = today.replace(day=1)
    expected_month_total_orders = 7
    if (today - timedelta(days=1)) >= month_start:
        expected_month_total_orders += 2
    if (today - timedelta(days=5)) >= month_start:
        expected_month_total_orders += 1
    res_month = await client.get("/api/v1/admin/dashboard?range=month")
    assert res_month.status_code == 200
    assert res_month.json()["total_orders"] == expected_month_total_orders

    # 5) All (all 11 non-deleted orders)
    res_all = await client.get("/api/v1/admin/dashboard?range=all")
    assert res_all.status_code == 200
    b_all = res_all.json()
    assert b_all["total_orders"] == 11
    assert b_all["cash"] == {
        "revenue": "19001.00",
        "courier_cash": "2001.00",
        "advance": "0.00",
        "realized": "12000.00",
        "lost": "1800.00",
    }

    # 6) Custom range matching only the 45-days-ago order
    res_custom = await client.get(
        f"/api/v1/admin/dashboard?range=custom&start_date={old_date.isoformat()}"
        f"&end_date={old_date.isoformat()}"
    )
    assert res_custom.status_code == 200
    b_custom = res_custom.json()
    assert b_custom["total_orders"] == 1
    assert b_custom["counts_by_status"]["Delivered"] == 1
    assert b_custom["cash"]["realized"] == "5000.00"

    # Custom validation errors
    missing_dates = await client.get("/api/v1/admin/dashboard?range=custom")
    assert missing_dates.status_code == 422
    inverted_dates = await client.get(
        f"/api/v1/admin/dashboard?range=custom&start_date={today.isoformat()}"
        f"&end_date={old_date.isoformat()}"
    )
    assert inverted_dates.status_code == 422

    # 7) Operator gets limited today-only counts with cash=None even when requesting range=all
    await _login_actor(client, db_session, actor_kind=ROLE_OPERATOR, email_prefix="dash-op")
    res_op = await client.get("/api/v1/admin/dashboard?range=all")
    assert res_op.status_code == 200
    b_op = res_op.json()
    assert b_op["is_limited_view"] is True
    assert b_op["range"] == "today"
    assert b_op["cash"] is None
    assert b_op["total_orders"] == 7
    assert b_op["counts_by_status"]["Pending"] == 1


async def test_settings_cache_invalidation_and_storefront_propagation(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    variant = await _seed_product_variant(db_session, slug="prop-phone", price="1000.00")

    # 1) Initial public settings read warms the cache and excludes internal admin keys
    pub_before = await client.get("/api/v1/settings/public")
    assert pub_before.status_code == 200
    pub_before_body = pub_before.json()
    assert pub_before_body["announcement_bar_enabled"] is False
    assert pub_before_body["delivery_rate_dhaka"] is None
    assert pub_before_body["delivery_rate_outside_dhaka"] is None
    assert pub_before_body["free_delivery_threshold"] == "2000.00"
    assert "soft_lock_reserve_window_minutes" not in pub_before_body
    assert "soft_lock_low_stock_threshold" not in pub_before_body
    assert "duplicate_order_window_hours" not in pub_before_body

    # 2) Super Admin updates shop settings via PATCH /api/v1/admin/settings
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="set-prop",
    )
    patch_res = await client.patch(
        "/api/v1/admin/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "announcement_bar_enabled": True,
            "announcement_bar_text": "Same-day Dhaka delivery!",
            "contact_phone": "01799999999",
            "contact_whatsapp": "8801799999999",
            "whatsapp_order_template": "Order {product_name} at {price}",
            "delivery_rate_dhaka": "70.00",
            "delivery_rate_outside_dhaka": "130.00",
            "free_delivery_threshold": "1500.00",
        },
    )
    assert patch_res.status_code == 200

    # 3) Public settings endpoint immediately reflects updated values (cache invalidated)
    pub_after = await client.get("/api/v1/settings/public")
    assert pub_after.status_code == 200
    pub_after_body = pub_after.json()
    assert pub_after_body["announcement_bar_enabled"] is True
    assert pub_after_body["announcement_bar_text"] == "Same-day Dhaka delivery!"
    assert pub_after_body["contact_phone"] == "01799999999"
    assert pub_after_body["contact_whatsapp"] == "8801799999999"
    assert pub_after_body["whatsapp_order_template"] == "Order {product_name} at {price}"
    assert pub_after_body["delivery_rate_dhaka"] == "70.00"
    assert pub_after_body["delivery_rate_outside_dhaka"] == "130.00"
    assert pub_after_body["free_delivery_threshold"] == "1500.00"

    # 4) Cart validation immediately uses the new delivery rates & free delivery threshold
    cart_dhaka = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant.id, "quantity": 1}],
        },
    )
    assert cart_dhaka.status_code == 200
    assert cart_dhaka.json()["delivery_charge"] == "70.00"
    assert cart_dhaka.json()["delivery_reason"] == "zone_rate"
    assert cart_dhaka.json()["free_delivery_threshold"] == "1500.00"
    assert cart_dhaka.json()["amount_to_free_delivery"] == "500.00"

    cart_outside = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "outside_dhaka",
            "items": [{"variant_id": variant.id, "quantity": 1}],
        },
    )
    assert cart_outside.status_code == 200
    assert cart_outside.json()["delivery_charge"] == "130.00"

    # 2 units = 2000.00 >= new 1500.00 threshold -> free delivery!
    cart_free = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "outside_dhaka",
            "items": [{"variant_id": variant.id, "quantity": 2}],
        },
    )
    assert cart_free.status_code == 200
    assert cart_free.json()["delivery_charge"] == "0.00"
    assert cart_free.json()["delivery_reason"] == "free"

    # 5) Updating soft-lock via /api/v1/admin/inventory/settings also invalidates settings cache
    inv_patch = await client.patch(
        "/api/v1/admin/inventory/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={"soft_lock_reserve_window_minutes": 45, "soft_lock_low_stock_threshold": 6},
    )
    assert inv_patch.status_code == 200

    admin_after_inv = await client.get("/api/v1/admin/settings")
    assert admin_after_inv.status_code == 200
    assert admin_after_inv.json()["soft_lock_reserve_window_minutes"] == 45
    assert admin_after_inv.json()["soft_lock_low_stock_threshold"] == 6
