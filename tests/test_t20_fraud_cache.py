"""Async integration tests for T20 fraud provider, DB cache, and external delivery ratio."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.constants import SETTING_RISK_RULES
from core.database import get_db
from core.security import mask_phone, rate_limiter
from integrations.fraud_provider import (
    FAIL_OPEN_NOTE,
    FakeFraudProvider,
    FraudCheckResult,
    get_fraud_provider_dependency,
)
from main import create_app
from models.category import Category
from models.fraud_check_cache import FraudCheckCache
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from models.risk_assessment import RiskAssessment
from repositories import fraud_cache_repository, setting_repository
from services import settings_service

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def _client_with_fraud_provider(
    db_session: AsyncSession,
    test_settings: Settings,
    fraud_provider: FakeFraudProvider,
) -> AsyncGenerator[AsyncClient]:
    """Create an AsyncClient with DB, settings, and fraud provider dependency overridden."""
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_fraud_provider_dependency] = lambda: fraud_provider
    # Override settings dependency so settings match test_settings.
    from core.config import get_settings

    app.dependency_overrides[get_settings] = lambda: test_settings
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


async def _seed_variant(
    db: AsyncSession,
    *,
    slug: str,
    price: str = "1500.00",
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
        offer_price=None,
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


def _checkout_payload(
    variant_id: int,
    *,
    phone: str,
) -> dict[str, object]:
    return {
        "name": "Fraud Cache Tester",
        "phone": phone,
        "district": "Dhaka",
        "thana": "Dhanmondi",
        "address": "House 12, Road 4, Dhanmondi, Dhaka",
        "delivery_zone": "dhaka",
        "items": [{"variant_id": variant_id, "quantity": 1}],
        "offers_opt_in": False,
        "duplicate_override": False,
    }


def _reason_codes(reasons: list[dict[str, object]]) -> set[str]:
    return {str(reason["code"]) for reason in reasons}


async def test_fraud_cache_miss_writes_hashed_cache_and_scores_low_ratio(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    phone = "01712345678"
    variant = await _seed_variant(db_session, slug="t20-cache-miss")
    await db_session.commit()

    fake_provider = FakeFraudProvider()
    fake_provider.set_result(
        phone,
        FraudCheckResult(
            phone=phone,
            total_parcels=10,
            delivered_parcels=6,
            cancelled_parcels=4,
            delivery_ratio=Decimal("60.00"),
            provider_name="fake_fraud_provider",
            raw_payload={"phone": phone, "total_parcels": 10, "delivered_parcels": 6},
            checked_at=datetime.now(UTC),
        ),
    )

    async with _client_with_fraud_provider(db_session, test_settings, fake_provider) as client:
        res = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "t20-miss-1"},
            json=_checkout_payload(variant.id, phone=phone),
        )

    assert res.status_code == 201, res.text
    assert fake_provider.call_count == 1
    assert fake_provider.calls == [phone]

    expected_hash = fraud_cache_repository.hash_phone_for_cache(phone)
    cache_row = await db_session.scalar(
        select(FraudCheckCache).where(FraudCheckCache.phone_hash == expected_hash)
    )
    assert cache_row is not None
    assert cache_row.phone_hash == expected_hash
    # Raw phone and raw_payload must NEVER be stored in fraud_check_cache.
    assert "raw_payload" not in cache_row.result
    assert phone not in json.dumps(cache_row.result)
    assert cache_row.result["delivery_ratio"] == "60.00"

    order = await db_session.scalar(
        select(Order).where(Order.order_number == res.json()["order_number"])
    )
    assert order is not None
    assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order.id)
    )
    assert assessment is not None
    assert assessment.external_ratio == Decimal("60.00")
    assert assessment.score == 45  # Base 20 + low external ratio 25
    assert assessment.band == "Medium"
    assert "low_external_ratio" in _reason_codes(assessment.reasons)


async def test_fraud_cache_hit_makes_no_second_provider_call(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    phone = "01722334455"
    variant_1 = await _seed_variant(db_session, slug="t20-cache-hit-1")
    variant_2 = await _seed_variant(db_session, slug="t20-cache-hit-2")
    await db_session.commit()

    fake_provider = FakeFraudProvider()
    fake_provider.set_result(
        phone,
        FraudCheckResult(
            phone=phone,
            total_parcels=20,
            delivered_parcels=10,
            cancelled_parcels=10,
            delivery_ratio=Decimal("50.00"),
            provider_name="fake_fraud_provider",
            raw_payload={"total_parcels": 20, "delivered_parcels": 10},
            checked_at=datetime.now(UTC),
        ),
    )

    async with _client_with_fraud_provider(db_session, test_settings, fake_provider) as client:
        first = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "t20-hit-1"},
            json=_checkout_payload(variant_1.id, phone=phone),
        )
        second = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "t20-hit-2"},
            json=_checkout_payload(variant_2.id, phone=phone),
        )

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    # Provider called once only; 2nd order served from DB cache.
    assert len(fake_provider.calls) == 1

    second_order = await db_session.scalar(
        select(Order).where(Order.order_number == second.json()["order_number"])
    )
    assert second_order is not None
    second_assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == second_order.id)
    )
    assert second_assessment is not None
    assert second_assessment.external_ratio == Decimal("50.00")
    assert "low_external_ratio" in _reason_codes(second_assessment.reasons)


async def test_fraud_cache_expiry_refreshes_from_provider(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    phone = "01733445566"
    variant_1 = await _seed_variant(db_session, slug="t20-expiry-1")
    variant_2 = await _seed_variant(db_session, slug="t20-expiry-2")
    await db_session.commit()

    fake_provider = FakeFraudProvider()
    fake_provider.set_result(
        phone,
        FraudCheckResult(
            phone=phone,
            total_parcels=10,
            delivered_parcels=5,
            cancelled_parcels=5,
            delivery_ratio=Decimal("50.00"),
            provider_name="fake_fraud_provider",
            raw_payload={"total_parcels": 10, "delivered_parcels": 5},
            checked_at=datetime.now(UTC),
        ),
    )

    async with _client_with_fraud_provider(db_session, test_settings, fake_provider) as client:
        first = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "t20-expiry-1"},
            json=_checkout_payload(variant_1.id, phone=phone),
        )
        assert first.status_code == 201, first.text
        assert len(fake_provider.calls) == 1

        # Backdate fetched_at past the 24h TTL.
        phone_hash = fraud_cache_repository.hash_phone_for_cache(phone)
        cache_row = await db_session.scalar(
            select(FraudCheckCache).where(FraudCheckCache.phone_hash == phone_hash)
        )
        assert cache_row is not None
        cache_row.fetched_at = datetime.now(UTC) - timedelta(hours=25)
        await db_session.commit()

        # Provider now returns an improved 90.00% ratio.
        fake_provider.set_result(
            phone,
            FraudCheckResult(
                phone=phone,
                total_parcels=10,
                delivered_parcels=9,
                cancelled_parcels=1,
                delivery_ratio=Decimal("90.00"),
                provider_name="fake_fraud_provider",
                raw_payload={"total_parcels": 10, "delivered_parcels": 9},
                checked_at=datetime.now(UTC),
            ),
        )

        second = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "t20-expiry-2"},
            json=_checkout_payload(variant_2.id, phone=phone),
        )

    assert second.status_code == 201, second.text
    assert len(fake_provider.calls) == 2

    second_order = await db_session.scalar(
        select(Order).where(Order.order_number == second.json()["order_number"])
    )
    assert second_order is not None
    second_assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == second_order.id)
    )
    assert second_assessment is not None
    assert second_assessment.external_ratio == Decimal("90.00")
    assert "low_external_ratio" not in _reason_codes(second_assessment.reasons)

    refreshed_row = await db_session.scalar(
        select(FraudCheckCache)
        .where(FraudCheckCache.phone_hash == phone_hash)
        .execution_options(populate_existing=True)
    )
    assert refreshed_row is not None
    assert refreshed_row.result["delivery_ratio"] == "90.00"


async def test_fraud_provider_down_fails_open_without_caching_or_logging_raw_phone(
    db_session: AsyncSession,
    test_settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    phone = "01744556677"
    variant = await _seed_variant(db_session, slug="t20-fail-open")
    await db_session.commit()

    fake_provider = FakeFraudProvider()
    fake_provider.set_error(httpx.ReadTimeout("upstream fraud provider timed out"))

    with caplog.at_level(logging.INFO, logger="aethertech.services.risk"):
        async with _client_with_fraud_provider(db_session, test_settings, fake_provider) as client:
            res = await client.post(
                "/api/v1/orders",
                headers={"Idempotency-Key": "t20-fail-open-1"},
                json=_checkout_payload(variant.id, phone=phone),
            )

    assert res.status_code == 201, res.text
    assert len(fake_provider.calls) == 1

    # Failed-open lookups must NEVER be cached.
    cache_count = await db_session.scalar(select(func.count(FraudCheckCache.id)))
    assert cache_count == 0

    order = await db_session.scalar(
        select(Order).where(Order.order_number == res.json()["order_number"])
    )
    assert order is not None
    assessment = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order.id)
    )
    assert assessment is not None
    assert assessment.external_ratio is None
    assert assessment.score == 20
    assert assessment.band == "Low"

    fail_open_reasons = [
        r for r in assessment.reasons if r.get("code") == "fraud_provider_failed_open"
    ]
    assert len(fail_open_reasons) == 1
    assert fail_open_reasons[0]["points"] == 0
    assert fail_open_reasons[0]["label"] == FAIL_OPEN_NOTE

    # Structured log must contain masked phone and NEVER the raw phone.
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "fraud_provider.failed_open" in log_text
    assert mask_phone(phone) in log_text
    assert phone not in log_text


async def test_strict_mode_no_record_adds_penalty_but_failed_open_does_not(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    variant_1 = await _seed_variant(db_session, slug="t20-strict-norecord")
    variant_2 = await _seed_variant(db_session, slug="t20-strict-failopen")
    await setting_repository.upsert_setting(
        db_session,
        key=SETTING_RISK_RULES,
        value=json.dumps({"strict_mode": True}),
    )
    await db_session.commit()

    # Case 1: Genuine no-record (total_parcels=0, delivery_ratio=None, failed_open=False).
    phone_no_record = "01755667788"
    provider_no_record = FakeFraudProvider()
    provider_no_record.set_result(
        phone_no_record,
        FraudCheckResult(
            phone=phone_no_record,
            total_parcels=0,
            delivered_parcels=0,
            cancelled_parcels=0,
            delivery_ratio=None,
            provider_name="fake_fraud_provider",
            raw_payload={"total_parcels": 0, "delivered_parcels": 0},
            checked_at=datetime.now(UTC),
            failed_open=False,
        ),
    )

    async with _client_with_fraud_provider(
        db_session, test_settings, provider_no_record
    ) as client:
        res_no_record = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "t20-strict-1"},
            json=_checkout_payload(variant_1.id, phone=phone_no_record),
        )

    assert res_no_record.status_code == 201, res_no_record.text
    order_1 = await db_session.scalar(
        select(Order).where(Order.order_number == res_no_record.json()["order_number"])
    )
    assert order_1 is not None
    assessment_1 = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order_1.id)
    )
    assert assessment_1 is not None
    assert assessment_1.external_ratio is None
    assert assessment_1.score == 30  # Base 20 + strict_mode_no_external_record 10
    assert "strict_mode_no_external_record" in _reason_codes(assessment_1.reasons)

    # Case 2: Provider down under strict_mode -> fail open, do NOT add strict-mode penalty.
    phone_down = "01766778899"
    provider_down = FakeFraudProvider()
    provider_down.set_error(httpx.ConnectError("connection refused"))

    async with _client_with_fraud_provider(db_session, test_settings, provider_down) as client:
        res_down = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": "t20-strict-2"},
            json=_checkout_payload(variant_2.id, phone=phone_down),
        )

    assert res_down.status_code == 201, res_down.text
    order_2 = await db_session.scalar(
        select(Order).where(Order.order_number == res_down.json()["order_number"])
    )
    assert order_2 is not None
    assessment_2 = await db_session.scalar(
        select(RiskAssessment).where(RiskAssessment.order_id == order_2.id)
    )
    assert assessment_2 is not None
    assert assessment_2.score == 20
    assert "strict_mode_no_external_record" not in _reason_codes(assessment_2.reasons)
    assert "fraud_provider_failed_open" in _reason_codes(assessment_2.reasons)
