"""Tests for T22 public guest order tracking endpoint and service logic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS
from models.consignment import Consignment
from models.customer import CustomerProfile
from models.order import Order
from models.order_history import OrderStatusHistory
from services.order_service import TRACK_ORDER_NOT_FOUND_MESSAGE, mask_customer_name


async def _seed_order(
    db: AsyncSession,
    *,
    order_number: str = "AT-TRK22001",
    name: str = "Rakibuzzaman Rakib",
    phone: str = "01712345678",
    status: str = "Pending",
    total: Decimal = Decimal("2460.00"),
    history_statuses: list[str] | None = None,
    with_consignment: bool = False,
    courier: str = "steadfast",
    tracking_code: str | None = "SF-TRK-998877",
    deleted_at: datetime | None = None,
) -> Order:
    """Create a CustomerProfile, Order, status history, and optional Consignment."""
    profile = CustomerProfile(phone=phone, name=name, opt_in=False)
    db.add(profile)
    await db.flush()

    base_time = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    subtotal = total - Decimal("60.00")
    order = Order(
        order_number=order_number,
        status=status,
        customer_profile_id=profile.id,
        name=name,
        phone=phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="House 42, Road 9/A, Secret Apartment 5B",
        note="Internal sensitive delivery note",
        offers_opt_in=False,
        subtotal=subtotal,
        discount=Decimal("0.00"),
        delivery_charge=Decimal("60.00"),
        delivery_reason="zone_rate",
        total=total,
        payment_method="cod",
        created_at=base_time,
        updated_at=base_time,
        deleted_at=deleted_at,
    )
    db.add(order)
    await db.flush()

    statuses = history_statuses if history_statuses is not None else ["Pending"]
    prev: str | None = None
    for idx, to_status in enumerate(statuses):
        db.add(
            OrderStatusHistory(
                order_id=order.id,
                from_status=prev,
                to_status=to_status,
                note=f"Moved to {to_status}",
                created_at=base_time + timedelta(hours=idx),
            )
        )
        prev = to_status

    if with_consignment:
        db.add(
            Consignment(
                order_id=order.id,
                courier=courier,
                consignment_id=f"CID-{order_number}",
                tracking_code=tracking_code,
                raw_status="in_review",
                mapped_status="Sent to courier",
                cod_amount=total,
            )
        )

    await db.commit()
    await db.refresh(order)
    return order


def test_mask_customer_name_rules() -> None:
    """Verify word-level customer name masking edge cases."""
    assert mask_customer_name("Rakibuzzaman Rakib") == "Ra*** Ra***"
    assert mask_customer_name("MD Ali") == "M*** Al***"
    assert mask_customer_name("A B") == "* *"
    assert mask_customer_name("   ") == "Customer"
    assert mask_customer_name("   Sadia   Islam  ") == "Sa*** Is***"


@pytest.mark.anyio
async def test_track_order_valid_progression_and_privacy(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Valid pair returns 200, masked name, COD amount, timeline, courier info, and no PII."""
    await _seed_order(
        db_session,
        order_number="AT-DELIV001",
        name="Rakibuzzaman Rakib",
        phone="01712345678",
        status="Delivered",
        total=Decimal("3560.00"),
        history_statuses=[
            "Pending",
            "Confirmed",
            "Sent to courier",
            "Shipped",
            "Delivered",
        ],
        with_consignment=True,
        courier="steadfast",
        tracking_code="SF-TRK-112233",
    )

    resp = await client.get(
        "/api/v1/orders/track",
        params={"order_number": "AT-DELIV001", "phone": "01712345678"},
    )
    assert resp.status_code == 200
    body = resp.json()
    raw_text = resp.text

    assert body["order_number"] == "AT-DELIV001"
    assert body["status"] == "Delivered"
    assert body["status_label"] == "Delivered"
    assert body["masked_name"] == "Ra*** Ra***"
    assert Decimal(body["cod_amount"]) == Decimal("3560.00")
    assert body["courier_name"] == "Steadfast"
    assert body["tracking_code"] == "SF-TRK-112233"
    assert body["placed_at"] is not None

    timeline = body["timeline"]
    assert [step["key"] for step in timeline] == [
        "placed",
        "confirmed",
        "handed_to_courier",
        "in_transit",
        "delivered",
    ]
    assert [step["label"] for step in timeline] == [
        "Placed",
        "Confirmed",
        "Handed to courier",
        "In transit",
        "Delivered",
    ]
    assert all(step["completed"] is True for step in timeline)
    assert [step["current"] for step in timeline] == [False, False, False, False, True]
    assert all(step["timestamp"] is not None for step in timeline)

    # Privacy checks: no raw PII, address, district/thana, notes, or risk fields leaked.
    for forbidden in (
        "Rakibuzzaman",
        "01712345678",
        "Secret Apartment",
        "Dhanmondi",
        "Internal sensitive delivery note",
        "risk_score",
        "risk_band",
    ):
        assert forbidden not in raw_text


