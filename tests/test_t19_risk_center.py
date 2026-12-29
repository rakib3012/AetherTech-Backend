"""T19 Risk Center tests: RBAC, CSRF, blacklist/whitelist, fake suggestions, rules, order hooks."""

from __future__ import annotations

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
from models.blacklist import BlacklistEntry
from models.category import Category
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from models.risk_assessment import RiskAssessment
from models.stock_reservation import StockReservation
from services.inventory_service import get_available_stock_map
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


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


async def _make_product_variant(
    db: AsyncSession,
    *,
    slug: str,
    stock: int,
    price: str = "1200.00",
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


async def _place_public_order(
    client: AsyncClient,
    *,
    variant_id: int,
    phone: str,
    idempotency_key: str,
    name: str = "Test Buyer",
    qty: int = 1,
    duplicate_override: bool = False,
) -> dict[str, object]:
    res = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": idempotency_key},
        json={
            "name": name,
            "phone": phone,
            "district": "Dhaka",
            "thana": "Dhanmondi",
            "address": "House 12, Road 4, Dhanmondi",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": qty}],
            "duplicate_override": duplicate_override,
        },
    )
    assert res.status_code == 201, res.text
    return dict(res.json())


# ---------------------------------------------------------------------------
# 1. 5-Actor RBAC & CSRF Tests for Every Risk Center Endpoint
# ---------------------------------------------------------------------------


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
async def test_risk_customer_block_get_endpoints_rbac(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_key: str,
    expected_status: int,
) -> None:
    actors = await _setup_actors(client, db_session)
    _, cookies = actors[actor_key]
    for path in (
        "/api/v1/admin/risk/blacklist",
        "/api/v1/admin/risk/whitelist",
        "/api/v1/admin/risk/blacklist-suggestions",
    ):
        res = await client.get(path, cookies=cookies)
        assert res.status_code == expected_status, f"{actor_key} -> {path}: {res.text}"


