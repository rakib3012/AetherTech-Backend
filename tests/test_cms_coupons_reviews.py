"""Tests for T13: CMS (banners, pages, FAQs), Coupons, Admin Reviews, and Contact Form."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import CSRF_HEADER_NAME, ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN
from core.security import rate_limiter
from models.audit_log import AuditLog
from models.base import utc_now
from models.category import Category
from models.contact_message import ContactMessage
from models.coupon import Coupon
from models.coupon_redemption import CouponRedemption
from models.customer import CustomerProfile
from models.order import Order
from models.product import Product
from models.product_variant import ProductVariant
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _login_admin(client: AsyncClient, email: str, password: str = "AdminPass123!") -> str:
    client.cookies.clear()
    resp = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": email, "password": password},
    )
    assert resp.status_code == 200, resp.text
    token = resp.json()["csrf_token"]
    assert isinstance(token, str)
    return token


async def _login_customer(
    client: AsyncClient,
    phone: str = "01711111111",
    password: str = "StrongPass123!",
) -> str:
    client.cookies.clear()
    resp = await client.post(
        "/api/v1/auth/login",
        json={"identifier": phone, "password": password},
    )
    assert resp.status_code == 200, resp.text
    token = resp.json()["csrf_token"]
    assert isinstance(token, str)
    return token


async def _make_catalog_product(
    db: AsyncSession,
    *,
    category_name: str,
    category_slug: str,
    product_name: str,
    product_slug: str,
    price: str = "1000.00",
    offer_price: str | None = None,
    stock: int = 20,
) -> tuple[Category, Product]:
    category = Category(name=category_name, slug=category_slug, is_active=True)
    db.add(category)
    await db.flush()
    product = Product(
        name=product_name,
        slug=product_slug,
        category_id=category.id,
        product_type="single",
        price=Decimal(price),
        offer_price=Decimal(offer_price) if offer_price is not None else None,
        specs={"color": "Black"},
        delivery_charge=Decimal("50.00"),
        always_charge_delivery=False,
        free_delivery=False,
        is_active=True,
        variants=[
            ProductVariant(
                sku=f"SKU-{product_slug}",
                options={"color": "Black"},
                price=Decimal(price),
                stock=stock,
                track_stock=True,
                low_stock_alert=3,
                is_active=True,
            )
        ],
    )
    db.add(product)
    await db.flush()
    return category, product


async def _make_order(
    db: AsyncSession,
    *,
    order_number: str,
    status: str,
    phone: str = "01712345678",
) -> Order:
    profile = await db.scalar(select(CustomerProfile).where(CustomerProfile.phone == phone))
    if profile is None:
        profile = CustomerProfile(phone=phone, name="Order Customer")
        db.add(profile)
        await db.flush()
    order = Order(
        order_number=order_number,
        status=status,
        customer_profile_id=profile.id,
        name=profile.name,
        phone=phone,
        district="Dhaka",
        thana="Dhanmondi",
        address="10 Road 5",
        offers_opt_in=False,
        subtotal=Decimal("1000.00"),
        discount=Decimal("0.00"),
        delivery_charge=Decimal("50.00"),
        delivery_reason="product_rate",
        total=Decimal("1050.00"),
        payment_method="cod",
    )
    db.add(order)
    await db.flush()
    return order


# ---------------------------------------------------------------------------
# 1. RBAC + CSRF + Audit Logs (5-actor matrix)
# ---------------------------------------------------------------------------


async def test_coupons_and_cms_rbac_csrf_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_admin(db_session, email="super@aethertech.local", role=ROLE_SUPER_ADMIN)
    await make_admin(db_session, email="admin@aethertech.local", role=ROLE_ADMIN)
    await make_admin(db_session, email="op@aethertech.local", role=ROLE_OPERATOR)
    await make_customer(db_session, phone="01711111111")
    _, product = await _make_catalog_product(
        db_session,
        category_name="Audio",
        category_slug="audio",
        product_name="Earbuds Pro",
        product_slug="earbuds-pro",
    )
    await db_session.commit()

    # Anonymous -> 401
    client.cookies.clear()
    assert (await client.get("/api/v1/admin/coupons")).status_code == 401
    assert (await client.get("/api/v1/admin/cms/banners")).status_code == 401
    assert (await client.get("/api/v1/admin/cms/pages")).status_code == 401
    assert (await client.get("/api/v1/admin/cms/faqs")).status_code == 401
    assert (await client.get("/api/v1/admin/cms/reviews")).status_code == 401

    # Customer -> 401 (admin cookie absent, customer token never accepted)
    await _login_customer(client)
    assert (await client.get("/api/v1/admin/coupons")).status_code == 401
    assert (await client.get("/api/v1/admin/cms/banners")).status_code == 401

    # Operator -> 403 (lacks coupon:manage and cms:manage)
    op_csrf = await _login_admin(client, "op@aethertech.local")
    assert (await client.get("/api/v1/admin/coupons")).status_code == 403
    assert (
        await client.post(
            "/api/v1/admin/coupons",
            headers={CSRF_HEADER_NAME: op_csrf},
            json={
                "name": "Blocked",
                "code": "BLOCKED",
                "type": "fixed",
                "value": "50.00",
            },
        )
    ).status_code == 403
    assert (await client.get("/api/v1/admin/cms/banners")).status_code == 403
    assert (await client.get("/api/v1/admin/cms/pages")).status_code == 403
    assert (await client.get("/api/v1/admin/cms/faqs")).status_code == 403
    assert (await client.get("/api/v1/admin/cms/reviews")).status_code == 403

    # Admin -> allowed for both coupon:manage and cms:manage, CSRF enforced
    admin_csrf = await _login_admin(client, "admin@aethertech.local")
    # Missing CSRF -> 403
    no_csrf = await client.post(
        "/api/v1/admin/coupons",
        json={"name": "No CSRF", "code": "NOCSRF", "type": "fixed", "value": "50.00"},
    )
    assert no_csrf.status_code == 403

    created_coupon = await client.post(
        "/api/v1/admin/coupons",
        headers={CSRF_HEADER_NAME: admin_csrf},
        json={"name": "Eid Sale", "code": "eid100", "type": "fixed", "value": "100.00"},
    )
    assert created_coupon.status_code == 201
    coupon_id = created_coupon.json()["id"]
    assert created_coupon.json()["code"] == "EID100"

    assert (await client.get("/api/v1/admin/coupons")).status_code == 200
    assert (await client.get(f"/api/v1/admin/coupons/{coupon_id}")).status_code == 200
    patched_coupon = await client.patch(
        f"/api/v1/admin/coupons/{coupon_id}",
        headers={CSRF_HEADER_NAME: admin_csrf},
        json={"name": "Eid Mega Sale"},
    )
    assert patched_coupon.status_code == 200
    assert patched_coupon.json()["name"] == "Eid Mega Sale"

    # Admin CMS CRUD: banner, page, faq, review
    banner_resp = await client.post(
        "/api/v1/admin/cms/banners",
        headers={CSRF_HEADER_NAME: admin_csrf},
        json={
            "title": "Hero 1",
            "image_url": "https://cdn.example.test/hero1.webp",
            "placement": "hero",
            "sort_order": 1,
        },
    )
    assert banner_resp.status_code == 201
    banner_id = banner_resp.json()["id"]

    page_resp = await client.patch(
        "/api/v1/admin/cms/pages/about",
        headers={CSRF_HEADER_NAME: admin_csrf},
        json={"title": "About AetherTech", "content": "Bangladesh electronics store."},
    )
    assert page_resp.status_code == 200
    assert page_resp.json()["slug"] == "about"
    assert (await client.get("/api/v1/admin/cms/pages/about")).status_code == 200

    faq_resp = await client.post(
        "/api/v1/admin/cms/faqs",
        headers={CSRF_HEADER_NAME: admin_csrf},
        json={
            "question": "Do you support COD?",
            "answer": "Yes, cash on delivery nationwide.",
            "category": "Delivery",
        },
    )
    assert faq_resp.status_code == 201
    faq_id = faq_resp.json()["id"]

    review_resp = await client.post(
        "/api/v1/admin/cms/reviews",
        headers={CSRF_HEADER_NAME: admin_csrf},
        json={
            "product_id": product.id,
            "name": "Rahim",
            "rating": 5,
            "text": "Great sound quality!",
        },
    )
    assert review_resp.status_code == 201
    review_id = review_resp.json()["id"]

    # Super Admin -> allowed (delete & update)
    super_csrf = await _login_admin(client, "super@aethertech.local")
    assert (
        await client.delete(
            f"/api/v1/admin/coupons/{coupon_id}",
            headers={CSRF_HEADER_NAME: super_csrf},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/admin/cms/banners/{banner_id}",
            headers={CSRF_HEADER_NAME: super_csrf},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/admin/cms/faqs/{faq_id}",
            headers={CSRF_HEADER_NAME: super_csrf},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/admin/cms/reviews/{review_id}",
            headers={CSRF_HEADER_NAME: super_csrf},
        )
    ).status_code == 200

    # Verify audit logs were recorded for coupon and CMS mutations
    audit_actions = set(
        (await db_session.execute(select(AuditLog.action))).scalars().all()
    )
    assert "coupon.created" in audit_actions
    assert "coupon.updated" in audit_actions
    assert "coupon.deleted" in audit_actions
    assert "cms.banner.created" in audit_actions
    assert "cms.banner.deleted" in audit_actions
    assert "cms.page.created" in audit_actions
    assert "cms.faq.created" in audit_actions
    assert "cms.review.created" in audit_actions


# ---------------------------------------------------------------------------
# 2. Coupon Rules + Cart Validation + Atomic Checkout Redemption
# ---------------------------------------------------------------------------


async def test_coupon_rules_cart_and_checkout(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, product = await _make_catalog_product(
        db_session,
        category_name="Gadgets",
        category_slug="gadgets",
        product_name="Smart Watch",
        product_slug="smart-watch",
        price="1000.00",
        offer_price="900.00",
        stock=20,
    )
    variant_id = product.variants[0].id

    db_session.add_all(
        [
            Coupon(
                name="Fixed 150",
                code="FIXED150",
                type="fixed",
                value=Decimal("150.00"),
                min_order=Decimal("500.00"),
                usage_limit=1,
                usage_count=0,
                is_active=True,
            ),
            Coupon(
                name="Percent 20 Cap 120",
                code="PCT20CAP",
                type="percent",
                value=Decimal("20.00"),
                max_discount=Decimal("120.00"),
                min_order=Decimal("800.00"),
                is_active=True,
            ),
            Coupon(
                name="High Min Order",
                code="MIN2000",
                type="fixed",
                value=Decimal("100.00"),
                min_order=Decimal("2000.00"),
                is_active=True,
            ),
            Coupon(
                name="Expired",
                code="EXPIRED",
                type="fixed",
                value=Decimal("100.00"),
                expires_at=utc_now() - timedelta(hours=1),
                is_active=True,
            ),
            Coupon(
                name="Inactive",
                code="INACTIVE",
                type="fixed",
                value=Decimal("100.00"),
                is_active=False,
            ),
        ]
    )
    await db_session.commit()

    # Percent coupon capped at max_discount (20% of 900 = 180 -> capped at 120)
    cart_pct = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
            "coupon_code": "pct20cap",
        },
    )
    assert cart_pct.status_code == 200
    body = cart_pct.json()
    assert body["subtotal"] == "1000.00"
    assert body["coupon_code"] == "PCT20CAP"
    assert body["coupon_discount"] == "120.00"
    assert body["discount"] == "220.00"  # 100 offer + 120 coupon
    assert body["delivery_charge"] == "50.00"
    assert body["total"] == "830.00"

    # Min order not met -> 422
    cart_min = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
            "coupon_code": "MIN2000",
        },
    )
    assert cart_min.status_code == 422

    # Expired -> 422
    cart_exp = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
            "coupon_code": "EXPIRED",
        },
    )
    assert cart_exp.status_code == 422

    # Inactive -> 422
    cart_inact = await client.post(
        "/api/v1/cart/validate",
        json={
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
            "coupon_code": "INACTIVE",
        },
    )
    assert cart_inact.status_code == 422

    # Checkout applies FIXED150, increments usage_count to 1, writes coupon_redemptions
    order_resp = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "coupon-order-1"},
        json={
            "name": "Coupon Buyer",
            "phone": "01722222222",
            "district": "Dhaka",
            "thana": "Mirpur",
            "address": "House 1, Road 2",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
            "coupon_code": "fixed150",
        },
    )
    assert order_resp.status_code == 201, order_resp.text
    order_body = order_resp.json()
    assert order_body["subtotal"] == "1000.00"
    assert order_body["coupon_code"] == "FIXED150"
    assert order_body["coupon_discount"] == "150.00"
    assert order_body["discount"] == "250.00"  # 100 offer + 150 coupon
    assert order_body["total"] == "800.00"  # 1000 - 250 + 50

    fixed_coupon = await db_session.scalar(select(Coupon).where(Coupon.code == "FIXED150"))
    assert fixed_coupon is not None
    assert fixed_coupon.usage_count == 1
    redemption_count = await db_session.scalar(
        select(func.count(CouponRedemption.id)).where(
            CouponRedemption.coupon_id == fixed_coupon.id
        )
    )
    assert redemption_count == 1

    # Second checkout with FIXED150 fails because usage_limit=1 is reached
    second_order = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "coupon-order-2"},
        json={
            "name": "Second Buyer",
            "phone": "01733333333",
            "district": "Dhaka",
            "thana": "Mirpur",
            "address": "House 2, Road 2",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
            "coupon_code": "FIXED150",
        },
    )
    assert second_order.status_code == 422

    # Checkout without a coupon succeeds and shows coupon_code=None / coupon_discount=0.00
    plain_order_resp = await client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": "plain-order-1"},
        json={
            "name": "Plain Buyer",
            "phone": "01744444444",
            "district": "Dhaka",
            "thana": "Mirpur",
            "address": "House 3, Road 2",
            "delivery_zone": "dhaka",
            "items": [{"variant_id": variant_id, "quantity": 1}],
        },
    )
    assert plain_order_resp.status_code == 201, plain_order_resp.text

    # Admin order detail exposes exact coupon_code and coupon_discount
    await make_admin(db_session, email="orderdetailadmin@aethertech.local", role=ROLE_ADMIN)
    await _login_admin(client, "orderdetailadmin@aethertech.local")

    coupon_order = await db_session.scalar(
        select(Order).where(Order.order_number == order_body["order_number"])
    )
    plain_order = await db_session.scalar(
        select(Order).where(Order.order_number == plain_order_resp.json()["order_number"])
    )
    assert coupon_order is not None
    assert plain_order is not None

    admin_coupon_detail = await client.get(f"/api/v1/admin/orders/{coupon_order.id}")
    assert admin_coupon_detail.status_code == 200
    assert admin_coupon_detail.json()["coupon_code"] == "FIXED150"
    assert admin_coupon_detail.json()["coupon_discount"] == "150.00"

    admin_plain_detail = await client.get(f"/api/v1/admin/orders/{plain_order.id}")
    assert admin_plain_detail.status_code == 200
    assert admin_plain_detail.json()["coupon_code"] is None
    assert admin_plain_detail.json()["coupon_discount"] == "0.00"


# ---------------------------------------------------------------------------
# 3. Reviews Verified Badge + Public Filters & Summary
# ---------------------------------------------------------------------------


async def test_reviews_verified_badge_and_public_filtering(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_admin(db_session, email="cmsadmin@aethertech.local", role=ROLE_ADMIN)
    cat_audio, prod_audio = await _make_catalog_product(
        db_session,
        category_name="Headphones",
        category_slug="headphones",
        product_name="Studio Cans",
        product_slug="studio-cans",
    )
    cat_power, prod_power = await _make_catalog_product(
        db_session,
        category_name="Power",
        category_slug="power",
        product_name="PowerBank 20K",
        product_slug="powerbank-20k",
    )
    delivered_order = await _make_order(db_session, order_number="AT-DELIV001", status="Delivered")
    pending_order = await _make_order(db_session, order_number="AT-PEND0001", status="Pending")
    cancelled_order = await _make_order(db_session, order_number="AT-CANC0001", status="Cancelled")
    await db_session.commit()

    csrf = await _login_admin(client, "cmsadmin@aethertech.local")

    r_delivered = await client.post(
        "/api/v1/admin/cms/reviews",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "product_id": prod_audio.id,
            "name": "Verified Buyer",
            "rating": 5,
            "text": "Authentic and fast delivery.",
            "order_id": delivered_order.id,
        },
    )
    assert r_delivered.status_code == 201
    assert r_delivered.json()["is_verified_purchase"] is True

    r_pending = await client.post(
        "/api/v1/admin/cms/reviews",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "product_id": prod_audio.id,
            "name": "Pending Buyer",
            "rating": 4,
            "text": "Waiting for delivery.",
            "order_id": pending_order.id,
        },
    )
    assert r_pending.status_code == 201
    assert r_pending.json()["is_verified_purchase"] is False

    r_cancelled = await client.post(
        "/api/v1/admin/cms/reviews",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "product_id": prod_power.id,
            "name": "Cancelled Buyer",
            "rating": 3,
            "text": "Changed mind.",
            "order_id": cancelled_order.id,
        },
    )
    assert r_cancelled.status_code == 201
    assert r_cancelled.json()["is_verified_purchase"] is False

    r_unlinked = await client.post(
        "/api/v1/admin/cms/reviews",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "product_id": prod_power.id,
            "name": "Facebook Reviewer",
            "rating": 4,
            "text": "Bought in store.",
        },
    )
    assert r_unlinked.status_code == 201
    assert r_unlinked.json()["is_verified_purchase"] is False

    # Public reviews list & summary
    client.cookies.clear()
    all_public = await client.get("/api/v1/reviews")
    assert all_public.status_code == 200
    pub_body = all_public.json()
    assert pub_body["total"] == 4
    assert pub_body["total_reviews"] == 4
    assert pub_body["average_rating"] == 4.0
    assert len(pub_body["categories"]) == 2
    verified_map = {item["name"]: item["is_verified_purchase"] for item in pub_body["items"]}
    assert verified_map == {
        "Verified Buyer": True,
        "Pending Buyer": False,
        "Cancelled Buyer": False,
        "Facebook Reviewer": False,
    }

    # Filter by category_id
    by_cat = await client.get(f"/api/v1/reviews?category_id={cat_audio.id}")
    assert by_cat.status_code == 200
    assert by_cat.json()["total"] == 2
    assert all(item["category_id"] == cat_audio.id for item in by_cat.json()["items"])

    # Filter by product_id
    by_prod = await client.get(f"/api/v1/reviews?product_id={prod_power.id}")
    assert by_prod.status_code == 200
    assert by_prod.json()["total"] == 2
    assert all(item["product_id"] == prod_power.id for item in by_prod.json()["items"])
    assert cat_power.id in {c["category_id"] for c in by_prod.json()["categories"]}


# ---------------------------------------------------------------------------
# 4. Public Banners, Pages, FAQs & Contact Form (Honeypot + Rate Limit)
# ---------------------------------------------------------------------------


async def test_public_cms_and_contact_form_honeypot_and_rate_limit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_admin(db_session, email="pubcms@aethertech.local", role=ROLE_ADMIN)
    csrf = await _login_admin(client, "pubcms@aethertech.local")

    # Create active + inactive banners & FAQs & page
    await client.post(
        "/api/v1/admin/cms/banners",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "title": "Second Hero",
            "image_url": "https://cdn.example.test/h2.webp",
            "placement": "hero",
            "sort_order": 2,
            "is_active": True,
        },
    )
    await client.post(
        "/api/v1/admin/cms/banners",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "title": "First Hero",
            "image_url": "https://cdn.example.test/h1.webp",
            "placement": "hero",
            "sort_order": 1,
            "is_active": True,
        },
    )
    await client.post(
        "/api/v1/admin/cms/banners",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "title": "Hidden Promo",
            "image_url": "https://cdn.example.test/p1.webp",
            "placement": "promo",
            "sort_order": 0,
            "is_active": False,
        },
    )
    await client.patch(
        "/api/v1/admin/cms/pages/privacy",
        headers={CSRF_HEADER_NAME: csrf},
        json={"title": "Privacy Policy", "content": "We protect your data.", "is_active": True},
    )
    await client.patch(
        "/api/v1/admin/cms/pages/draft-page",
        headers={CSRF_HEADER_NAME: csrf},
        json={"title": "Draft", "content": "Hidden", "is_active": False},
    )
    await client.post(
        "/api/v1/admin/cms/faqs",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "question": "Warranty?",
            "answer": "Official brand warranty.",
            "category": "Warranty",
            "sort_order": 1,
            "is_active": True,
        },
    )

    client.cookies.clear()
    banners = await client.get("/api/v1/banners?placement=hero")
    assert banners.status_code == 200
    assert [b["title"] for b in banners.json()] == ["First Hero", "Second Hero"]

    page_ok = await client.get("/api/v1/pages/privacy")
    assert page_ok.status_code == 200
    assert page_ok.json()["title"] == "Privacy Policy"
    assert (await client.get("/api/v1/pages/draft-page")).status_code == 404
    assert (await client.get("/api/v1/pages/does-not-exist")).status_code == 404

    faqs = await client.get("/api/v1/faqs?category=Warranty")
    assert faqs.status_code == 200
    assert len(faqs.json()) == 1
    assert faqs.json()[0]["question"] == "Warranty?"

    # Contact form: valid submission saves to DB with normalized phone
    rate_limiter.reset()
    valid = await client.post(
        "/api/v1/contact-messages",
        json={
            "name": "Karim Uddin",
            "phone": "+8801712345678",
            "message": "Is the charger compatible with USB-C PD?",
        },
    )
    assert valid.status_code == 201
    saved = await db_session.scalar(select(ContactMessage))
    assert saved is not None
    assert saved.phone == "01712345678"
    assert saved.status == "new"

    # Honeypot non-empty -> 201 neutral response, NO DB row inserted
    bot = await client.post(
        "/api/v1/contact-messages",
        json={
            "name": "Spam Bot",
            "phone": "01799999999",
            "message": "Buy cheap links now!",
            "website": "https://spam.example",
        },
    )
    assert bot.status_code == 201
    assert await db_session.scalar(select(func.count(ContactMessage.id))) == 1

    # Rate limit: 2 requests already used above, 3 more succeed (total 5), 6th -> 429
    for idx in range(3):
        ok = await client.post(
            "/api/v1/contact-messages",
            json={
                "name": f"User {idx}",
                "phone": f"0175555555{idx}",
                "message": "Quick question about delivery time.",
            },
        )
        assert ok.status_code == 201

    limited = await client.post(
        "/api/v1/contact-messages",
        json={
            "name": "Too Fast",
            "phone": "01766666666",
            "message": "Another rapid message.",
        },
    )
    assert limited.status_code == 429
