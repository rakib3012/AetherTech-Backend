"""Tests for T28: GA4 & Google Search Console settings and public product feed."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import CSRF_HEADER_NAME, ROLE_SUPER_ADMIN
from models.audit_log import AuditLog
from models.base import utc_now
from models.brand import Brand
from models.category import Category
from models.customer import CustomerProfile
from models.order import Order
from models.product import Product
from models.product_image import ProductImage
from models.product_variant import ProductVariant
from models.stock_reservation import StockReservation
from services.settings_service import invalidate_settings_cache
from tests.conftest import make_admin

pytestmark = pytest.mark.anyio


async def _login_super_admin(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    email: str,
) -> str:
    await make_admin(
        db_session,
        name="T28 Super Admin",
        email=email,
        password="SuperAdminPassword123!",
        role=ROLE_SUPER_ADMIN,
    )
    res = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": "SuperAdminPassword123!"},
    )
    assert res.status_code == 200
    return str(res.json()["csrf_token"])


async def _seed_order_for_reservation(
    db_session: AsyncSession,
    *,
    order_number: str,
    phone: str = "01712345678",
) -> Order:
    profile = await db_session.scalar(
        select(CustomerProfile).where(CustomerProfile.phone == phone)
    )
    if profile is None:
        profile = CustomerProfile(phone=phone, name="Feed Test Buyer", opt_in=False)
        db_session.add(profile)
        await db_session.flush()

    order = Order(
        order_number=order_number,
        status="Pending",
        customer_profile_id=profile.id,
        user_id=None,
        name=profile.name,
        phone=phone,
        district="Dhaka",
        thana="Gulshan",
        address="Road 11, House 5",
        note=None,
        offers_opt_in=False,
        subtotal=Decimal("2500.00"),
        discount=Decimal("0.00"),
        delivery_charge=Decimal("60.00"),
        delivery_reason="zone_rate",
        total=Decimal("2560.00"),
        payment_method="cod",
    )
    db_session.add(order)
    await db_session.flush()
    return order


async def test_catalog_feed_returns_active_variants_and_excludes_inactive_or_deleted(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """GET /api/v1/catalog/feed returns active variants with prices, brand, category, and image."""
    category = Category(name="Keyboards", slug="keyboards-feed-t28", is_active=True)
    brand = Brand(name="Keychron", slug="keychron-feed-t28", is_active=True)
    db_session.add_all([category, brand])
    await db_session.flush()

    active_variable = Product(
        name="Mechanical Keyboard",
        slug="mechanical-keyboard-t28",
        category_id=category.id,
        brand_id=brand.id,
        product_type="variable",
        price=Decimal("4500.00"),
        offer_price=Decimal("3990.00"),
        short_description="<p>Compact <b>wireless</b> mechanical keyboard.</p>",
        is_active=True,
    )
    inactive_product = Product(
        name="Hidden Mouse",
        slug="hidden-mouse-t28",
        category_id=category.id,
        brand_id=brand.id,
        product_type="single",
        price=Decimal("1500.00"),
        is_active=False,
    )
    deleted_product = Product(
        name="Deleted Headset",
        slug="deleted-headset-t28",
        category_id=category.id,
        brand_id=brand.id,
        product_type="single",
        price=Decimal("3200.00"),
        is_active=True,
        deleted_at=utc_now(),
    )
    db_session.add_all([active_variable, inactive_product, deleted_product])
    await db_session.flush()

    db_session.add_all(
        [
            ProductImage(
                product_id=active_variable.id,
                url="https://cdn.example.com/kb-secondary.webp",
                storage_key="products/kb-secondary.webp",
                position=2,
            ),
            ProductImage(
                product_id=active_variable.id,
                url="https://cdn.example.com/kb-primary.webp",
                storage_key="products/kb-primary.webp",
                position=0,
            ),
        ]
    )

    v_red = ProductVariant(
        product_id=active_variable.id,
        sku="KB-T28-RED",
        options={"color": "Red"},
        price=Decimal("4500.00"),
        stock=5,
        track_stock=True,
        is_active=True,
    )
    v_blue_lower_price = ProductVariant(
        product_id=active_variable.id,
        sku="KB-T28-BLUE",
        options={"color": "Blue"},
        price=Decimal("3500.00"),  # lower than product.offer_price (3990.00) -> offer_price None
        stock=2,
        track_stock=True,
        is_active=True,
    )
    v_inactive = ProductVariant(
        product_id=active_variable.id,
        sku="KB-T28-INACTIVE",
        options={"color": "Green"},
        price=Decimal("4500.00"),
        stock=10,
        track_stock=True,
        is_active=False,
    )
    v_hidden = ProductVariant(
        product_id=inactive_product.id,
        sku="MOUSE-T28-HIDDEN",
        options={},
        price=Decimal("1500.00"),
        stock=10,
        track_stock=True,
        is_active=True,
    )
    v_deleted = ProductVariant(
        product_id=deleted_product.id,
        sku="HEADSET-T28-DEL",
        options={},
        price=Decimal("3200.00"),
        stock=10,
        track_stock=True,
        is_active=True,
    )
    db_session.add_all([v_red, v_blue_lower_price, v_inactive, v_hidden, v_deleted])
    await db_session.commit()

    res = await client.get("/api/v1/catalog/feed")
    assert res.status_code == 200
    body = res.json()
    assert "generated_at" in body
    items_by_sku = {item["sku"]: item for item in body["items"]}

    assert "KB-T28-RED" in items_by_sku
    assert "KB-T28-BLUE" in items_by_sku
    assert "KB-T28-INACTIVE" not in items_by_sku
    assert "MOUSE-T28-HIDDEN" not in items_by_sku
    assert "HEADSET-T28-DEL" not in items_by_sku

    red_item = items_by_sku["KB-T28-RED"]
    assert red_item["product_id"] == active_variable.id
    assert red_item["variant_id"] == v_red.id
    assert red_item["product_slug"] == "mechanical-keyboard-t28"
    assert red_item["title"] == "Mechanical Keyboard - Red"
    assert red_item["description"] == "Compact wireless mechanical keyboard."
    assert red_item["brand_name"] == "Keychron"
    assert red_item["category_name"] == "Keyboards"
    assert red_item["image_url"] == "https://cdn.example.com/kb-primary.webp"
    assert Decimal(red_item["price"]) == Decimal("4500.00")
    assert Decimal(red_item["offer_price"]) == Decimal("3990.00")
    assert red_item["currency"] == "BDT"
    assert red_item["availability"] == "in_stock"
    assert red_item["available_stock"] == 5

    blue_item = items_by_sku["KB-T28-BLUE"]
    assert blue_item["title"] == "Mechanical Keyboard - Blue"
    assert Decimal(blue_item["price"]) == Decimal("3500.00")
    assert blue_item["offer_price"] is None


async def test_catalog_feed_availability_reflects_live_stock_reservations_and_track_stock(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Feed availability accounts for stock, active soft reservations, and track_stock=False."""
    category = Category(name="Audio", slug="audio-feed-t28", is_active=True)
    db_session.add(category)
    await db_session.flush()

    product = Product(
        name="Studio Earbuds",
        slug="studio-earbuds-t28",
        category_id=category.id,
        brand_id=None,
        product_type="variable",
        price=Decimal("2500.00"),
        is_active=True,
    )
    db_session.add(product)
    await db_session.flush()

    v_in_stock = ProductVariant(
        product_id=product.id,
        sku="EAR-T28-IN",
        options={"edition": "Standard"},
        price=Decimal("2500.00"),
        stock=4,
        track_stock=True,
        is_active=True,
    )
    v_zero_stock = ProductVariant(
        product_id=product.id,
        sku="EAR-T28-ZERO",
        options={"edition": "Zero"},
        price=Decimal("2500.00"),
        stock=0,
        track_stock=True,
        is_active=True,
    )
    v_reserved_out = ProductVariant(
        product_id=product.id,
        sku="EAR-T28-HELD",
        options={"edition": "Held"},
        price=Decimal("2500.00"),
        stock=2,
        track_stock=True,
        is_active=True,
    )
    v_expired_hold = ProductVariant(
        product_id=product.id,
        sku="EAR-T28-EXPIRED-HOLD",
        options={"edition": "ExpiredHold"},
        price=Decimal("2500.00"),
        stock=1,
        track_stock=True,
        is_active=True,
    )
    v_untracked = ProductVariant(
        product_id=product.id,
        sku="EAR-T28-UNTRACKED",
        options={"edition": "Untracked"},
        price=Decimal("2500.00"),
        stock=0,
        track_stock=False,
        is_active=True,
    )
    db_session.add_all(
        [v_in_stock, v_zero_stock, v_reserved_out, v_expired_hold, v_untracked]
    )
    await db_session.flush()

    order_active = await _seed_order_for_reservation(
        db_session,
        order_number="AT-T28-RES-001",
    )
    order_expired = await _seed_order_for_reservation(
        db_session,
        order_number="AT-T28-RES-002",
        phone="01712345679",
    )
    now = utc_now()
    db_session.add_all(
        [
            StockReservation(
                order_id=order_active.id,
                product_id=product.id,
                variant_id=v_reserved_out.id,
                phone="01712345678",
                qty=2,
                expires_at=now + timedelta(minutes=60),
                released_at=None,
            ),
            StockReservation(
                order_id=order_expired.id,
                product_id=product.id,
                variant_id=v_expired_hold.id,
                phone="01712345679",
                qty=1,
                expires_at=now - timedelta(minutes=5),
                released_at=None,
            ),
        ]
    )
    await db_session.commit()

    res = await client.get("/api/v1/catalog/feed")
    assert res.status_code == 200
    items_by_sku = {item["sku"]: item for item in res.json()["items"]}

    assert items_by_sku["EAR-T28-IN"]["availability"] == "in_stock"
    assert items_by_sku["EAR-T28-IN"]["available_stock"] == 4

    assert items_by_sku["EAR-T28-ZERO"]["availability"] == "out_of_stock"
    assert items_by_sku["EAR-T28-ZERO"]["available_stock"] == 0

    assert items_by_sku["EAR-T28-HELD"]["availability"] == "out_of_stock"
    assert items_by_sku["EAR-T28-HELD"]["available_stock"] == 0

    assert items_by_sku["EAR-T28-EXPIRED-HOLD"]["availability"] == "in_stock"
    assert items_by_sku["EAR-T28-EXPIRED-HOLD"]["available_stock"] == 1

    assert items_by_sku["EAR-T28-UNTRACKED"]["availability"] == "in_stock"
    assert items_by_sku["EAR-T28-UNTRACKED"]["available_stock"] == 0