@pytest.mark.anyio
async def test_track_order_in_progress_without_consignment(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Confirmed order shows Placed + Confirmed completed, remaining steps pending, no courier."""
    await _seed_order(
        db_session,
        order_number="AT-CONF0001",
        name="MD Ali",
        phone="01812345678",
        status="Confirmed",
        history_statuses=["Pending", "Confirmed"],
        with_consignment=False,
    )

    resp = await client.get(
        "/api/v1/orders/track",
        params={"order_number": "AT-CONF0001", "phone": "01812345678"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["masked_name"] == "M*** Al***"
    assert body["status_label"] == "Confirmed"
    assert body["courier_name"] is None
    assert body["tracking_code"] is None

    timeline = body["timeline"]
    assert [step["completed"] for step in timeline] == [True, True, False, False, False]
    assert [step["current"] for step in timeline] == [False, True, False, False, False]
    assert timeline[0]["timestamp"] is not None
    assert timeline[1]["timestamp"] is not None
    assert timeline[2]["timestamp"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("exc_status", "expected_key", "expected_label", "history"),
    [
        ("Hold", "hold", "Hold", ["Pending", "Hold"]),
        ("Cancelled", "cancelled", "Cancelled", ["Pending", "Confirmed", "Cancelled"]),
        (
            "Returned",
            "returned",
            "Returned",
            ["Pending", "Confirmed", "Sent to courier", "Shipped", "Returned"],
        ),
    ],
)
async def test_track_order_exception_statuses(
    client: AsyncClient,
    db_session: AsyncSession,
    exc_status: str,
    expected_key: str,
    expected_label: str,
    history: list[str],
) -> None:
    """Exception statuses (Hold, Cancelled, Returned) append an active exception timeline step."""
    order_num = f"AT-EXC-{expected_key.upper()[:4]}"
    phone = "01912345678"
    await _seed_order(
        db_session,
        order_number=order_num,
        phone=phone,
        status=exc_status,
        history_statuses=history,
    )

    resp = await client.get(
        "/api/v1/orders/track",
        params={"order_number": order_num, "phone": phone},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == exc_status
    assert body["status_label"] == expected_label

    timeline = body["timeline"]
    assert len(timeline) == 6
    last_step = timeline[-1]
    assert last_step["key"] == expected_key
    assert last_step["label"] == expected_label
    assert last_step["completed"] is True
    assert last_step["current"] is True
    assert last_step["timestamp"] is not None
    assert all(step["current"] is False for step in timeline[:-1])
    assert timeline[0]["completed"] is True


@pytest.mark.anyio
async def test_track_order_case_insensitive_and_phone_formats(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Lowercase order number and +880/880/017 phone variants all resolve the order."""
    await _seed_order(
        db_session,
        order_number="AT-NORM2201",
        phone="01755667788",
        status="Pending",
    )

    for raw_order_number, raw_phone in [
        ("at-norm2201", "01755667788"),
        ("  at-norm2201  ", "+8801755667788"),
        ("AT-NORM2201", "8801755667788"),
        ("At-NoRm2201", "+88 017-5566-7788"),
    ]:
        resp = await client.get(
            "/api/v1/orders/track",
            params={"order_number": raw_order_number, "phone": raw_phone},
        )
        assert resp.status_code == 200
        assert resp.json()["order_number"] == "AT-NORM2201"


@pytest.mark.anyio
async def test_track_order_anti_enumeration_neutral_404(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """All invalid, mismatched, deleted, and Fake lookups return the exact same 404 detail."""
    await _seed_order(
        db_session,
        order_number="AT-REAL2201",
        phone="01711112222",
        status="Confirmed",
        history_statuses=["Pending", "Confirmed"],
    )
    await _seed_order(
        db_session,
        order_number="AT-DEL22001",
        phone="01733334444",
        status="Pending",
        deleted_at=datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC),
    )
    await _seed_order(
        db_session,
        order_number="AT-FAKE2201",
        phone="01755556666",
        status="Fake",
        history_statuses=["Pending", "Fake"],
    )

    cases = [
        {"order_number": "AT-NOPE9999", "phone": "01711112222"},  # wrong order number
        {"order_number": "AT-REAL2201", "phone": "01799998888"},  # wrong phone for real order
        {"order_number": "AT-REAL2201", "phone": "123"},  # invalid phone format
        {"order_number": "", "phone": ""},  # empty inputs
        {"order_number": "   ", "phone": "01711112222"},  # blank order number
        {"order_number": "AT-DEL22001", "phone": "01733334444"},  # soft-deleted order
        {"order_number": "AT-FAKE2201", "phone": "01755556666"},  # Fake order
    ]

    details: set[str] = set()
    for params in cases:
        resp = await client.get("/api/v1/orders/track", params=params)
        assert resp.status_code == 404, f"Expected 404 for {params}, got {resp.status_code}"
        body = resp.json()
        assert body["detail"] == TRACK_ORDER_NOT_FOUND_MESSAGE
        assert body["code"] == "not_found"
        details.add(body["detail"])

    assert len(details) == 1


@pytest.mark.anyio
async def test_track_order_rate_limit_enforced(
    client: AsyncClient,
) -> None:
    """Exceeding TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS from the same IP returns 429."""
    for _ in range(TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS):
        resp = await client.get(
            "/api/v1/orders/track",
            params={"order_number": "AT-UNKNOWN1", "phone": "01700000000"},
        )
        assert resp.status_code == 404

    blocked = await client.get(
        "/api/v1/orders/track",
        params={"order_number": "AT-UNKNOWN1", "phone": "01700000000"},
    )
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "rate_limit_exceeded"
