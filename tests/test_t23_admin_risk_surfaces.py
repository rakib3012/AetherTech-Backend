"""Tests for T23: Admin risk surfaces — badges, Delivery Trust, Action Queue, and Risk Alerts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN
from models.base import utc_now
from models.blacklist import BlacklistEntry
from models.customer import CustomerProfile
from models.fraud_check_cache import FraudCheckCache
from models.order import Order
from models.risk_assessment import RiskAssessment
from repositories.fraud_cache_repository import hash_phone_for_cache
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _login_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    actor_kind: str,
    email_prefix: str,
) -> int | None:
    if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        email = f"{email_prefix}-{actor_kind}@aethertech.local"
        admin = await make_admin(
            db_session,
            name=f"T23 {actor_kind}",
            email=email,
            password="RolePassword123!",
            role=actor_kind,
        )
        res = await client.post(
            "/api/v1/admin/auth/login",
            json={"email": email, "password": "RolePassword123!"},
        )
        assert res.status_code == 200
        return admin.id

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
        return None

    return None


async def _seed_order(
    db: AsyncSession,
    *,
    order_number: str,
    status: str = "Pending",
    total: str = "2500.00",
    phone: str = "01710000001",
    name: str = "T23 Customer",
    created_at: datetime | None = None,
    deleted_at: datetime | None = None,
    duplicate_of_id: int | None = None,
) -> Order:
    profile = await db.scalar(select(CustomerProfile).where(CustomerProfile.phone == phone))
    if profile is None:
        profile = CustomerProfile(phone=phone, name=name, opt_in=False)
        db.add(profile)
        await db.flush()

    ts = created_at or utc_now()
    amount = Decimal(total).quantize(Decimal("0.01"))
    order = Order(
        order_number=order_number,
        status=status,
        customer_profile_id=profile.id,
        user_id=None,
        name=name,
        phone=phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="House 10, Road 5",
        note=None,
        offers_opt_in=False,
        subtotal=amount,
        discount=Decimal("0.00"),
        delivery_charge=Decimal("0.00"),
        delivery_reason="free",
        total=amount,
        payment_method="cod",
        duplicate_of_id=duplicate_of_id,
        created_at=ts,
        updated_at=ts,
        deleted_at=deleted_at,
    )
    db.add(order)
    await db.flush()
    return order


async def _seed_assessment(
    db: AsyncSession,
    *,
    order_id: int,
    score: int,
    band: str,
    reasons: list[dict[str, Any]],
    external_ratio: str | None = None,
) -> RiskAssessment:
    row = RiskAssessment(
        order_id=order_id,
        score=score,
        band=band,
        reasons=reasons,
        external_ratio=Decimal(external_ratio) if external_ratio is not None else None,
    )
    db.add(row)
    await db.flush()
    return row


async def test_order_list_returns_stored_risk_fields_and_override_duplicate_badge(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="t23-list")

    normal_order = await _seed_order(
        db_session,
        order_number="AT-T23001",
        status="Pending",
        total="4500.00",
        phone="01720000001",
    )
    await _seed_assessment(
        db_session,
        order_id=normal_order.id,
        score=20,
        band="Low",
        reasons=[
            {"code": "base_score", "label": "Base risk score", "points": 20},
        ],
        external_ratio="88.50",
    )

    override_order = await _seed_order(
        db_session,
        order_number="AT-T23002",
        status="Pending",
        total="12500.00",
        phone="01720000001",
        duplicate_of_id=normal_order.id,
    )
    await _seed_assessment(
        db_session,
        order_id=override_order.id,
        score=75,
        band="High",
        reasons=[
            {"code": "base_score", "label": "Base risk score", "points": 20},
            {"code": "duplicate_override", "label": "Duplicate order override used", "points": 10},
            {
                "code": "low_external_ratio",
                "label": "External delivery ratio below 70%",
                "points": 25,
            },
        ],
        external_ratio="54.25",
    )

    no_assessment_order = await _seed_order(
        db_session,
        order_number="AT-T23003",
        status="Pending",
        total="1500.00",
        phone="01720000002",
    )
    await db_session.commit()

    res = await client.get("/api/v1/admin/orders?page=1&page_size=20")
    assert res.status_code == 200
    items_by_number = {item["order_number"]: item for item in res.json()["items"]}

    normal_item = items_by_number[normal_order.order_number]
    assert normal_item["risk_score"] == 20
    assert normal_item["risk_band"] == "Low"
    assert normal_item["risk_reasons"] == ["Base risk score"]
    assert normal_item["external_ratio"] == "88.50"
    assert normal_item["duplicate_of_id"] is None
    assert normal_item["duplicate_of_order_number"] is None

    override_item = items_by_number[override_order.order_number]
    assert override_item["risk_score"] == 75
    assert override_item["risk_band"] == "High"
    assert override_item["risk_reasons"] == [
        "Base risk score",
        "Duplicate order override used",
        "External delivery ratio below 70%",
    ]
    assert override_item["external_ratio"] == "54.25"
    assert override_item["duplicate_of_id"] == normal_order.id
    assert override_item["duplicate_of_order_number"] == normal_order.order_number

    plain_item = items_by_number[no_assessment_order.order_number]
    assert plain_item["risk_score"] is None
    assert plain_item["risk_band"] is None
    assert plain_item["risk_reasons"] == []
    assert plain_item["duplicate_of_id"] is None
    assert plain_item["duplicate_of_order_number"] is None


async def test_order_detail_returns_risk_assessment_and_delivery_trust(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin_id = await _login_actor(
        client, db_session, actor_kind=ROLE_ADMIN, email_prefix="t23-detail"
    )
    assert admin_id is not None

    phone = "01730000001"
    # Own history: 2 Delivered, 1 Returned, 1 Cancelled, 1 Fake, 1 soft-deleted Delivered
    await _seed_order(
        db_session,
        order_number="AT-DT0001",
        status="Delivered",
        total="10000.00",
        phone=phone,
    )
    await _seed_order(
        db_session,
        order_number="AT-DT0002",
        status="Delivered",
        total="5000.00",
        phone=phone,
    )
    await _seed_order(
        db_session,
        order_number="AT-DT0003",
        status="Returned",
        total="2000.00",
        phone=phone,
    )
    await _seed_order(
        db_session,
        order_number="AT-DT0004",
        status="Cancelled",
        total="1500.00",
        phone=phone,
    )
    await _seed_order(
        db_session,
        order_number="AT-DT0005",
        status="Fake",
        total="1000.00",
        phone=phone,
    )
    # Soft-deleted order must be ignored in delivery trust counts
    await _seed_order(
        db_session,
        order_number="AT-DT0DEL",
        status="Delivered",
        total="50000.00",
        phone=phone,
        deleted_at=utc_now(),
    )

    target_order = await _seed_order(
        db_session,
        order_number="AT-DT0006",
        status="Pending",
        total="8000.00",
        phone=phone,
    )
    await _seed_assessment(
        db_session,
        order_id=target_order.id,
        score=70,
        band="High",
        reasons=[
            {"code": "base_score", "label": "Base risk score", "points": 20},
            {
                "code": "returned_or_fake_history",
                "label": "2 earlier returned or fake order(s)",
                "points": 50,
            },
        ],
        external_ratio="60.00",
    )

    # Seed DB fraud_check_cache (no live HTTP call should occur)
    db_session.add(
        FraudCheckCache(
            phone_hash=hash_phone_for_cache(phone),
            result={
                "total_parcels": 10,
                "delivered_parcels": 6,
                "cancelled_parcels": 4,
                "delivery_ratio": "60.00",
                "provider_name": "test_provider",
                "checked_at": utc_now().isoformat(),
            },
            fetched_at=utc_now(),
        )
    )
    # Seed blacklist entry
    db_session.add(
        BlacklistEntry(
            phone=phone,
            is_whitelisted=False,
            reason="Repeat fake orders",
            added_by=admin_id,
        )
    )
    await db_session.commit()

    res = await client.get(f"/api/v1/admin/orders/{target_order.id}")
    assert res.status_code == 200
    body = res.json()

    ra = body["risk_assessment"]
    assert ra is not None
    assert ra["score"] == 70
    assert ra["band"] == "High"
    assert ra["external_ratio"] == "60.00"
    assert ra["reasons"] == [
        {"code": "base_score", "label": "Base risk score", "points": 20},
        {
            "code": "returned_or_fake_history",
            "label": "2 earlier returned or fake order(s)",
            "points": 50,
        },
    ]

    dt = body["delivery_trust"]
    assert dt is not None
    # 6 non-deleted orders total (2 Delivered, 1 Returned, 1 Cancelled, 1 Fake, 1 Pending)
    assert dt["total_orders"] == 6
    assert dt["delivered_count"] == 2
    assert dt["returned_count"] == 1
    assert dt["cancelled_count"] == 1
    assert dt["fake_count"] == 1
    # 2 / (2 + 1) = 66.67%
    assert dt["own_delivery_ratio"] == "66.67"
    assert dt["external_ratio"] == "60.00"
    assert dt["external_total_parcels"] == 10
    assert dt["external_delivered_parcels"] == 6
    assert dt["external_cancelled_parcels"] == 4
    assert dt["external_provider_status"] == "cached"
    assert dt["is_blacklisted"] is True
    assert dt["is_whitelisted"] is False
    assert dt["customer_segment"] == "Flagged"

    # Also verify whitelisted + unavailable provider fallback on a second phone
    phone_wl = "01730000002"
    wl_order = await _seed_order(
        db_session,
        order_number="AT-DT0007",
        status="Pending",
        total="3000.00",
        phone=phone_wl,
    )
    await _seed_assessment(
        db_session,
        order_id=wl_order.id,
        score=20,
        band="Low",
        reasons=[
            {"code": "base_score", "label": "Base risk score", "points": 20},
            {
                "code": "fraud_provider_failed_open",
                "label": "Fraud provider unavailable; fell back to internal risk score.",
                "points": 0,
            },
        ],
    )
    db_session.add(
        BlacklistEntry(
            phone=phone_wl,
            is_whitelisted=True,
            reason="Verified corporate buyer",
            added_by=admin_id,
        )
    )
    await db_session.commit()

    wl_res = await client.get(f"/api/v1/admin/orders/{wl_order.id}")
    assert wl_res.status_code == 200
    wl_dt = wl_res.json()["delivery_trust"]
    assert wl_dt["total_orders"] == 1
    assert wl_dt["own_delivery_ratio"] is None
    assert wl_dt["external_provider_status"] == "unavailable"
    assert wl_dt["is_blacklisted"] is False
    assert wl_dt["is_whitelisted"] is True
    assert wl_dt["customer_segment"] == "Trusted"


async def test_dashboard_action_queue_and_risk_alerts_match_orders_table(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin_id = await _login_actor(
        client, db_session, actor_kind=ROLE_ADMIN, email_prefix="t23-dash"
    )
    assert admin_id is not None

    now = datetime.now(UTC)

    # 1) Pending 11h ago, Tk 9,999 -> NOT >12h, NOT >=10,000
    o_11h = await _seed_order(
        db_session,
        order_number="AT-AQ0001",
        status="Pending",
        total="9999.00",
        phone="01740000001",
        created_at=now - timedelta(hours=11),
    )
    await _seed_assessment(
        db_session,
        order_id=o_11h.id,
        score=20,
        band="Low",
        reasons=[{"code": "base_score", "label": "Base risk score", "points": 20}],
    )

    # 2) Pending 13h ago, Tk 10,000, High risk:
    #    IN pending_over_12h, IN high_value (no admin approval), IN high_risk
    o_13h = await _seed_order(
        db_session,
        order_number="AT-AQ0002",
        status="Pending",
        total="10000.00",
        phone="01740000002",
        created_at=now - timedelta(hours=13),
    )
    await _seed_assessment(
        db_session,
        order_id=o_13h.id,
        score=72,
        band="High",
        reasons=[{"code": "base_score", "label": "Base risk score", "points": 20}],
    )

    # 3) Pending 26h ago (yesterday!), Tk 35,000, High risk, duplicate of o_11h:
    #    IN pending_over_12h (oldest first), high_value (admin approval), high_risk, duplicate
    o_26h = await _seed_order(
        db_session,
        order_number="AT-AQ0003",
        status="Pending",
        total="35000.00",
        phone="01740000003",
        created_at=now - timedelta(hours=26),
        duplicate_of_id=o_11h.id,
    )
    await _seed_assessment(
        db_session,
        order_id=o_26h.id,
        score=85,
        band="High",
        reasons=[{"code": "value_rule_high", "label": "Forced High band", "points": 0}],
    )

    # 4) Hold 20h ago, Tk 30,000, Medium risk, duplicate of o_13h:
    #    NOT in pending_over_12h (Hold), IN high_value (admin approval), IN duplicate
    o_hold = await _seed_order(
        db_session,
        order_number="AT-AQ0004",
        status="Hold",
        total="30000.00",
        phone="01740000004",
        created_at=now - timedelta(hours=20),
        duplicate_of_id=o_13h.id,
    )
    await _seed_assessment(
        db_session,
        order_id=o_hold.id,
        score=50,
        band="Medium",
        reasons=[{"code": "base_score", "label": "Base risk score", "points": 20}],
    )

    # 5) Soft-deleted Pending 30h ago, Tk 40,000, High risk, duplicate -> MUST BE EXCLUDED
    o_del = await _seed_order(
        db_session,
        order_number="AT-AQ0DEL",
        status="Pending",
        total="40000.00",
        phone="01740000005",
        created_at=now - timedelta(hours=30),
        deleted_at=now,
        duplicate_of_id=o_11h.id,
    )
    await _seed_assessment(
        db_session,
        order_id=o_del.id,
        score=90,
        band="High",
        reasons=[{"code": "base_score", "label": "Base risk score", "points": 20}],
    )

    # 6) Completed/Confirmed orders >= 12h & >= 10,000 & High risk -> MUST BE EXCLUDED
    o_done = await _seed_order(
        db_session,
        order_number="AT-AQ0006",
        status="Delivered",
        total="50000.00",
        phone="01740000006",
        created_at=now - timedelta(hours=40),
        duplicate_of_id=o_11h.id,
    )
    await _seed_assessment(
        db_session,
        order_id=o_done.id,
        score=88,
        band="High",
        reasons=[{"code": "base_score", "label": "Base risk score", "points": 20}],
    )

    # 7) Fake blacklist suggestions:
    #    - phone A: 2 Fake orders, NOT blacklisted -> COUNTS (1)
    #    - phone B: 2 Fake orders, ALREADY blacklisted -> EXCLUDED
    #    - phone C: 1 Fake order -> EXCLUDED (< 2)
    for idx in range(2):
        await _seed_order(
            db_session,
            order_number=f"AT-FK00A{idx}",
            status="Fake",
            total="1000.00",
            phone="01750000001",
            created_at=now - timedelta(hours=5),
        )
    for idx in range(2):
        await _seed_order(
            db_session,
            order_number=f"AT-FK00B{idx}",
            status="Fake",
            total="1000.00",
            phone="01750000002",
            created_at=now - timedelta(hours=5),
        )
    db_session.add(
        BlacklistEntry(
            phone="01750000002",
            is_whitelisted=False,
            reason="Already blocked",
            added_by=admin_id,
        )
    )
    await _seed_order(
        db_session,
        order_number="AT-FK00C0",
        status="Fake",
        total="1000.00",
        phone="01750000003",
        created_at=now - timedelta(hours=5),
    )
    await db_session.commit()

    # Request range=today: action_queue and risk_alerts must STILL include yesterday's 26h order!
    res = await client.get("/api/v1/admin/dashboard?range=today")
    assert res.status_code == 200
    body = res.json()

    aq = body["action_queue"]
    assert aq["pending_over_12h_count"] == 2
    assert [o["order_number"] for o in aq["pending_over_12h_orders"]] == [
        "AT-AQ0003",  # 26h ago (oldest first)
        "AT-AQ0002",  # 13h ago
    ]
    assert aq["pending_over_12h_orders"][0]["age_hours"] >= 26
    assert aq["pending_over_12h_orders"][0]["requires_admin_approval"] is True
    assert aq["pending_over_12h_orders"][0]["risk_score"] == 85
    assert aq["pending_over_12h_orders"][0]["risk_band"] == "High"
    assert aq["pending_over_12h_orders"][1]["requires_admin_approval"] is False

    assert aq["high_value_pending_count"] == 3
    assert [o["order_number"] for o in aq["high_value_pending_orders"]] == [
        "AT-AQ0003",  # 35,000
        "AT-AQ0004",  # 30,000
        "AT-AQ0002",  # 10,000
    ]
    assert aq["high_value_pending_orders"][0]["requires_admin_approval"] is True
    assert aq["high_value_pending_orders"][1]["requires_admin_approval"] is True
    assert aq["high_value_pending_orders"][2]["requires_admin_approval"] is False

    alerts = body["risk_alerts"]
    assert alerts["high_risk_pending_count"] == 2
    assert "critical_risk_pending_count" not in alerts
    assert alerts["duplicate_pending_count"] == 2
    assert alerts["fake_blacklist_suggestions_count"] == 1


@pytest.mark.parametrize(
    ("actor_kind", "expected_status", "expect_cash"),
    [
        (ROLE_SUPER_ADMIN, 200, True),
        (ROLE_ADMIN, 200, True),
        (ROLE_OPERATOR, 200, False),
        ("customer", 401, None),
        ("anonymous", 401, None),
    ],
)
async def test_rbac_dashboard_action_queue_and_risk_alerts(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
    expect_cash: bool | None,
) -> None:
    await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix="t23-rbac",
    )
    res = await client.get("/api/v1/admin/dashboard?range=today")
    assert res.status_code == expected_status

    if expected_status == 200:
        body = res.json()
        assert "action_queue" in body
        assert "risk_alerts" in body
        assert body["action_queue"]["pending_over_12h_count"] == 0
        assert body["risk_alerts"]["high_risk_pending_count"] == 0
        if expect_cash:
            assert body["cash"] is not None
        else:
            assert body["cash"] is None
