"""Async tests for T03 Admin and Operator user management, rules, audit, and RBAC."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    ADMIN_AUTH_COOKIE,
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from models.audit_log import AuditLog
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _login_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    actor_kind: str,
    email_prefix: str,
) -> str:
    """Authenticate an actor by kind and return their CSRF token (empty for anonymous)."""
    if actor_kind in {ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR}:
        await make_admin(
            db_session,
            email=f"{email_prefix}-{actor_kind}@aethertech.local",
            password="RolePassword123!",
            role=actor_kind,
        )
        res = await client.post(
            "/api/v1/admin/auth/login",
            json={
                "email": f"{email_prefix}-{actor_kind}@aethertech.local",
                "password": "RolePassword123!",
            },
        )
        assert res.status_code == 200
        return str(res.json()["csrf_token"])

    if actor_kind == "customer":
        phone_tail = f"{abs(hash(email_prefix)) % 100000000:08d}"
        phone = f"017{phone_tail}"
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
async def test_rbac_list_staff_users(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix="list")
    res = await client.get("/api/v1/admin/users")
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "target_role", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, ROLE_OPERATOR, 200),
        (ROLE_ADMIN, ROLE_OPERATOR, 200),
        (ROLE_OPERATOR, ROLE_OPERATOR, 403),
        ("customer", ROLE_OPERATOR, 401),
        ("anonymous", ROLE_OPERATOR, 401),
        (ROLE_SUPER_ADMIN, ROLE_ADMIN, 200),
        (ROLE_ADMIN, ROLE_ADMIN, 403),
        (ROLE_OPERATOR, ROLE_ADMIN, 403),
    ],
)
async def test_rbac_get_staff_user(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    target_role: str,
    expected_status: int,
) -> None:
    target = await make_admin(
        db_session,
        email=f"target-get-{actor_kind}-{target_role}@aethertech.local",
        role=target_role,
    )
    await _login_actor(client, db_session, actor_kind=actor_kind, email_prefix=f"get-{target_role}")
    res = await client.get(f"/api/v1/admin/users/{target.id}")
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "create_role", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, ROLE_OPERATOR, 201),
        (ROLE_ADMIN, ROLE_OPERATOR, 201),
        (ROLE_OPERATOR, ROLE_OPERATOR, 403),
        ("customer", ROLE_OPERATOR, 401),
        ("anonymous", ROLE_OPERATOR, 401),
        (ROLE_SUPER_ADMIN, ROLE_ADMIN, 201),
        (ROLE_ADMIN, ROLE_ADMIN, 403),
        (ROLE_OPERATOR, ROLE_ADMIN, 403),
        ("customer", ROLE_ADMIN, 401),
        ("anonymous", ROLE_ADMIN, 401),
    ],
)
async def test_rbac_create_staff_user(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    create_role: str,
    expected_status: int,
) -> None:
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix=f"create-{create_role}",
    )
    res = await client.post(
        "/api/v1/admin/users",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "New Staff",
            "email": f"new-{actor_kind}-{create_role}@aethertech.local",
            "password": "StaffPassword123!",
            "role": create_role,
        },
    )
    assert res.status_code == expected_status
    if expected_status == 201:
        assert res.json()["role"] == create_role
        assert "password_hash" not in res.json()


@pytest.mark.parametrize(
    ("actor_kind", "target_role", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, ROLE_OPERATOR, 200),
        (ROLE_ADMIN, ROLE_OPERATOR, 200),
        (ROLE_OPERATOR, ROLE_OPERATOR, 403),
        ("customer", ROLE_OPERATOR, 401),
        ("anonymous", ROLE_OPERATOR, 401),
        (ROLE_SUPER_ADMIN, ROLE_ADMIN, 200),
        (ROLE_ADMIN, ROLE_ADMIN, 403),
        (ROLE_OPERATOR, ROLE_ADMIN, 403),
    ],
)
async def test_rbac_update_staff_user(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    target_role: str,
    expected_status: int,
) -> None:
    target = await make_admin(
        db_session,
        email=f"target-upd-{actor_kind}-{target_role}@aethertech.local",
        role=target_role,
    )
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix=f"upd-{target_role}",
    )
    res = await client.patch(
        f"/api/v1/admin/users/{target.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"name": "Updated Staff Name"},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "target_role", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, ROLE_OPERATOR, 200),
        (ROLE_ADMIN, ROLE_OPERATOR, 200),
        (ROLE_OPERATOR, ROLE_OPERATOR, 403),
        ("customer", ROLE_OPERATOR, 401),
        ("anonymous", ROLE_OPERATOR, 401),
        (ROLE_SUPER_ADMIN, ROLE_ADMIN, 200),
        (ROLE_ADMIN, ROLE_ADMIN, 403),
        (ROLE_OPERATOR, ROLE_ADMIN, 403),
    ],
)
async def test_rbac_delete_staff_user(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    target_role: str,
    expected_status: int,
) -> None:
    target = await make_admin(
        db_session,
        email=f"target-del-{actor_kind}-{target_role}@aethertech.local",
        role=target_role,
    )
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix=f"del-{target_role}",
    )
    res = await client.delete(
        f"/api/v1/admin/users/{target.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 403),
        (ROLE_OPERATOR, 403),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_reset_operator_password(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    operator = await make_admin(
        db_session,
        email=f"target-rst-{actor_kind}@aethertech.local",
        role=ROLE_OPERATOR,
    )
    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=actor_kind,
        email_prefix="rst",
    )
    res = await client.post(
        f"/api/v1/admin/users/{operator.id}/reset-password",
        headers={CSRF_HEADER_NAME: csrf},
        json={"new_password": "ResetPassword123!"},
    )
    assert res.status_code == expected_status


async def test_last_super_admin_cannot_be_deleted_disabled_or_demoted(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    super_admin = await make_admin(
        db_session,
        email="sole-super@aethertech.local",
        password="SuperPassword123!",
        role=ROLE_SUPER_ADMIN,
    )
    login_res = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": "sole-super@aethertech.local", "password": "SuperPassword123!"},
    )
    assert login_res.status_code == 200
    csrf = login_res.json()["csrf_token"]

    demote_res = await client.patch(
        f"/api/v1/admin/users/{super_admin.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"role": ROLE_ADMIN},
    )
    assert demote_res.status_code == 409

    disable_res = await client.patch(
        f"/api/v1/admin/users/{super_admin.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"is_active": False},
    )
    assert disable_res.status_code == 409

    delete_res = await client.delete(
        f"/api/v1/admin/users/{super_admin.id}",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert delete_res.status_code == 409


async def test_admin_scope_filtering_promotion_guard_and_duplicate_email(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_admin(db_session, email="hidden-admin@aethertech.local", role=ROLE_ADMIN)
    op = await make_admin(db_session, email="visible-op@aethertech.local", role=ROLE_OPERATOR)
    csrf = await _login_actor(client, db_session, actor_kind=ROLE_ADMIN, email_prefix="scope")

    # Admin list returns operators only.
    list_res = await client.get("/api/v1/admin/users")
    assert list_res.status_code == 200
    roles_seen = {item["role"] for item in list_res.json()["items"]}
    assert roles_seen == {ROLE_OPERATOR}

    # Admin cannot explicitly filter for admin accounts.
    filter_admin = await client.get("/api/v1/admin/users?role=admin")
    assert filter_admin.status_code == 403

    # Admin cannot promote an Operator to Admin.
    promote = await client.patch(
        f"/api/v1/admin/users/{op.id}",
        headers={CSRF_HEADER_NAME: csrf},
        json={"role": ROLE_ADMIN},
    )
    assert promote.status_code == 403

    # Duplicate email returns 409.
    dup = await client.post(
        "/api/v1/admin/users",
        headers={CSRF_HEADER_NAME: csrf},
        json={
            "name": "Dup Op",
            "email": "VISIBLE-OP@aethertech.local",
            "password": "Password123!",
            "role": ROLE_OPERATOR,
        },
    )
    assert dup.status_code == 409


async def test_operator_password_reset_disable_revokes_session_and_audits(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    op = await make_admin(
        db_session,
        email="op-session@aethertech.local",
        password="InitialOpPass123!",
        role=ROLE_OPERATOR,
    )
    op_login = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": "op-session@aethertech.local", "password": "InitialOpPass123!"},
    )
    assert op_login.status_code == 200
    op_cookie = op_login.cookies.get(ADMIN_AUTH_COOKIE)
    assert op_cookie is not None
    client.cookies.clear()

    other_admin = await make_admin(
        db_session,
        email="other-admin@aethertech.local",
        role=ROLE_ADMIN,
    )
    super_csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="audit",
    )

    # Cannot use reset-password on a non-Operator account.
    bad_target = await client.post(
        f"/api/v1/admin/users/{other_admin.id}/reset-password",
        headers={CSRF_HEADER_NAME: super_csrf},
        json={"new_password": "NewPassword123!"},
    )
    assert bad_target.status_code == 422

    # Missing CSRF on reset-password fails with 403.
    no_csrf = await client.post(
        f"/api/v1/admin/users/{op.id}/reset-password",
        json={"new_password": "NewPassword123!"},
    )
    assert no_csrf.status_code == 403

    # Super Admin resets Operator password -> revokes Operator session & writes audit log.
    reset_ok = await client.post(
        f"/api/v1/admin/users/{op.id}/reset-password",
        headers={CSRF_HEADER_NAME: super_csrf},
        json={"new_password": "ResetOpPass123!"},
    )
    assert reset_ok.status_code == 200

    # Operator's old cookie is now revoked.
    client.cookies.set(ADMIN_AUTH_COOKIE, op_cookie)
    assert (await client.get("/api/v1/admin/auth/me")).status_code == 401
    client.cookies.clear()

    # Operator can log in with the new password.
    relogin = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": "op-session@aethertech.local", "password": "ResetOpPass123!"},
    )
    assert relogin.status_code == 200
    new_op_cookie = relogin.cookies.get(ADMIN_AUTH_COOKIE)
    assert new_op_cookie is not None
    client.cookies.clear()

    # Re-login as Super Admin and disable Operator -> revokes session & writes audit logs.
    super_relogin = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": "audit-super_admin@aethertech.local", "password": "RolePassword123!"},
    )
    super_csrf = super_relogin.json()["csrf_token"]
    disable_res = await client.patch(
        f"/api/v1/admin/users/{op.id}",
        headers={CSRF_HEADER_NAME: super_csrf},
        json={"is_active": False},
    )
    assert disable_res.status_code == 200
    assert disable_res.json()["is_active"] is False

    client.cookies.set(ADMIN_AUTH_COOKIE, new_op_cookie)
    assert (await client.get("/api/v1/admin/auth/me")).status_code == 401

    audit_actions = list(
        (
            await db_session.scalars(
                select(AuditLog.action).where(AuditLog.entity == f"admin_user:{op.id}")
            )
        ).all()
    )
    assert "admin_user.operator_password_reset" in audit_actions
    assert "admin_user.updated" in audit_actions