async def test_ga4_and_google_site_verification_settings_update_audit_and_public_exposure(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Super Admin updates GA4/GSC settings with validation, audit logs, and public exposure."""
    invalidate_settings_cache()
    csrf_token = await _login_super_admin(
        client,
        db_session,
        email="t28-settings-super@aethertech.local",
    )

    # Invalid GA4 ID rejected with 422
    bad_ga4 = await client.patch(
        "/api/v1/admin/settings",
        json={"ga4_measurement_id": "INVALID"},
        headers={CSRF_HEADER_NAME: csrf_token},
    )
    assert bad_ga4.status_code == 422

    # HTML characters in verification token rejected with 422
    bad_gsc = await client.patch(
        "/api/v1/admin/settings",
        json={"google_site_verification": '<meta name="x">'},
        headers={CSRF_HEADER_NAME: csrf_token},
    )
    assert bad_gsc.status_code == 422

    # Valid update normalizes GA4 ID to uppercase and trims whitespace
    ok_res = await client.patch(
        "/api/v1/admin/settings",
        json={
            "ga4_measurement_id": "  g-ab12cd34ef  ",
            "google_site_verification": "  abc123XYZ_verification-token  ",
        },
        headers={CSRF_HEADER_NAME: csrf_token},
    )
    assert ok_res.status_code == 200
    updated = ok_res.json()
    assert updated["ga4_measurement_id"] == "G-AB12CD34EF"
    assert updated["google_site_verification"] == "abc123XYZ_verification-token"

    # Public settings endpoint exposes both without auth
    pub_res = await client.get("/api/v1/settings/public")
    assert pub_res.status_code == 200
    pub_body = pub_res.json()
    assert pub_body["ga4_measurement_id"] == "G-AB12CD34EF"
    assert pub_body["google_site_verification"] == "abc123XYZ_verification-token"

    # Audit log entry recorded the change
    audit = await db_session.scalar(
        select(AuditLog)
        .where(
            AuditLog.action == "settings.updated",
            AuditLog.entity == "settings:shop",
        )
        .order_by(AuditLog.id.desc())
    )
    assert audit is not None
    assert audit.after is not None
    assert audit.after["ga4_measurement_id"] == "G-AB12CD34EF"
    assert audit.after["google_site_verification"] == "abc123XYZ_verification-token"