@pytest.mark.parametrize(
    ("actor_key", "expected_status"),
    [
        ("super_admin", 201),
        ("admin", 201),
        ("operator", 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_risk_blacklist_and_whitelist_post_rbac_and_csrf(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_key: str,
    expected_status: int,
) -> None:
    actors = await _setup_actors(client, db_session)
    csrf, cookies = actors[actor_key]
    headers = {CSRF_HEADER_NAME: csrf} if csrf else {}

    for idx, path in enumerate(
        ("/api/v1/admin/risk/blacklist", "/api/v1/admin/risk/whitelist")
    ):
        res = await client.post(
            path,
            cookies=cookies,
            headers=headers,
            json={"phone": f"0171000000{idx}", "reason": "RBAC verification"},
        )
        assert res.status_code == expected_status, f"{actor_key} -> {path}: {res.text}"

    if actor_key == "super_admin":
        no_csrf = await client.post(
            "/api/v1/admin/risk/blacklist",
            cookies=cookies,
            json={"phone": "01710000099", "reason": "Missing CSRF"},
        )
        assert no_csrf.status_code == 403


@pytest.mark.parametrize(
    ("actor_key", "expected_status"),
    [
        ("super_admin", 204),
        ("admin", 204),
        ("operator", 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_risk_blacklist_and_whitelist_delete_rbac_and_csrf(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_key: str,
    expected_status: int,
) -> None:
    actors = await _setup_actors(client, db_session)
    sa_csrf, sa_cookies = actors["super_admin"]

    bl = await client.post(
        "/api/v1/admin/risk/blacklist",
        cookies=sa_cookies,
        headers={CSRF_HEADER_NAME: sa_csrf},
        json={"phone": "01720000001", "reason": "Repeated fake"},
    )
    wl = await client.post(
        "/api/v1/admin/risk/whitelist",
        cookies=sa_cookies,
        headers={CSRF_HEADER_NAME: sa_csrf},
        json={"phone": "01720000002", "reason": "Trusted buyer"},
    )
    assert bl.status_code == 201 and wl.status_code == 201
    bl_id = bl.json()["id"]
    wl_id = wl.json()["id"]

    csrf, cookies = actors[actor_key]
    headers = {CSRF_HEADER_NAME: csrf} if csrf else {}

    if actor_key == "super_admin":
        no_csrf = await client.delete(
            f"/api/v1/admin/risk/blacklist/{bl_id}",
            cookies=cookies,
        )
        assert no_csrf.status_code == 403

    res_bl = await client.delete(
        f"/api/v1/admin/risk/blacklist/{bl_id}",
        cookies=cookies,
        headers=headers,
    )
    res_wl = await client.delete(
        f"/api/v1/admin/risk/whitelist/{wl_id}",
        cookies=cookies,
        headers=headers,
    )
    assert res_bl.status_code == expected_status, res_bl.text
    assert res_wl.status_code == expected_status, res_wl.text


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
async def test_risk_flagged_orders_rbac(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_key: str,
    expected_status: int,
) -> None:
    actors = await _setup_actors(client, db_session)
    _, cookies = actors[actor_key]
    res = await client.get("/api/v1/admin/risk/flagged-orders", cookies=cookies)
    assert res.status_code == expected_status, res.text


@pytest.mark.parametrize(
    ("actor_key", "expected_get", "expected_patch"),
    [
        ("super_admin", 200, 200),
        ("admin", 403, 403),
        ("operator", 403, 403),
        ("customer", 401, 401),
        ("anonymous", 401, 401),
    ],
)
async def test_risk_rules_rbac_and_csrf(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_key: str,
    expected_get: int,
    expected_patch: int,
) -> None:
    actors = await _setup_actors(client, db_session)
    csrf, cookies = actors[actor_key]
    headers = {CSRF_HEADER_NAME: csrf} if csrf else {}

    res_get = await client.get("/api/v1/admin/risk/rules", cookies=cookies)
    assert res_get.status_code == expected_get, res_get.text

    res_patch = await client.patch(
        "/api/v1/admin/risk/rules",
        cookies=cookies,
        headers=headers,
        json={"base_score": 25},
    )
    assert res_patch.status_code == expected_patch, res_patch.text

    if actor_key == "super_admin":
        no_csrf = await client.patch(
            "/api/v1/admin/risk/rules",
            cookies=cookies,
            json={"base_score": 22},
        )
        assert no_csrf.status_code == 403


# ---------------------------------------------------------------------------
# 2. Blacklisted Phone Order: Neutral 201, Score 100 High, Zero Stock Hold
# ---------------------------------------------------------------------------


async def test_blacklisted_phone_order_gets_neutral_201_score_100_and_no_stock_hold(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(client, db_session)
    sa_csrf, sa_cookies = actors["super_admin"]

    variant = await _make_product_variant(db_session, slug="limited-gpu", stock=1, price="1500.00")

    add_res = await client.post(
        "/api/v1/admin/risk/blacklist",
        cookies=sa_cookies,
        headers={CSRF_HEADER_NAME: sa_csrf},
        json={"phone": "+8801733333333", "reason": "Confirmed fraud ring"},
    )
    assert add_res.status_code == 201
    assert add_res.json()["phone"] == "01733333333"

    order_payload = await _place_public_order(
        client,
        variant_id=variant.id,
        phone="01733333333",
        idempotency_key="t19-blacklisted-order-1",
    )
    assert order_payload["status"] == "Pending"
    order_number = str(order_payload["order_number"])

    order = await db_session.scalar(select(Order).where(Order.order_number == order_number))
    assert order is not None

    assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order.id)
    )
    assert assessment is not None
    assert assessment.score == 100
    assert assessment.band == "High"
    assert any(r.get("code") == "phone_blacklisted" for r in assessment.reasons)

    reservations = (
        await db_session.scalars(
            select(StockReservation).where(StockReservation.order_id == order.id)
        )
    ).all()
    assert reservations == []

    available_map = await get_available_stock_map(db_session, [variant.id])
    assert available_map[variant.id] == 1

    flagged_res = await client.get(
        "/api/v1/admin/risk/flagged-orders?band=High",
        cookies=sa_cookies,
    )
    assert flagged_res.status_code == 200
    flagged_data = flagged_res.json()
    assert flagged_data["total"] == 1
    assert flagged_data["items"][0]["order_number"] == order_number
    assert flagged_data["items"][0]["score"] == 100
    assert flagged_data["items"][0]["band"] == "High"


# ---------------------------------------------------------------------------
# 3. Whitelisted Phone Order & Blacklist/Whitelist Audit Logs
# ---------------------------------------------------------------------------


async def test_blacklist_and_whitelist_audit_logs_and_whitelist_order_scoring(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(client, db_session)
    sa_csrf, sa_cookies = actors["super_admin"]
    headers = {CSRF_HEADER_NAME: sa_csrf}

    bl_add = await client.post(
        "/api/v1/admin/risk/blacklist",
        cookies=sa_cookies,
        headers=headers,
        json={"phone": "01744444444", "reason": "Suspicious returns"},
    )
    assert bl_add.status_code == 201
    bl_id = bl_add.json()["id"]

    bl_del = await client.delete(
        f"/api/v1/admin/risk/blacklist/{bl_id}",
        cookies=sa_cookies,
        headers=headers,
    )
    assert bl_del.status_code == 204

    wl_add = await client.post(
        "/api/v1/admin/risk/whitelist",
        cookies=sa_cookies,
        headers=headers,
        json={"phone": "01755555555", "reason": "Corporate repeat client"},
    )
    assert wl_add.status_code == 201
    wl_id = wl_add.json()["id"]

    # Whitelisted phone places a Tk 12,000 order: treated as Trusted so no Medium value override.
    variant = await _make_product_variant(db_session, slug="wl-monitor", stock=5, price="12000.00")
    order_payload = await _place_public_order(
        client,
        variant_id=variant.id,
        phone="01755555555",
        idempotency_key="t19-whitelisted-order-1",
    )
    order = await db_session.scalar(
        select(Order).where(Order.order_number == str(order_payload["order_number"]))
    )
    assert order is not None
    assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order.id)
    )
    assert assessment is not None
    reason_codes = {r.get("code") for r in assessment.reasons}
    assert "phone_whitelisted" in reason_codes
    assert "value_rule_medium" not in reason_codes

    wl_del = await client.delete(
        f"/api/v1/admin/risk/whitelist/{wl_id}",
        cookies=sa_cookies,
        headers=headers,
    )
    assert wl_del.status_code == 204

    audit_actions = set(
        (
            await db_session.scalars(
                select(AuditLog.action).where(
                    AuditLog.action.in_(
                        (
                            "risk.blacklist_added",
                            "risk.blacklist_removed",
                            "risk.whitelist_added",
                            "risk.whitelist_removed",
                        )
                    )
                )
            )
        ).all()
    )
    assert audit_actions == {
        "risk.blacklist_added",
        "risk.blacklist_removed",
        "risk.whitelist_added",
        "risk.whitelist_removed",
    }


# ---------------------------------------------------------------------------
# 4. Fake Count Blacklist Suggestions & Threshold Configuration
# ---------------------------------------------------------------------------


async def test_fake_blacklist_suggestions_threshold_and_removal_after_blacklist(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(client, db_session)
    sa_csrf, sa_cookies = actors["super_admin"]
    headers = {CSRF_HEADER_NAME: sa_csrf}

    v1 = await _make_product_variant(db_session, slug="fake-item-1", stock=10, price="500.00")
    v2 = await _make_product_variant(db_session, slug="fake-item-2", stock=10, price="500.00")
    v3 = await _make_product_variant(db_session, slug="fake-item-3", stock=10, price="500.00")

    target_phone = "01766666666"

    async def _create_and_mark_fake(variant_id: int, key: str, buyer_name: str) -> None:
        created = await _place_public_order(
            client,
            variant_id=variant_id,
            phone=target_phone,
            idempotency_key=key,
            name=buyer_name,
        )
        order = await db_session.scalar(
            select(Order).where(Order.order_number == str(created["order_number"]))
        )
        assert order is not None
        mark_res = await client.post(
            f"/api/v1/admin/orders/{order.id}/status",
            cookies=sa_cookies,
            headers=headers,
            json={"status": "Fake", "note": "Fake order confirmed"},
        )
        assert mark_res.status_code == 200, mark_res.text

    await _create_and_mark_fake(v1.id, "t19-fake-1", "Fake Buyer One")
    await _create_and_mark_fake(v2.id, "t19-fake-2", "Fake Buyer Two")

    sug_res = await client.get("/api/v1/admin/risk/blacklist-suggestions", cookies=sa_cookies)
    assert sug_res.status_code == 200
    sug_data = sug_res.json()
    assert sug_data["threshold"] == 2
    assert len(sug_data["items"]) == 1
    assert sug_data["items"][0]["phone"] == target_phone
    assert sug_data["items"][0]["fake_count"] == 2
    assert sug_data["items"][0]["latest_name"] == "Fake Buyer Two"

    # Raise threshold to 3 -> phone disappears from suggestions until a 3rd Fake order.
    patch_res = await client.patch(
        "/api/v1/admin/risk/rules",
        cookies=sa_cookies,
        headers=headers,
        json={"fake_blacklist_threshold": 3},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["fake_blacklist_threshold"] == 3

    sug_after_raise = await client.get(
        "/api/v1/admin/risk/blacklist-suggestions",
        cookies=sa_cookies,
    )
    assert sug_after_raise.status_code == 200
    assert sug_after_raise.json()["threshold"] == 3
    assert sug_after_raise.json()["items"] == []

    # 3rd Fake order -> surfaces again.
    await _create_and_mark_fake(v3.id, "t19-fake-3", "Fake Buyer Three")
    sug_after_third = await client.get(
        "/api/v1/admin/risk/blacklist-suggestions",
        cookies=sa_cookies,
    )
    assert sug_after_third.status_code == 200
    assert len(sug_after_third.json()["items"]) == 1
    assert sug_after_third.json()["items"][0]["fake_count"] == 3

    # Blacklisting the phone removes it from suggestions.
    bl_res = await client.post(
        "/api/v1/admin/risk/blacklist",
        cookies=sa_cookies,
        headers=headers,
        json={"phone": target_phone, "reason": "3 fake orders"},
    )
    assert bl_res.status_code == 201
    entry = await db_session.scalar(
        select(BlacklistEntry).where(BlacklistEntry.phone == target_phone)
    )
    assert entry is not None and entry.is_whitelisted is False

    sug_after_bl = await client.get(
        "/api/v1/admin/risk/blacklist-suggestions",
        cookies=sa_cookies,
    )
    assert sug_after_bl.status_code == 200
    assert sug_after_bl.json()["items"] == []


# ---------------------------------------------------------------------------
# 5. Updating Risk Rules Affects Subsequent Orders & Writes Audit Log
# ---------------------------------------------------------------------------


async def test_updating_risk_rules_affects_subsequent_orders_and_writes_audit_log(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await _setup_actors(client, db_session)
    sa_csrf, sa_cookies = actors["super_admin"]
    headers = {CSRF_HEADER_NAME: sa_csrf}

    patch_res = await client.patch(
        "/api/v1/admin/risk/rules",
        cookies=sa_cookies,
        headers=headers,
        json={"base_score": 45, "low_band_max": 25, "medium_band_max": 60},
    )
    assert patch_res.status_code == 200, patch_res.text
    rules = patch_res.json()
    assert rules["base_score"] == 45
    assert rules["low_band_max"] == 25
    assert rules["medium_band_max"] == 60

    variant = await _make_product_variant(
        db_session,
        slug="rules-test-item",
        stock=5,
        price="800.00",
    )
    created = await _place_public_order(
        client,
        variant_id=variant.id,
        phone="01777777777",
        idempotency_key="t19-rules-order-1",
    )
    order = await db_session.scalar(
        select(Order).where(Order.order_number == str(created["order_number"]))
    )
    assert order is not None
    assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order.id)
    )
    assert assessment is not None
    assert assessment.score == 45
    assert assessment.band == "Medium"

    audit_entry = await db_session.scalar(
        select(AuditLog).where(AuditLog.action == "risk.rules_updated")
    )
    assert audit_entry is not None
    assert audit_entry.before is not None
    assert audit_entry.after is not None
    assert audit_entry.before["base_score"] == 20
    assert audit_entry.after["base_score"] == 45
