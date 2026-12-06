"""Async tests for T04 Brands CRUD, storefront endpoints, audit logs, and RBAC."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from models.audit_log import AuditLog
from models.brand import Brand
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


async def _make_brand(
    db: AsyncSession,
    *,
    name: str = "ASUS",
    slug: str = "asus",
    is_active: bool = True,
    sort_order: int = 0,
) -> Brand:
    brand = Brand(
        name=name,
        slug=slug,
        is_active=is_active,
        sort_order=sort_order,
    )
    db.add(brand)
    await db.commit()
    await db.refresh(brand)
    return brand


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
async def test_rbac_list_brands(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="brand-list")
    res = await client.get("/api/v1/admin/brands")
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
async def test_rbac_get_brand(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    brand = await _make_brand(db_session, name="Lenovo", slug=f"lenovo-{actor_kind}")
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="brand-get")
    res = await client.get(f"/api/v1/admin/brands/{brand.id}")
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
async def test_rbac_create_brand(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix="brand-create",
    )
    res = await client.post(
        "/api/v1/admin/brands",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": f"Logitech {actor_kind}"},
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
async def test_rbac_update_brand(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    brand = await _make_brand(db_session, name="Dell", slug=f"dell-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="brand-upd")
    res = await client.patch(
        f"/api/v1/admin/brands/{brand.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Dell Technologies"},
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
async def test_rbac_delete_brand(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    brand = await _make_brand(db_session, name="Razer", slug=f"razer-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="brand-del")
    res = await client.delete(
        f"/api/v1/admin/brands/{brand.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


async def test_brand_crud_slug_search_public_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="brand-crud")

    # Missing CSRF on POST returns 403.
    no_csrf = await client.post("/api/v1/admin/brands", json={"name": "Corsair"})
    assert no_csrf.status_code == 403

    # Create brand with auto-generated slug.
    create_res = await client.post(
        "/api/v1/admin/brands",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "ASUS Republic of Gamers",
            "image_url": "https://cdn.example.com/brands/asus-rog.webp",
            "sort_order": 1,
        },
    )
    assert create_res.status_code == 201
    brand_data = create_res.json()
    assert brand_data["slug"] == "asus-republic-of-gamers"
    brand_id = brand_data["id"]

    # Duplicate slug returns 409.
    dup_res = await client.post(
        "/api/v1/admin/brands",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "ASUS ROG", "slug": "asus-republic-of-gamers"},
    )
    assert dup_res.status_code == 409

    # Create a second brand for search/pagination/conflict tests.
    second_res = await client.post(
        "/api/v1/admin/brands",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Apple", "slug": "Apple Inc", "sort_order": 2, "is_active": False},
    )
    assert second_res.status_code == 201
    second_data = second_res.json()
    assert second_data["slug"] == "apple-inc"
    second_id = second_data["id"]

    # Updating slug to an existing brand's slug returns 409.
    conflict_patch = await client.patch(
        f"/api/v1/admin/brands/{second_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"slug": "asus-republic-of-gamers"},
    )
    assert conflict_patch.status_code == 409

    # Search and filter admin list.
    search_res = await client.get("/api/v1/admin/brands?search=Republic&is_active=true")
    assert search_res.status_code == 200
    assert search_res.json()["total"] == 1
    assert search_res.json()["items"][0]["id"] == brand_id

    # Public list shows only active brands.
    pub_list = await client.get("/api/v1/brands?page=1&page_size=10")
    assert pub_list.status_code == 200
    assert pub_list.json()["total"] == 1
    assert pub_list.json()["items"][0]["slug"] == "asus-republic-of-gamers"

    # Public detail succeeds for active, returns 404 for inactive or missing.
    pub_detail = await client.get("/api/v1/brands/asus-republic-of-gamers")
    assert pub_detail.status_code == 200
    assert pub_detail.json()["id"] == brand_id
    assert (await client.get("/api/v1/brands/apple-inc")).status_code == 404
    assert (await client.get("/api/v1/brands/nonexistent")).status_code == 404

    # Update brand: clear image_url and deactivate -> hidden from public endpoints.
    upd_res = await client.patch(
        f"/api/v1/admin/brands/{brand_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"image_url": None, "is_active": False, "sort_order": 5},
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["image_url"] is None
    assert upd_res.json()["is_active"] is False
    assert upd_res.json()["sort_order"] == 5

    assert (await client.get("/api/v1/brands/asus-republic-of-gamers")).status_code == 404
    assert (await client.get("/api/v1/brands")).json()["total"] == 0

    # Delete brands cleanly.
    assert (
        await client.delete(
            f"/api/v1/admin/brands/{brand_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/admin/brands/{second_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 200

    # Missing brand returns 404.
    assert (await client.get(f"/api/v1/admin/brands/{brand_id}")).status_code == 404

    audit_actions = list(
        (
            await db_session.scalars(
                select(AuditLog.action)
                .where(AuditLog.entity == f"brand:{brand_id}")
                .order_by(AuditLog.id.asc())
            )
        ).all()
    )
    assert audit_actions == ["brand.created", "brand.updated", "brand.deleted"]
