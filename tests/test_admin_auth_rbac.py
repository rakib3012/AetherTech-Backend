"""Async tests for admin auth, lockout, idle timeout, audit logging, RBAC, and isolation."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import (
    ADMIN_AUTH_COOKIE,
    ADMIN_CSRF_COOKIE,
    ADMIN_IDLE_TIMEOUT_MINUTES,
    CSRF_HEADER_NAME,
    CUSTOMER_AUTH_COOKIE,
    CUSTOMER_CSRF_COOKIE,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
)
from models.admin_session import AdminSession
from models.audit_log import AuditLog
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio


async def _fetch_admin_csrf(client: AsyncClient) -> str:
    res = await client.get("/api/v1/admin/auth/csrf")
    assert res.status_code == 200
    assert ADMIN_CSRF_COOKIE in res.cookies
    return str(res.json()["csrf_token"])


async def _fetch_customer_csrf(client: AsyncClient) -> str:
    res = await client.get("/api/v1/auth/csrf")
    assert res.status_code == 200
    assert CUSTOMER_CSRF_COOKIE in res.cookies
    return str(res.json()["csrf_token"])


async def test_admin_login_logout_and_logout_all(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_admin(
        db_session,
        email="super@aethertech.local",
        password="SuperPass123!",
        role=ROLE_SUPER_ADMIN,
    )

    login_res = await client.post(
        "/api/v1/admin/auth/login",
        json={"email": "super@aethertech.local", "password": "SuperPass123!"},
    )
    assert login_res.status_code == 200
    csrf_token = login_res.json()["csrf_token"]
    saved_cookie = login_res.cookies.get(ADMIN_AUTH_COOKIE)
    assert saved_cookie is not None

    me_res = await client.get("/api/v1/admin/auth/me")
    assert me_res.status_code == 200
    assert me_res.json()["role"] == ROLE_SUPER_ADMIN
    assert "audit:view" in me_res.json()["permissions"]

    # Single-session logout
    assert (await client.post("/api/v1/admin/auth/logout")).status_code == 403
    logout_single = await client.post(
        "/api/v1/admin/auth/logout",
        headers={CSRF_HEADER_NAME: csrf_token},
    )
    assert logout_single.status_code == 200
    client.cookies.set(ADMIN_AUTH_COOKIE, saved_cookie)
    assert (await client.get("/api/v1/admin/auth/me")).status_code == 401

    # Re-login and test logout-all
    client.cookies.clear()
    csrf2 = await _fetch_admin_csrf(client)
    login2 = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: csrf2},
        json={"email": "super@aethertech.local", "password": "SuperPass123!"},
    )
    assert login2.status_code == 200
    saved_cookie2 = login2.cookies.get(ADMIN_AUTH_COOKIE)
    assert saved_cookie2 is not None
    logout_all = await client.post(
        "/api/v1/admin/auth/logout-all",
        headers={CSRF_HEADER_NAME: login2.json()["csrf_token"]},
    )
    assert logout_all.status_code == 200
    client.cookies.set(ADMIN_AUTH_COOKIE, saved_cookie2)
    assert (await client.get("/api/v1/admin/auth/me")).status_code == 401


async def test_admin_lockout_and_expiry_reset(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin = await make_admin(
        db_session,
        email="locktest@aethertech.local",
        password="CorrectPass123!",
        role=ROLE_ADMIN,
    )
    csrf_token = await _fetch_admin_csrf(client)

    for attempt in range(5):
        res = await client.post(
            "/api/v1/admin/auth/login",
            headers={CSRF_HEADER_NAME: csrf_token},
            json={"email": "locktest@aethertech.local", "password": "WrongPassword!"},
        )
        expected = 423 if attempt == 4 else 401
        assert res.status_code == expected

    blocked = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"email": "locktest@aethertech.local", "password": "CorrectPass123!"},
    )
    assert blocked.status_code == 423

    # Once lockout expires, admin gets a fresh attempt window instead of immediate re-lock.
    await db_session.refresh(admin)
    admin.locked_until = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()

    wrong_after_expiry = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"email": "locktest@aethertech.local", "password": "WrongPassword!"},
    )
    assert wrong_after_expiry.status_code == 401
    await db_session.refresh(admin)
    assert admin.failed_attempts == 1


async def test_admin_idle_timeout_and_inactive_account(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin = await make_admin(
        db_session,
        email="idle@aethertech.local",
        password="IdlePass123!",
        role=ROLE_ADMIN,
    )
    csrf_token = await _fetch_admin_csrf(client)
    login_res = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"email": "idle@aethertech.local", "password": "IdlePass123!"},
    )
    assert login_res.status_code == 200

    session_row = await db_session.scalar(
        select(AdminSession).where(AdminSession.admin_id == admin.id)
    )
    assert session_row is not None
    session_row.last_active_at = datetime.now(UTC) - timedelta(
        minutes=ADMIN_IDLE_TIMEOUT_MINUTES + 1
    )
    await db_session.commit()

    timed_out = await client.get("/api/v1/admin/auth/me")
    assert timed_out.status_code == 401
    await db_session.refresh(session_row)
    assert session_row.revoked_at is not None

    inactive = await make_admin(
        db_session,
        email="disabled@aethertech.local",
        password="DisabledPass123!",
        role=ROLE_OPERATOR,
        is_active=False,
    )
    fresh_csrf = await _fetch_admin_csrf(client)
    inactive_res = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: fresh_csrf},
        json={"email": inactive.email, "password": "DisabledPass123!"},
    )
    assert inactive_res.status_code == 401


async def test_admin_change_password_writes_audit_log_and_revokes_session(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    admin = await make_admin(
        db_session,
        email="op@aethertech.local",
        password="OldPassword123!",
        role=ROLE_OPERATOR,
    )
    csrf_token = await _fetch_admin_csrf(client)
    login_res = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"email": "op@aethertech.local", "password": "OldPassword123!"},
    )
    assert login_res.status_code == 200
    csrf_token = login_res.json()["csrf_token"]

    bad_current = await client.post(
        "/api/v1/admin/auth/change-password",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"current_password": "WrongPassword123!", "new_password": "NewPassword123!"},
    )
    assert bad_current.status_code == 401

    ok_res = await client.post(
        "/api/v1/admin/auth/change-password",
        headers={CSRF_HEADER_NAME: csrf_token},
        json={"current_password": "OldPassword123!", "new_password": "NewPassword123!"},
    )
    assert ok_res.status_code == 200
    assert (await client.get("/api/v1/admin/auth/me")).status_code == 401

    audit_row = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.actor_id == admin.id,
            AuditLog.action == "admin.password_changed",
        )
    )
    assert audit_row is not None
    assert audit_row.actor_type == "admin"

    relogin_csrf = await _fetch_admin_csrf(client)
    relogin = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: relogin_csrf},
        json={"email": "op@aethertech.local", "password": "NewPassword123!"},
    )
    assert relogin.status_code == 200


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
async def test_rbac_audit_logs_endpoint(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    if actor_kind in {ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR}:
        await make_admin(
            db_session,
            email=f"rbac-{actor_kind}@aethertech.local",
            password="RolePassword123!",
            role=actor_kind,
        )
        csrf = await _fetch_admin_csrf(client)
        res = await client.post(
            "/api/v1/admin/auth/login",
            headers={CSRF_HEADER_NAME: csrf},
            json={"email": f"rbac-{actor_kind}@aethertech.local", "password": "RolePassword123!"},
        )
        assert res.status_code == 200
    elif actor_kind == "customer":
        await make_customer(db_session, phone="01511112222", password="CustPassword123!")
        csrf = await _fetch_customer_csrf(client)
        res = await client.post(
            "/api/v1/auth/login",
            headers={CSRF_HEADER_NAME: csrf},
            json={"identifier": "01511112222", "password": "CustPassword123!"},
        )
        assert res.status_code == 200

    audit_res = await client.get("/api/v1/admin/audit-logs")
    assert audit_res.status_code == expected_status


@pytest.mark.parametrize(
    ("actor_kind", "expected_status"),
    [
        (ROLE_SUPER_ADMIN, 200),
        (ROLE_ADMIN, 200),
        (ROLE_OPERATOR, 200),
        ("customer", 401),
        ("anonymous", 401),
    ],
)
async def test_rbac_change_password_endpoint(
    client: AsyncClient,
    db_session: AsyncSession,
    actor_kind: str,
    expected_status: int,
) -> None:
    csrf = await _fetch_admin_csrf(client)
    if actor_kind in {ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR}:
        await make_admin(
            db_session,
            email=f"cp-{actor_kind}@aethertech.local",
            password="RolePassword123!",
            role=actor_kind,
        )
        login_res = await client.post(
            "/api/v1/admin/auth/login",
            headers={CSRF_HEADER_NAME: csrf},
            json={"email": f"cp-{actor_kind}@aethertech.local", "password": "RolePassword123!"},
        )
        assert login_res.status_code == 200
        csrf = login_res.json()["csrf_token"]
    elif actor_kind == "customer":
        await make_customer(db_session, phone="01522223333", password="CustPassword123!")
        cust_csrf = await _fetch_customer_csrf(client)
        login_res = await client.post(
            "/api/v1/auth/login",
            headers={CSRF_HEADER_NAME: cust_csrf},
            json={"identifier": "01522223333", "password": "CustPassword123!"},
        )
        assert login_res.status_code == 200

    res = await client.post(
        "/api/v1/admin/auth/change-password",
        headers={CSRF_HEADER_NAME: csrf},
        json={"current_password": "RolePassword123!", "new_password": "UpdatedPassword123!"},
    )
    assert res.status_code == expected_status


async def test_customer_and_admin_tokens_are_strictly_isolated(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await make_customer(db_session, phone="01411112222", password="CustPassword123!")
    await make_admin(
        db_session,
        email="isolated@aethertech.local",
        password="AdminPassword123!",
        role=ROLE_SUPER_ADMIN,
    )

    cust_csrf = await _fetch_customer_csrf(client)
    cust_login = await client.post(
        "/api/v1/auth/login",
        headers={CSRF_HEADER_NAME: cust_csrf},
        json={"identifier": "01411112222", "password": "CustPassword123!"},
    )
    cust_token = cust_login.cookies.get(CUSTOMER_AUTH_COOKIE)
    assert cust_token is not None

    # Customer cookie cannot access admin routes, even if stuffed into the admin cookie name.
    assert (await client.get("/api/v1/admin/auth/me")).status_code == 401
    client.cookies.set(ADMIN_AUTH_COOKIE, cust_token)
    assert (await client.get("/api/v1/admin/auth/me")).status_code == 401
    client.cookies.clear()

    admin_csrf = await _fetch_admin_csrf(client)
    admin_login = await client.post(
        "/api/v1/admin/auth/login",
        headers={CSRF_HEADER_NAME: admin_csrf},
        json={"email": "isolated@aethertech.local", "password": "AdminPassword123!"},
    )
    admin_token = admin_login.cookies.get(ADMIN_AUTH_COOKIE)
    assert admin_token is not None

    # Admin cookie cannot access customer routes, even if stuffed into the customer cookie name.
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    client.cookies.set(CUSTOMER_AUTH_COOKIE, admin_token)
    assert (await client.get("/api/v1/auth/me")).status_code == 401
