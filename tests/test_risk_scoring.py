"""Unit and async DB/API integration tests for T17 risk scoring and stored assessments."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import ROLE_ADMIN, ROLE_OPERATOR
from models.category import Category
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from models.risk_assessment import RiskAssessment
from services.risk_service import (
    DEFAULT_RISK_CONFIG,
    RiskConfig,
    RiskSignalInput,
    calculate_risk_assessment,
    derive_trust_level,
    detect_district_mismatch,
)
from tests.conftest import make_admin

# Daytime in Asia/Dhaka: 06:00 UTC == 12:00 Dhaka (outside 00:00-05:00 window).
_DAYTIME_UTC = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
# Late night in Asia/Dhaka: 19:30 UTC == 01:30 Dhaka (inside 00:00-05:00 window).
_LATE_NIGHT_UTC = datetime(2026, 12, 28, 19, 30, tzinfo=UTC)
# Exactly 05:00 Asia/Dhaka: 23:00 UTC (outside 00:00-05:00 window).
_FIVE_AM_DHAKA_UTC = datetime(2026, 12, 28, 23, 0, tzinfo=UTC)


def _reason_codes(reasons: list[dict[str, object]]) -> set[str]:
    return {str(reason["code"]) for reason in reasons}


# ---------------------------------------------------------------------------
# Pure unit tests: base score, every PRD 6.5 signal, floors, caps, clamping
# ---------------------------------------------------------------------------


def test_base_score_low_band() -> None:
    result = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
        )
    )
    assert result.score == 20
    assert result.band == "Low"
    assert result.trust_level == "New"
    assert _reason_codes(result.reasons) == {"base_score"}
    assert all(isinstance(r["label"], str) and r["label"] for r in result.reasons)


def test_delivered_orders_delta_and_floor_and_lower_clamp() -> None:
    one_delivered = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=1,
        )
    )
    assert one_delivered.score == 5
    assert one_delivered.band == "Low"
    assert one_delivered.trust_level == "Trusted"

    # 5 delivered orders: raw delta capped at -30 floor; 20 - 30 = -10 -> clamped to 0.
    five_delivered = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=5,
            delivered_spend=Decimal("10000.00"),
        )
    )
    assert five_delivered.score == 0
    assert five_delivered.band == "Low"
    assert five_delivered.trust_level == "VIP"
    delivered_reason = next(r for r in five_delivered.reasons if r["code"] == "delivered_history")
    assert delivered_reason["points"] == -30

    # Verify the -30 floor (not -75) when combined with a +50 signal: 20 - 30 + 50 = 40.
    floor_check = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=5,
            returned_or_fake_orders_count=2,
        )
    )
    assert floor_check.score == 40
    assert floor_check.band == "Medium"


def test_returned_or_fake_orders_delta_and_cap() -> None:
    one_failed = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            returned_or_fake_orders_count=1,
        )
    )
    assert one_failed.score == 45
    assert one_failed.band == "Medium"

    # 5 failed orders -> capped at +50 (20 + 50 = 70 -> High).
    five_failed = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            returned_or_fake_orders_count=5,
        )
    )
    assert five_failed.score == 70
    assert five_failed.band == "High"
    assert five_failed.trust_level == "Flagged"
    failed_reason = next(
        r for r in five_failed.reasons if r["code"] == "returned_or_fake_history"
    )
    assert failed_reason["points"] == 50


def test_blacklist_override_sets_score_100_high() -> None:
    result = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("500.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=5,
            is_blacklisted=True,
        )
    )
    assert result.score == 100
    assert result.band == "High"
    assert result.trust_level == "Flagged"
    assert result.reasons == [
        {
            "code": "phone_blacklisted",
            "label": "Phone is blacklisted",
            "points": 100,
        }
    ]


def test_individual_prd_6_5_signals() -> None:
    # New customer + >= 10,000 (+15 -> 35 Medium)
    new_high = calculate_risk_assessment(
        RiskSignalInput(order_total=Decimal("10000.00"), created_at_utc=_DAYTIME_UTC)
    )
    assert new_high.score == 35
    assert "new_customer_high_value" in _reason_codes(new_high.reasons)

    # Trusted customer + >= 10,000 does NOT get new_customer_high_value
    trusted_high = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("10000.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=1,
        )
    )
    assert trusted_high.score == 5
    assert "new_customer_high_value" not in _reason_codes(trusted_high.reasons)

    # 3+ addresses in 30 days (+15 -> 35)
    multi_addr = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            distinct_addresses_30d=3,
        )
    )
    assert multi_addr.score == 35
    assert "phone_multi_address" in _reason_codes(multi_addr.reasons)

    # 3+ phones on same address (+15 -> 35)
    multi_phone_addr = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            distinct_phones_for_address=3,
        )
    )
    assert multi_phone_addr.score == 35
    assert "address_multi_phone" in _reason_codes(multi_phone_addr.reasons)

    # District mismatch (+20 -> 40)
    mismatch = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            district_mismatch=True,
        )
    )
    assert mismatch.score == 40
    assert "district_mismatch" in _reason_codes(mismatch.reasons)

    # High single-product quantity >= 5 (+20 -> 40)
    high_qty = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            max_single_product_qty=5,
            total_item_count=5,
        )
    )
    assert high_qty.score == 40
    assert "high_quantity" in _reason_codes(high_qty.reasons)

    # Late night (00:00-05:00 Asia/Dhaka) with 3+ items (+5 -> 25)
    late_night = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_LATE_NIGHT_UTC,
            total_item_count=3,
        )
    )
    assert late_night.score == 25
    assert "late_night_multi_item" in _reason_codes(late_night.reasons)

    # Late night with < 3 items or at 05:00 Dhaka does NOT trigger
    late_night_few = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_LATE_NIGHT_UTC,
            total_item_count=2,
        )
    )
    assert late_night_few.score == 20
    five_am = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_FIVE_AM_DHAKA_UTC,
            total_item_count=4,
        )
    )
    assert five_am.score == 20

    # 3+ phones on same IP in 24h (+15 -> 35)
    multi_ip = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            distinct_phones_for_ip_24h=3,
        )
    )
    assert multi_ip.score == 35
    assert "ip_multi_phone" in _reason_codes(multi_ip.reasons)

    # External delivery ratio < 70% (+25 -> 45), == 70% does not trigger
    low_ratio = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            external_delivery_ratio=Decimal("69.99"),
        )
    )
    assert low_ratio.score == 45
    assert low_ratio.external_ratio == Decimal("69.99")
    assert "low_external_ratio" in _reason_codes(low_ratio.reasons)

    ok_ratio = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            external_delivery_ratio=Decimal("70.00"),
        )
    )
    assert ok_ratio.score == 20
    assert "low_external_ratio" not in _reason_codes(ok_ratio.reasons)

    # Strict mode ON with no external record (+10 -> 30)
    strict_config = RiskConfig(strict_mode=True)
    strict_no_record = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            external_delivery_ratio=None,
        ),
        config=strict_config,
    )
    assert strict_no_record.score == 30
    assert "strict_mode_no_external_record" in _reason_codes(strict_no_record.reasons)

    # Duplicate override (+10 -> 30)
    dup_override = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("1500.00"),
            created_at_utc=_DAYTIME_UTC,
            duplicate_override=True,
        )
    )
    assert dup_override.score == 30
    assert "duplicate_override" in _reason_codes(dup_override.reasons)


def test_upper_score_clamping_to_100() -> None:
    result = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("15000.00"),
            created_at_utc=_LATE_NIGHT_UTC,
            returned_or_fake_orders_count=3,  # +50
            distinct_addresses_30d=4,  # +15
            distinct_phones_for_address=4,  # +15
            district_mismatch=True,  # +20
            max_single_product_qty=6,  # +20
            total_item_count=6,  # +5
            distinct_phones_for_ip_24h=4,  # +15
            external_delivery_ratio=Decimal("40.00"),  # +25
            duplicate_override=True,  # +10
        )
    )
    assert result.score == 100
    assert result.band == "High"


@pytest.mark.parametrize(
    ("base_score", "expected_band"),
    [
        (30, "Low"),
        (31, "Medium"),
        (65, "Medium"),
        (66, "High"),
    ],
)
def test_exact_band_boundaries(base_score: int, expected_band: str) -> None:
    cfg = RiskConfig(base_score=base_score)
    result = calculate_risk_assessment(
        RiskSignalInput(order_total=Decimal("1000.00"), created_at_utc=_DAYTIME_UTC),
        config=cfg,
    )
    assert result.score == base_score
    assert result.band == expected_band


def test_value_rules_thresholds_and_trust_exemptions() -> None:
    # 9,999.99 -> no value rule override
    below_10k = calculate_risk_assessment(
        RiskSignalInput(order_total=Decimal("9999.99"), created_at_utc=_DAYTIME_UTC)
    )
    assert below_10k.score == 20
    assert below_10k.band == "Low"
    assert "value_rule_medium" not in _reason_codes(below_10k.reasons)

    # 10,000.00 -> forced at least Medium for New (even if score alone is <= 30)
    low_score_cfg = RiskConfig(base_score=10, new_customer_high_value_points=10)
    at_10k_new = calculate_risk_assessment(
        RiskSignalInput(order_total=Decimal("10000.00"), created_at_utc=_DAYTIME_UTC),
        config=low_score_cfg,
    )
    assert at_10k_new.score == 20
    assert at_10k_new.band == "Medium"
    assert "value_rule_medium" in _reason_codes(at_10k_new.reasons)

    # 10,000.00 -> Trusted skips the 10k value rule override
    at_10k_trusted = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("10000.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=1,
        )
    )
    assert at_10k_trusted.score == 5
    assert at_10k_trusted.band == "Low"
    assert "value_rule_medium" not in _reason_codes(at_10k_trusted.reasons)

    # 10,000.00 -> VIP skips the 10k value rule override
    at_10k_vip = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("10000.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=3,
            delivered_spend=Decimal("40000.00"),
        )
    )
    assert at_10k_vip.score == 0
    assert at_10k_vip.band == "Low"
    assert "value_rule_medium" not in _reason_codes(at_10k_vip.reasons)

    # 30,000.00 -> forced High even for VIP with score 0
    at_30k_vip = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("30000.00"),
            created_at_utc=_DAYTIME_UTC,
            delivered_orders_count=4,
            delivered_spend=Decimal("60000.00"),
        )
    )
    assert at_30k_vip.score == 0
    assert at_30k_vip.band == "High"
    assert "value_rule_high" in _reason_codes(at_30k_vip.reasons)

    # Upward-only: 10,000.00 never lowers an already High score
    already_high = calculate_risk_assessment(
        RiskSignalInput(
            order_total=Decimal("12000.00"),
            created_at_utc=_DAYTIME_UTC,
            returned_or_fake_orders_count=2,  # +50
        )
    )
    assert already_high.score == 85  # 20 + 50 + 15
    assert already_high.band == "High"


def test_detect_district_mismatch_and_trust_levels() -> None:
    assert detect_district_mismatch("Chattogram", "Mirpur 11, Dhaka") is True
    assert detect_district_mismatch("Dhaka", "Agrabad, Chittagong") is True
    assert detect_district_mismatch("Sylhet", "Kolatoli, Cox's Bazar") is True

    assert detect_district_mismatch("Dhaka", "Mirpur 11, Dhaka") is False
    assert detect_district_mismatch("Chattogram", "Agrabad, Chittagong") is False
    assert detect_district_mismatch("Dhaka", "House 12, Road 4, Uttara") is False

    assert derive_trust_level(0, 0, Decimal("0.00"), False) == "New"
    assert derive_trust_level(1, 0, Decimal("2000.00"), False) == "Trusted"
    assert derive_trust_level(3, 0, Decimal("5000.00"), False) == "VIP"
    assert derive_trust_level(1, 0, Decimal("30000.00"), False) == "VIP"
    assert derive_trust_level(5, 2, Decimal("50000.00"), False) == "Flagged"
    assert derive_trust_level(5, 0, Decimal("50000.00"), True) == "Flagged"
    assert DEFAULT_RISK_CONFIG.base_score == 20


# ---------------------------------------------------------------------------
# Async DB / API integration tests
# ---------------------------------------------------------------------------


async def _seed_variant(
    db: AsyncSession,
    *,
    slug: str,
    price: str = "1200.00",
    offer_price: str | None = None,
    stock: int = 20,
) -> ProductVariant:
    category = Category(name=f"{slug} Cat", slug=f"{slug}-cat", is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name=f"{slug} Product",
        slug=slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        offer_price=Decimal(offer_price) if offer_price is not None else None,
        specs={},
        free_delivery=True,
        is_active=True,
    )
    db.add(product)
    await db.flush()
    variant = ProductVariant(
        product_id=product.id,
        sku=f"SKU-{slug}",
        options={},
        price=Decimal(price),
        stock=stock,
        track_stock=True,
        low_stock_alert=3,
        is_active=True,
    )
    db.add(variant)
    await db.flush()
    return variant


async def _login_admin(
    client: AsyncClient,
    db: AsyncSession,
    *,
    role: str,
    suffix: str,
) -> dict[str, str]:
    email = f"{role}-risk-{suffix}@aethertech.local"
    await make_admin(
        db,
        name=f"Risk {role}",
        email=email,
        password="AdminPass123!",
        role=role,
    )
    response = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": "AdminPass123!"},
    )
    assert response.status_code == 200
    return {"X-CSRF-Token": str(response.json()["csrf_token"])}


@pytest.mark.anyio
async def test_public_order_stores_single_risk_assessment_with_reasons(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    variant = await _seed_variant(db_session, slug="risk-public-order", price="1500.00")
    await db_session.commit()

    response = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "risk-public-order-1"},
        json={
            "name": "Risk Buyer",
            "phone": "01755551111",
            "district": "Chattogram",
            "thana": "Panchlaish",
            "address": "House 10, Mirpur, Dhaka",
            "delivery_zone": "outside_dhaka",
            "items": [{"variant_id": variant.id, "quantity": 5}],
        },
    )
    assert response.status_code == 201, response.text
    order_number = response.json()["order_number"]

    order = await db_session.scalar(select(Order).where(Order.order_number == order_number))
    assert order is not None

    count = await db_session.scalar(
        select(func.count(RiskAssessment.id)).where(RiskAssessment.order_id == order.id)
    )
    assert count == 1

    assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order.id)
    )
    assert assessment is not None
    # Base 20 + district mismatch 20 + high qty (>=5) 20 = 60 (+5 if test runs 00:00-05:00 Dhaka)
    assert assessment.score in (60, 65)
    assert assessment.band == "Medium"
    codes = _reason_codes(assessment.reasons)
    assert {"base_score", "district_mismatch", "high_quantity"}.issubset(codes)
    assert all(isinstance(r["label"], str) and r["label"] for r in assessment.reasons)


@pytest.mark.anyio
async def test_custom_order_and_edit_total_enforces_value_rules(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    # Product priced at 35,000 with offer_price 8,000 -> initial order total = 8,000 (Low band)
    # subtotal = 35,000, discount = 27,000, delivery = 0 -> total = 8,000
    variant = await _seed_variant(
        db_session,
        slug="risk-custom-edit",
        price="35000.00",
        offer_price="8000.00",
    )
    await db_session.commit()

    admin_headers = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="edit")
    created = await client.post(
        "/api/v1/admin/orders/custom",
        headers=admin_headers,
        json={
            "name": "Custom Risk Buyer",
            "phone": "01755552222",
            "district": "Dhaka",
            "thana": "Dhanmondi",
            "address": "House 5, Road 2, Dhaka",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant.id, "quantity": 1}],
        },
    )
    assert created.status_code == 201, created.text
    order_id = int(created.json()["id"])
    assert created.json()["total"] == "8000.00"

    count = await db_session.scalar(
        select(func.count(RiskAssessment.id)).where(RiskAssessment.order_id == order_id)
    )
    assert count == 1
    initial = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order_id)
    )
    assert initial is not None
    assert initial.score == 20
    assert initial.band == "Low"

    # Operator cannot edit discount or delivery_charge.
    operator_headers = await _login_admin(client, db_session, role=ROLE_OPERATOR, suffix="edit")
    forbidden_edit = await client.patch(
        f"/api/v1/admin/orders/{order_id}",
        headers=operator_headers,
        json={"discount": "20000.00"},
    )
    assert forbidden_edit.status_code == 403

    # Admin lowers discount to 20,000 -> total becomes 15,000 -> forced Medium band.
    admin_headers = await _login_admin(client, db_session, role=ROLE_ADMIN, suffix="edit-2")
    edit_to_15k = await client.patch(
        f"/api/v1/admin/orders/{order_id}",
        headers=admin_headers,
        json={"discount": "20000.00"},
    )
    assert edit_to_15k.status_code == 200, edit_to_15k.text
    assert edit_to_15k.json()["total"] == "15000.00"

    after_15k = await db_session.scalar(
        select(RiskAssessment)
        .where(RiskAssessment.order_id == order_id)
        .execution_options(populate_existing=True)
    )
    assert after_15k is not None
    assert after_15k.band == "Medium"
    assert "value_rule_medium" in _reason_codes(after_15k.reasons)

    # Admin lowers discount to 0 -> total becomes 35,000 -> forced High band.
    edit_to_35k = await client.patch(
        f"/api/v1/admin/orders/{order_id}",
        headers=admin_headers,
        json={"discount": "0.00"},
    )
    assert edit_to_35k.status_code == 200, edit_to_35k.text
    assert edit_to_35k.json()["total"] == "35000.00"

    after_35k = await db_session.scalar(
        select(RiskAssessment)
        .where(RiskAssessment.order_id == order_id)
        .execution_options(populate_existing=True)
    )
    assert after_35k is not None
    assert after_35k.band == "High"
    assert "value_rule_high" in _reason_codes(after_35k.reasons)
    assert "value_rule_medium" not in _reason_codes(after_35k.reasons)

    # Still exactly one RiskAssessment row for the order.
    final_count = await db_session.scalar(
        select(func.count(RiskAssessment.id)).where(RiskAssessment.order_id == order_id)
    )
    assert final_count == 1
