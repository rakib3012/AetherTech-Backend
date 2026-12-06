"""Async tests for T06 Collections, automatic groups, single-badge rule, and RBAC."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.constants import (
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from models.audit_log import AuditLog
from models.base import utc_now
from models.category import Category
from models.collection import Collection, CollectionProduct
from models.product import Product
from models.product_image import ProductImage
from models.product_variant import ProductVariant
from services import collection_service
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _login_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    actor_kind: str,
    email_prefix: str,
) -> str:
    if actor_kind in {ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR}:
        email = f"{email_prefix}-{actor_kind}@aethertech.local"
        await make_admin(
            db_session,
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


async def _make_category(db: AsyncSession, *, slug: str = "laptops") -> Category:
    category = Category(name="Laptops", slug=slug, is_active=True, sort_order=0)
    db.add(category)
    await db.commit()
    await db.refresh(category)
    return category


async def _make_product(
    db: AsyncSession,
    *,
    category_id: int,
    name: str,
    slug: str,
    price: Decimal = Decimal("1000.00"),
    offer_price: Decimal | None = None,
    is_active: bool = True,
    deleted_at: datetime | None = None,
    best_selling_pin: bool = False,
    created_at: datetime | None = None,
    stock: int = 5,
    image_url: str | None = None,
) -> Product:
    now = created_at or utc_now()
    product = Product(
        name=name,
        slug=slug,
        category_id=category_id,
        product_type="single",
        price=price,
        offer_price=offer_price,
        specs={},
        best_selling_pin=best_selling_pin,
        is_active=is_active,
        deleted_at=deleted_at,
        created_at=now,
        updated_at=now,
        variants=[
            ProductVariant(
                sku=f"SKU-{slug.upper()}",
                options={"color": "Black"},
                price=price,
                stock=stock,
                track_stock=True,
                low_stock_alert=3,
                unit_cost=Decimal("650.00"),
                is_active=True,
            )
        ],
        images=(
            [
                ProductImage(
                    url=image_url,
                    storage_key=f"products/{slug}/img.webp",
                    position=0,
                )
            ]
            if image_url is not None
            else []
        ),
    )
    db.add(product)
    await db.commit()
    await db.refresh(product)
    return product


async def _make_collection(
    db: AsyncSession,
    *,
    name: str = "Winter Deals",
    slug: str = "winter-deals",
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
    is_active: bool = True,
    show_on_home: bool = False,
    home_position: int = 0,
    product_ids: list[int] | None = None,
) -> Collection:
    collection = Collection(
        name=name,
        slug=slug,
        banner_url="https://cdn.example.com/collections/winter.webp",
        description="Curated winter deals.",
        starts_at=starts_at,
        ends_at=ends_at,
        is_active=is_active,
        show_on_home=show_on_home,
        home_position=home_position,
        seo={"title": f"{name} SEO", "description": "SEO description"},
    )
    db.add(collection)
    await db.flush()
    if product_ids:
        for idx, pid in enumerate(product_ids):
            db.add(
                CollectionProduct(
                    collection_id=collection.id,
                    product_id=pid,
                    position=idx,
                )
            )
    await db.commit()
    await db.refresh(collection)
    return collection


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_list_collections(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="col-list")
    res = await client.get("/api/v1/admin/collections")
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_get_collection(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    col = await _make_collection(db_session, slug=f"get-col-{actor_kind}")
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="col-get")
    res = await client.get(f"/api/v1/admin/collections/{col.id}")
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 201),
        (ROLE_ADMIN, 201),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_create_collection(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="col-create")
    res = await client.post(
        "/api/v1/admin/collections",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": f"Eid Collection {actor_kind}"},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_update_collection(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    col = await _make_collection(db_session, slug=f"upd-col-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="col-upd")
    res = await client.patch(
        f"/api/v1/admin/collections/{col.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Updated Deals"},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_delete_collection(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    col = await _make_collection(db_session, slug=f"del-col-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="col-del")
    res = await client.delete(
        f"/api/v1/admin/collections/{col.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_assign_collection_products(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, slug=f"cat-assign-{actor_kind}")
    prod = await _make_product(
        db_session,
        category_id=cat.id,
        name="Router",
        slug=f"router-{actor_kind}",
    )
    col = await _make_collection(db_session, slug=f"assign-col-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="col-assign")
    res = await client.put(
        f"/api/v1/admin/collections/{col.id}/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={"product_ids": [prod.id]},
    )
    assert res.status_code == expected_status


async def test_admin_collection_crud_csrf_validation_assignment_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cat = await _make_category(db_session, slug="crud-cat")
    older_time = utc_now() - timedelta(days=10)
    newer_time = utc_now() - timedelta(days=1)
    prod_old = await _make_product(
        db_session,
        category_id=cat.id,
        name="Older Product",
        slug="older-product",
        created_at=older_time,
        image_url="https://cdn.example.com/old.webp",
    )
    prod_new = await _make_product(
        db_session,
        category_id=cat.id,
        name="Newer Product",
        slug="newer-product",
        created_at=newer_time,
        image_url="https://cdn.example.com/new.webp",
    )
    prod_deleted = await _make_product(
        db_session,
        category_id=cat.id,
        name="Deleted Product",
        slug="deleted-product",
        is_active=False,
        deleted_at=utc_now(),
    )

    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="col-crud")

    # Missing CSRF rejected with 403 across state-changing endpoints.
    no_csrf_create = await client.post("/api/v1/admin/collections", json={"name": "No CSRF"})
    assert no_csrf_create.status_code == 403

    now = datetime.now(UTC)
    start_dt = (now - timedelta(days=1)).isoformat()
    end_dt = (now + timedelta(days=7)).isoformat()

    create_res = await client.post(
        "/api/v1/admin/collections",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Eid Tech Deals!",
            "banner_url": "https://cdn.example.com/eid.webp",
            "description": "Best gadget deals for Eid",
            "starts_at": start_dt,
            "ends_at": end_dt,
            "is_active": True,
            "show_on_home": True,
            "home_position": 2,
            "seo": {"title": "Eid Deals", "description": "Save on tech"},
        },
    )
    assert create_res.status_code == 201
    created = create_res.json()
    col_id = created["id"]
    assert created["slug"] == "eid-tech-deals"
    assert created["product_count"] == 0
    assert created["seo"] == {"title": "Eid Deals", "description": "Save on tech"}

    # Missing CSRF on PATCH, PUT, DELETE -> 403.
    assert (
        await client.patch(f"/api/v1/admin/collections/{col_id}", json={"name": "X"})
    ).status_code == 403
    assert (
        await client.put(
            f"/api/v1/admin/collections/{col_id}/products",
            json={"product_ids": [prod_old.id]},
        )
    ).status_code == 403
    assert (await client.delete(f"/api/v1/admin/collections/{col_id}")).status_code == 403

    # Duplicate slug -> 409.
    dup_res = await client.post(
        "/api/v1/admin/collections",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Another Eid", "slug": "eid-tech-deals"},
    )
    assert dup_res.status_code == 409

    # Invalid date window on create -> 422.
    bad_window_create = await client.post(
        "/api/v1/admin/collections",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Bad Window",
            "starts_at": (now + timedelta(days=5)).isoformat(),
            "ends_at": (now + timedelta(days=1)).isoformat(),
        },
    )
    assert bad_window_create.status_code == 422

    # Invalid date window on partial PATCH -> 422.
    bad_window_patch = await client.patch(
        f"/api/v1/admin/collections/{col_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"ends_at": (now - timedelta(days=10)).isoformat()},
    )
    assert bad_window_patch.status_code == 422

    # Update collection fields.
    upd_res = await client.patch(
        f"/api/v1/admin/collections/{col_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Eid Mega Deals", "home_position": 1},
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["name"] == "Eid Mega Deals"
    assert upd_res.json()["home_position"] == 1

    # Clear optional nullable fields via PATCH (starts_at: null, ends_at: null, banner_url: "").
    clear_res = await client.patch(
        f"/api/v1/admin/collections/{col_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"starts_at": None, "ends_at": None, "banner_url": ""},
    )
    assert clear_res.status_code == 200
    cleared = clear_res.json()
    assert cleared["starts_at"] is None
    assert cleared["ends_at"] is None
    assert cleared["banner_url"] is None

    # 404 on non-existent collection_id for PATCH, PUT .../products, and DELETE.
    missing_patch = await client.patch(
        "/api/v1/admin/collections/999999",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Missing"},
    )
    assert missing_patch.status_code == 404

    missing_put = await client.put(
        "/api/v1/admin/collections/999999/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={"product_ids": [prod_old.id]},
    )
    assert missing_put.status_code == 404

    missing_delete = await client.delete(
        "/api/v1/admin/collections/999999",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert missing_delete.status_code == 404

    # Duplicate product_ids rejected with 422.
    dup_assign = await client.put(
        f"/api/v1/admin/collections/{col_id}/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={"product_ids": [prod_old.id, prod_old.id]},
    )
    assert dup_assign.status_code == 422

    # Unknown or soft-deleted product rejected with 404.
    missing_assign = await client.put(
        f"/api/v1/admin/collections/{col_id}/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={"product_ids": [prod_old.id, 999999]},
    )
    assert missing_assign.status_code == 404

    deleted_assign = await client.put(
        f"/api/v1/admin/collections/{col_id}/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={"product_ids": [prod_deleted.id]},
    )
    assert deleted_assign.status_code == 404

    # Assign with manual order preserved: [prod_old, prod_new].
    assign_manual = await client.put(
        f"/api/v1/admin/collections/{col_id}/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={"product_ids": [prod_old.id, prod_new.id]},
    )
    assert assign_manual.status_code == 200
    detail = assign_manual.json()
    assert detail["product_count"] == 2
    assert [p["id"] for p in detail["products"]] == [prod_old.id, prod_new.id]
    assert [p["position"] for p in detail["products"]] == [0, 1]
    for prod_summary in detail["products"]:
        assert "unit_cost" not in prod_summary

    # Assign with sort_by_newest=True -> newest first (prod_new then prod_old).
    assign_newest = await client.put(
        f"/api/v1/admin/collections/{col_id}/products",
        headers={CSRF_HEADER_NAME: csrf},
        json={"product_ids": [prod_old.id, prod_new.id], "sort_by_newest": True},
    )
    assert assign_newest.status_code == 200
    newest_detail = assign_newest.json()
    assert [p["id"] for p in newest_detail["products"]] == [prod_new.id, prod_old.id]
    assert [p["position"] for p in newest_detail["products"]] == [0, 1]

    # Admin list reflects product_count and filters.
    list_res = await client.get(
        "/api/v1/admin/collections",
        params={"search": "mega", "show_on_home": "true"},
    )
    assert list_res.status_code == 200
    list_data = list_res.json()
    assert list_data["total"] == 1
    assert list_data["items"][0]["product_count"] == 2

    # Delete collection.
    del_res = await client.delete(
        f"/api/v1/admin/collections/{col_id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert del_res.status_code == 200
    assert (await client.get(f"/api/v1/admin/collections/{col_id}")).status_code == 404

    # Audit log entries recorded for all actions.
    audit_actions = list(
        (
            await db_session.scalars(
                select(AuditLog.action)
                .where(AuditLog.entity == f"collection:{col_id}")
                .order_by(AuditLog.id.asc())
            )
        ).all()
    )
    assert audit_actions == [
        "collection.created",
        "collection.updated",
        "collection.updated",
        "collection_products.updated",
        "collection_products.updated",
        "collection.deleted",
    ]


async def test_public_collection_visibility_date_window_empty_hiding_and_home_order(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    cat = await _make_category(db_session, slug="public-cat")
    now = utc_now()

    active_p1 = await _make_product(
        db_session,
        category_id=cat.id,
        name="Active One",
        slug="active-one",
        price=Decimal("2000.00"),
        offer_price=Decimal("1500.00"),
        image_url="https://cdn.example.com/p1.webp",
    )
    active_p2 = await _make_product(
        db_session,
        category_id=cat.id,
        name="Active Two",
        slug="active-two",
        price=Decimal("3000.00"),
        stock=0,
    )
    inactive_p = await _make_product(
        db_session,
        category_id=cat.id,
        name="Inactive Product",
        slug="inactive-product",
        is_active=False,
    )
    deleted_p = await _make_product(
        db_session,
        category_id=cat.id,
        name="Soft Deleted Product",
        slug="soft-deleted-product",
        is_active=True,
        deleted_at=now,
    )

    # Hidden collections:
    await _make_collection(
        db_session,
        name="Inactive Collection",
        slug="inactive-col",
        is_active=False,
        show_on_home=True,
        product_ids=[active_p1.id],
    )
    await _make_collection(
        db_session,
        name="Upcoming Collection",
        slug="upcoming-col",
        starts_at=now + timedelta(days=2),
        ends_at=now + timedelta(days=5),
        show_on_home=True,
        product_ids=[active_p1.id],
    )
    await _make_collection(
        db_session,
        name="Expired Collection",
        slug="expired-col",
        starts_at=now - timedelta(days=10),
        ends_at=now - timedelta(days=1),
        show_on_home=True,
        product_ids=[active_p1.id],
    )
    await _make_collection(
        db_session,
        name="Empty Collection",
        slug="empty-col",
        show_on_home=True,
        product_ids=[],
    )
    await _make_collection(
        db_session,
        name="Only Inactive Or Deleted",
        slug="inactive-only-col",
        show_on_home=True,
        product_ids=[inactive_p.id, deleted_p.id],
    )

    # Visible collections:
    await _make_collection(
        db_session,
        name="Home Second",
        slug="home-second",
        starts_at=now - timedelta(hours=1),
        ends_at=now + timedelta(days=3),
        show_on_home=True,
        home_position=5,
        product_ids=[active_p2.id, inactive_p.id, active_p1.id],
    )
    await _make_collection(
        db_session,
        name="Home First",
        slug="home-first",
        show_on_home=True,
        home_position=1,
        product_ids=[active_p1.id],
    )
    await _make_collection(
        db_session,
        name="Catalog Only",
        slug="catalog-only",
        show_on_home=False,
        home_position=0,
        product_ids=[active_p1.id],
    )

    # Public list returns all 3 visible collections ordered by home_position ASC.
    all_res = await client.get("/api/v1/collections")
    assert all_res.status_code == 200
    all_slugs = [item["slug"] for item in all_res.json()]
    assert all_slugs == ["catalog-only", "home-first", "home-second"]

    # home_only=True filters to show_on_home=True in home_position order; limit works.
    home_res = await client.get("/api/v1/collections", params={"home_only": "true"})
    assert home_res.status_code == 200
    assert [item["slug"] for item in home_res.json()] == ["home-first", "home-second"]

    limited_home = await client.get(
        "/api/v1/collections",
        params={"home_only": "true", "limit": 1},
    )
    assert limited_home.status_code == 200
    assert [item["slug"] for item in limited_home.json()] == ["home-first"]

    # Hidden slugs return 404.
    for hidden_slug in (
        "inactive-col",
        "upcoming-col",
        "expired-col",
        "empty-col",
        "inactive-only-col",
        "non-existent",
    ):
        res = await client.get(f"/api/v1/collections/{hidden_slug}")
        assert res.status_code == 404, f"Expected 404 for {hidden_slug}"

    # Visible detail excludes inactive/deleted products, preserves manual order, hides unit_cost.
    detail_res = await client.get("/api/v1/collections/home-second")
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert detail["product_count"] == 2
    assert [p["slug"] for p in detail["products"]] == ["active-two", "active-one"]
    assert detail["products"][0]["in_stock"] is False
    assert detail["products"][1]["in_stock"] is True
    assert detail["products"][1]["primary_image_url"] == "https://cdn.example.com/p1.webp"
    assert detail["products"][1]["badge"] == {
        "type": "discount",
        "label": "25% OFF",
        "discount_percent": 25,
    }
    for card in detail["products"]:
        assert "unit_cost" not in card


async def test_automatic_groups_and_single_badge_rule(
    client: AsyncClient,
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    cat = await _make_category(db_session, slug="auto-cat")
    now = utc_now()
    recent_time = now - timedelta(days=5)
    old_time = now - timedelta(days=45)

    # 1. Recent + Offer + Pinned -> should get ONLY "discount" badge (20% OFF).
    p_offer_new_pin = await _make_product(
        db_session,
        category_id=cat.id,
        name="Offer New Pin",
        slug="offer-new-pin",
        price=Decimal("1000.00"),
        offer_price=Decimal("800.00"),
        best_selling_pin=True,
        created_at=recent_time,
    )
    # 2. Recent + No Offer + Pinned -> should get ONLY "new" badge.
    p_new_pin = await _make_product(
        db_session,
        category_id=cat.id,
        name="New Pin",
        slug="new-pin",
        price=Decimal("1500.00"),
        offer_price=None,
        best_selling_pin=True,
        created_at=recent_time,
    )
    # 3. Old + No Offer + Pinned -> should get "best_selling" badge.
    p_old_pin = await _make_product(
        db_session,
        category_id=cat.id,
        name="Old Pin",
        slug="old-pin",
        price=Decimal("2000.00"),
        offer_price=None,
        best_selling_pin=True,
        created_at=old_time,
    )
    # 4. Old + No Offer + Unpinned -> should get None badge.
    p_old_plain = await _make_product(
        db_session,
        category_id=cat.id,
        name="Old Plain",
        slug="old-plain",
        price=Decimal("2500.00"),
        offer_price=None,
        best_selling_pin=False,
        created_at=old_time,
    )
    # 5. Old + Offer + Unpinned -> in Offers, badge="discount" (10% OFF).
    p_old_offer = await _make_product(
        db_session,
        category_id=cat.id,
        name="Old Offer",
        slug="old-offer",
        price=Decimal("1000.00"),
        offer_price=Decimal("900.00"),
        best_selling_pin=False,
        created_at=old_time,
    )
    # 6. Inactive & soft-deleted offer/new/pinned products must NEVER appear.
    await _make_product(
        db_session,
        category_id=cat.id,
        name="Inactive Offer",
        slug="inactive-offer",
        price=Decimal("1000.00"),
        offer_price=Decimal("500.00"),
        is_active=False,
        best_selling_pin=True,
        created_at=recent_time,
    )
    await _make_product(
        db_session,
        category_id=cat.id,
        name="Deleted Offer",
        slug="deleted-offer",
        price=Decimal("1000.00"),
        offer_price=Decimal("500.00"),
        is_active=True,
        deleted_at=now,
        best_selling_pin=True,
        created_at=recent_time,
    )

    # Unit tests for resolve_product_badge priority & rounding clamp.
    best_ids = {p_offer_new_pin.id, p_new_pin.id, p_old_pin.id}
    b1 = collection_service.resolve_product_badge(
        p_offer_new_pin,
        now=now,
        new_arrivals_days=30,
        best_selling_ids=best_ids,
    )
    assert b1 is not None
    assert b1.type == "discount"
    assert b1.label == "20% OFF"
    assert b1.discount_percent == 20

    b2 = collection_service.resolve_product_badge(
        p_new_pin,
        now=now,
        new_arrivals_days=30,
        best_selling_ids=best_ids,
    )
    assert b2 is not None
    assert b2.type == "new"
    assert b2.label == "New"
    assert b2.discount_percent is None

    b3 = collection_service.resolve_product_badge(
        p_old_pin,
        now=now,
        new_arrivals_days=30,
        best_selling_ids=best_ids,
    )
    assert b3 is not None
    assert b3.type == "best_selling"
    assert b3.label == "Best Selling"
    assert b3.discount_percent is None

    b4 = collection_service.resolve_product_badge(
        p_old_plain,
        now=now,
        new_arrivals_days=30,
        best_selling_ids=best_ids,
    )
    assert b4 is None

    # Tiny discount rounds to 0 -> clamped to 1% OFF.
    tiny_discount_product = Product(
        name="Tiny Discount",
        slug="tiny-discount",
        category_id=cat.id,
        product_type="single",
        price=Decimal("1000.00"),
        offer_price=Decimal("999.00"),
        specs={},
        created_at=old_time,
    )
    b_tiny = collection_service.resolve_product_badge(
        tiny_discount_product,
        now=now,
        new_arrivals_days=30,
        best_selling_ids=set(),
    )
    assert b_tiny is not None
    assert b_tiny.discount_percent == 1
    assert b_tiny.label == "1% OFF"

    # Offers automatic group endpoint.
    offers_res = await client.get("/api/v1/collections/groups/offers")
    assert offers_res.status_code == 200
    offers_data = offers_res.json()
    assert offers_data["key"] == "offers"
    assert offers_data["total"] == 2
    assert [item["slug"] for item in offers_data["items"]] == ["offer-new-pin", "old-offer"]
    assert offers_data["items"][0]["badge"]["type"] == "discount"
    assert offers_data["items"][1]["badge"]["discount_percent"] == 10

    # New Arrivals automatic group endpoint (respects 30-day window).
    new_res = await client.get("/api/v1/collections/groups/new-arrivals")
    assert new_res.status_code == 200
    new_data = new_res.json()
    assert new_data["key"] == "new_arrivals"
    assert new_data["total"] == 2
    assert {item["slug"] for item in new_data["items"]} == {"offer-new-pin", "new-pin"}
    badges_by_slug = {item["slug"]: item["badge"] for item in new_data["items"]}
    assert badges_by_slug["offer-new-pin"]["type"] == "discount"
    assert badges_by_slug["new-pin"]["type"] == "new"

    # Best Selling automatic group endpoint (pinned items).
    best_res = await client.get("/api/v1/collections/groups/best-selling")
    assert best_res.status_code == 200
    best_data = best_res.json()
    assert best_data["key"] == "best_selling"
    assert best_data["total"] == 3
    best_badges = {item["slug"]: item["badge"] for item in best_data["items"]}
    assert best_badges["offer-new-pin"]["type"] == "discount"
    assert best_badges["new-pin"]["type"] == "new"
    assert best_badges["old-pin"]["type"] == "best_selling"

    # Service-level delivered_units_by_product ranking + BEST_SELLING_COUNT limit support.
    limited_settings = test_settings.model_copy(update={"BEST_SELLING_COUNT": 4})
    ranked_group = await collection_service.list_best_selling_group(
        db_session,
        settings=limited_settings,
        page=1,
        page_size=10,
        now=now,
        delivered_units_by_product={
            p_old_plain.id: 50,
            p_old_offer.id: 10,
        },
    )
    assert ranked_group.total == 4
    ranked_slugs = [item.slug for item in ranked_group.items]
    # 3 pinned items are forced in first, then top delivered unpinned item (p_old_plain with 50).
    assert set(ranked_slugs[:3]) == {"offer-new-pin", "new-pin", "old-pin"}
    assert ranked_slugs[3] == "old-plain"
    assert "old-offer" not in ranked_slugs
