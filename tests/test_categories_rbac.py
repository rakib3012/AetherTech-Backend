"""Async tests for T02 Golden Path Categories CRUD, hierarchy, storefront tree, and RBAC."""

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
from models.category import Category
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


async def _make_category(
    db: AsyncSession,
    *,
    name: str = "Laptops",
    slug: str = "laptops",
    parent_id: int | None = None,
    is_active: bool = True,
    sort_order: int = 0,
) -> Category:
    category = Category(
        name=name,
        slug=slug,
        parent_id=parent_id,
        is_active=is_active,
        sort_order=sort_order,
    )
    db.add(category)
    await db.commit()
    await db.refresh(category)
    return category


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
async def test_rbac_list_categories(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="cat-list")
    res = await client.get("/api/v1/admin/categories")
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
async def test_rbac_get_category(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, name="Monitors", slug=f"monitors-{actor_kind}")
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="cat-get")
    res = await client.get(f"/api/v1/admin/categories/{cat.id}")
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
async def test_rbac_create_category(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="cat-create")
    res = await client.post(
        "/api/v1/admin/categories",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": f"Audio {actor_kind}"},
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
async def test_rbac_update_category(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, name="Keyboards", slug=f"keyboards-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="cat-upd")
    res = await client.patch(
        f"/api/v1/admin/categories/{cat.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Mechanical Keyboards"},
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
async def test_rbac_delete_category(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    cat = await _make_category(db_session, name="Mice", slug=f"mice-{actor_kind}")
    csrf = await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="cat-del")
    res = await client.delete(
        f"/api/v1/admin/categories/{cat.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


async def test_category_crud_slug_hierarchy_search_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="crud")

    # Missing CSRF on POST returns 403.
    no_csrf = await client.post("/api/v1/admin/categories", json={"name": "Accessories"})
    assert no_csrf.status_code == 403

    # Create parent category with auto-generated slug.
    parent_res = await client.post(
        "/api/v1/admin/categories",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Gaming Laptops & PCs",
            "image_url": "https://cdn.example.com/cat/gaming.webp",
            "sort_order": 1,
        },
    )
    assert parent_res.status_code == 201
    parent_data = parent_res.json()
    assert parent_data["slug"] == "gaming-laptops-pcs"
    parent_id = parent_data["id"]

    # Duplicate slug returns 409.
    dup_res = await client.post(
        "/api/v1/admin/categories",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Gaming Laptops", "slug": "gaming-laptops-pcs"},
    )
    assert dup_res.status_code == 409

    # Missing parent_id returns 404.
    missing_parent = await client.post(
        "/api/v1/admin/categories",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Orphan", "parent_id": 99999},
    )
    assert missing_parent.status_code == 404

    # Create child category.
    child_res = await client.post(
        "/api/v1/admin/categories",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "RTX Laptops", "parent_id": parent_id, "sort_order": 2},
    )
    assert child_res.status_code == 201
    child_id = child_res.json()["id"]

    # Self-parenting and cycle rejection (422).
    self_parent = await client.patch(
        f"/api/v1/admin/categories/{parent_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"parent_id": parent_id},
    )
    assert self_parent.status_code == 422

    cycle_res = await client.patch(
        f"/api/v1/admin/categories/{parent_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"parent_id": child_id},
    )
    assert cycle_res.status_code == 422

    # Deleting parent while child exists returns 409.
    del_parent_blocked = await client.delete(
        f"/api/v1/admin/categories/{parent_id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert del_parent_blocked.status_code == 409

    # Search and filter admin list.
    search_res = await client.get("/api/v1/admin/categories?search=RTX&page=1&page_size=10")
    assert search_res.status_code == 200
    assert search_res.json()["total"] == 1
    assert search_res.json()["items"][0]["slug"] == "rtx-laptops"

    # Public tree shows parent -> child.
    tree_res = await client.get("/api/v1/categories")
    assert tree_res.status_code == 200
    tree = tree_res.json()
    assert len(tree) == 1
    assert tree[0]["slug"] == "gaming-laptops-pcs"
    assert tree[0]["children"][0]["slug"] == "rtx-laptops"

    # Public get by slug succeeds when active.
    pub_slug = await client.get("/api/v1/categories/rtx-laptops")
    assert pub_slug.status_code == 200
    assert pub_slug.json()["id"] == child_id

    # Clear parent_id to null and disable child -> hidden from public endpoints.
    clear_and_disable = await client.patch(
        f"/api/v1/admin/categories/{child_id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"parent_id": None, "is_active": False},
    )
    assert clear_and_disable.status_code == 200
    assert clear_and_disable.json()["parent_id"] is None
    assert clear_and_disable.json()["is_active"] is False

    assert (await client.get("/api/v1/categories/rtx-laptops")).status_code == 404
    tree_after = (await client.get("/api/v1/categories")).json()
    assert len(tree_after[0]["children"]) == 0

    # Now both child and parent can be deleted cleanly.
    assert (
        await client.delete(
            f"/api/v1/admin/categories/{child_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/v1/admin/categories/{parent_id}",
            headers={CSRF_HEADER_NAME: csrf},
        )
    ).status_code == 200

    audit_actions = list(
        (
            await db_session.scalars(
                select(AuditLog.action).where(AuditLog.entity == f"category:{child_id}")
            )
        ).all()
    )
    assert audit_actions == ["category.created", "category.updated", "category.deleted"]
