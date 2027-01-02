"""Off-server backup, retention pruning, restore verification, alerts, and RBAC tests (T30)."""

from __future__ import annotations

import gzip
import sqlite3
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.constants import (
    CSRF_HEADER_NAME,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_SUPER_ADMIN,
    SETTING_BACKUP_DAILY_RETENTION,
    SETTING_BACKUP_LAST_ERROR,
    SETTING_BACKUP_LAST_STATUS,
    SETTING_BACKUP_WEEKLY_RETENTION,
)
from core.database import get_db
from core.exceptions import IntegrationError
from core.security import rate_limiter
from integrations.backup_storage import (
    FakeBackupStorageAdapter,
    get_backup_storage_dependency,
    get_pg_dump_runner_dependency,
    validate_backup_bucket_config,
)
from integrations.web_push import FakeWebPushAdapter, get_web_push_dependency
from main import create_app
from models.audit_log import AuditLog
from repositories import push_repository, setting_repository
from services import backup_service, settings_service
from tests.conftest import make_admin, make_customer

pytestmark = pytest.mark.anyio

_SAMPLE_SQL = (
    b"CREATE TABLE restored_products (\n"
    b"    id INTEGER PRIMARY KEY,\n"
    b"    sku TEXT NOT NULL,\n"
    b"    price_bdt TEXT NOT NULL\n"
    b");\n"
    b"INSERT INTO restored_products (id, sku, price_bdt) VALUES (1, 'AT-KB-01', '4500.00');\n"
    b"INSERT INTO restored_products (id, sku, price_bdt) VALUES (2, 'AT-MS-02', '2200.00');\n"
)


def _make_backup_settings(
    base: Settings,
    *,
    storage_bucket: str = "aethertech-product-images",
    backup_bucket: str = "aethertech-db-backups",
    backup_access_key: str = "backup-key-id",
    backup_secret_key: str = "backup-secret-key",
    backup_prefix: str = "aethertech",
) -> Settings:
    return base.model_copy(
        update={
            "STORAGE_BUCKET": storage_bucket,
            "BACKUP_BUCKET": backup_bucket,
            "BACKUP_ACCESS_KEY_ID": backup_access_key,
            "BACKUP_SECRET_ACCESS_KEY": backup_secret_key,
            "BACKUP_PREFIX": backup_prefix,
        }
    )


async def _fake_dump_runner(_settings: Settings) -> bytes:
    return _SAMPLE_SQL


async def _failing_dump_runner(_settings: Settings) -> bytes:
    raise IntegrationError(
        "pg_dump failed: connection to postgresql://postgres:SuperSecretPass@db:5432/aethertech "
        "refused PGPASSWORD=SuperSecretPass",
        status_code=502,
        provider="pg_dump",
    )


async def _login_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    *,
    actor_kind: str,
    email_prefix: str,
) -> str:
    if actor_kind in (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR):
        email = f"{email_prefix}-{actor_kind}@aethertech.local"
        await make_admin(
            db_session,
            name=f"Test {actor_kind}",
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


def _build_backup_app(
    db_session: AsyncSession,
    settings: Settings,
    storage: FakeBackupStorageAdapter | None,
    push_adapter: FakeWebPushAdapter | None = None,
    dump_runner: object = _fake_dump_runner,
) -> object:
    rate_limiter.reset()
    settings_service.invalidate_settings_cache()
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_backup_storage_dependency] = lambda: storage
    app.dependency_overrides[get_pg_dump_runner_dependency] = lambda: dump_runner
    app.dependency_overrides[get_web_push_dependency] = lambda: push_adapter
    return app


async def test_separate_bucket_guard_rejects_image_bucket_match(
    test_settings: Settings,
) -> None:
    """BACKUP_BUCKET must never share STORAGE_BUCKET (case-insensitive trimmed)."""
    same_bucket = _make_backup_settings(
        test_settings,
        storage_bucket="AetherTech-Media",
        backup_bucket="  aethertech-media  ",
    )
    ok, error = validate_backup_bucket_config(same_bucket)
    assert ok is False
    assert error == "Off-server backup bucket must be separate from the product media bucket."

    distinct_bucket = _make_backup_settings(
        test_settings,
        storage_bucket="aethertech-media",
        backup_bucket="aethertech-db-backups",
    )
    ok2, error2 = validate_backup_bucket_config(distinct_bucket)
    assert ok2 is True
    assert error2 is None


async def test_daily_and_sunday_weekly_upload_with_retention_pruning(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Daily backup uploads to daily/, Sunday also uploads to weekly/, and prunes old archives."""
    settings = _make_backup_settings(test_settings)
    storage = FakeBackupStorageAdapter()

    # Configure tighter retention to verify pruning deterministically
    await setting_repository.upsert_setting(
        db_session, key=SETTING_BACKUP_DAILY_RETENTION, value=3
    )
    await setting_repository.upsert_setting(
        db_session, key=SETTING_BACKUP_WEEKLY_RETENTION, value=2
    )
    await db_session.commit()

    # Seed 4 older daily backups and 3 older weekly backups
    base_time = datetime(2026, 3, 1, 3, 0, 0, tzinfo=UTC)  # Sunday UTC
    for idx in range(1, 5):
        ts = base_time - timedelta(days=idx)
        storage.seed_object(
            f"aethertech/daily/aethertech-old-daily-{idx}.sql.gz",
            gzip.compress(b"-- old daily"),
            last_modified=ts,
        )
    for idx in range(1, 4):
        ts = base_time - timedelta(weeks=idx)
        storage.seed_object(
            f"aethertech/weekly/aethertech-old-weekly-{idx}.sql.gz",
            gzip.compress(b"-- old weekly"),
            last_modified=ts,
        )

    # Weekday run (Saturday): uploads daily only, prunes daily to 3 and weekly to 2
    saturday = datetime(2026, 2, 28, 21, 0, 0, tzinfo=UTC)
    sat_res = await backup_service.run_off_server_backup(
        db_session,
        settings=settings,
        storage=storage,
        dump_runner=_fake_dump_runner,
        now_utc=saturday,
    )
    assert sat_res.uploaded_key == "aethertech/daily/aethertech-2026-02-28_210000.sql.gz"
    assert sat_res.weekly_key is None
    assert sat_res.pruned_count == 3  # 2 oldest daily + 1 oldest weekly

    daily_after_sat = await storage.list_objects("aethertech/daily/")
    weekly_after_sat = await storage.list_objects("aethertech/weekly/")
    assert len(daily_after_sat) == 3
    assert len(weekly_after_sat) == 2

    # Sunday run: uploads both daily/ and weekly/ and prunes oldest from each
    sunday = datetime(2026, 3, 1, 21, 0, 0, tzinfo=UTC)
    sun_res = await backup_service.run_off_server_backup(
        db_session,
        settings=settings,
        storage=storage,
        dump_runner=_fake_dump_runner,
        now_utc=sunday,
    )
    assert sun_res.uploaded_key == "aethertech/daily/aethertech-2026-03-01_210000.sql.gz"
    assert sun_res.weekly_key == "aethertech/weekly/aethertech-2026-03-01_210000.sql.gz"
    assert sun_res.pruned_count == 2  # 1 oldest daily + 1 oldest weekly

    daily_after_sun = await storage.list_objects("aethertech/daily/")
    weekly_after_sun = await storage.list_objects("aethertech/weekly/")
    assert len(daily_after_sun) == 3
    assert len(weekly_after_sun) == 2
    assert any(obj.key == sun_res.uploaded_key for obj in daily_after_sun)
    assert any(obj.key == sun_res.weekly_key for obj in weekly_after_sun)

    status_map = await setting_repository.get_settings_map(
        db_session, (SETTING_BACKUP_LAST_STATUS, SETTING_BACKUP_LAST_ERROR)
    )
    assert status_map[SETTING_BACKUP_LAST_STATUS] == "success"
    assert status_map[SETTING_BACKUP_LAST_ERROR] == ""


async def test_failed_backup_records_sanitized_error_and_alerts_super_admins(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Failed backup records sanitized error and alerts subscribed Super Admins only."""
    settings = _make_backup_settings(test_settings)
    storage = FakeBackupStorageAdapter()
    push_adapter = FakeWebPushAdapter()

    super_admin = await make_admin(
        db_session,
        name="SA Alert",
        email="sa-backup-alert@aethertech.local",
        password="StrongPassword123!",
        role=ROLE_SUPER_ADMIN,
    )
    operator = await make_admin(
        db_session,
        name="Op No Alert",
        email="op-backup-alert@aethertech.local",
        password="StrongPassword123!",
        role=ROLE_OPERATOR,
    )
    await push_repository.upsert_subscription(
        db_session,
        admin_id=super_admin.id,
        endpoint="https://push.example.com/super-admin",
        keys={"p256dh": "sa-key", "auth": "sa-auth"},
        user_agent="pytest",
    )
    await push_repository.upsert_subscription(
        db_session,
        admin_id=operator.id,
        endpoint="https://push.example.com/operator",
        keys={"p256dh": "op-key", "auth": "op-auth"},
        user_agent="pytest",
    )
    await db_session.commit()

    with pytest.raises(IntegrationError):
        await backup_service.run_off_server_backup(
            db_session,
            settings=settings,
            storage=storage,
            dump_runner=_failing_dump_runner,
            push_adapter=push_adapter,
        )

    status_map = await setting_repository.get_settings_map(
        db_session, (SETTING_BACKUP_LAST_STATUS, SETTING_BACKUP_LAST_ERROR)
    )
    assert status_map[SETTING_BACKUP_LAST_STATUS] == "failed"
    recorded_error = str(status_map[SETTING_BACKUP_LAST_ERROR])
    assert "SuperSecretPass" not in recorded_error
    assert "postgresql://***@" in recorded_error
    assert "PGPASSWORD=***" in recorded_error

    # Alert push sent ONLY to subscribed Super Admin
    assert len(push_adapter.sent) == 1
    sub_data, payload = push_adapter.sent[0]
    assert sub_data.endpoint == "https://push.example.com/super-admin"
    assert payload.title == "AetherTech Backup Failed"
    assert "SuperSecretPass" not in payload.body


async def test_backup_round_trip_restore_from_bucket(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Dump SQL -> gzip -> upload -> download -> gunzip -> restore into isolated test DB."""
    settings = _make_backup_settings(test_settings)
    storage = FakeBackupStorageAdapter()

    run_res = await backup_service.run_off_server_backup(
        db_session,
        settings=settings,
        storage=storage,
        dump_runner=_fake_dump_runner,
    )

    downloaded_gz = await storage.download_bytes(run_res.uploaded_key)
    restored_sql = gzip.decompress(downloaded_gz).decode("utf-8")

    # Restore into a fresh isolated SQLite database and verify exact row recovery
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(restored_sql)
        rows = conn.execute(
            "SELECT id, sku, price_bdt FROM restored_products ORDER BY id ASC"
        ).fetchall()
    finally:
        conn.close()

    assert rows == [
        (1, "AT-KB-01", "4500.00"),
        (2, "AT-MS-02", "2200.00"),
    ]


async def test_manual_sql_download_live_and_bucket_writes_audit_logs(
    db_session: AsyncSession,
    test_settings: Settings,
) -> None:
    """Manual SQL download (live & by bucket key) returns gzip SQL and audits each download."""
    settings = _make_backup_settings(test_settings)
    storage = FakeBackupStorageAdapter()
    app = _build_backup_app(db_session, settings, storage)

    async with AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://testserver",
    ) as client:
        csrf = await _login_actor(
            client,
            db_session,
            actor_kind=ROLE_SUPER_ADMIN,
            email_prefix="backup-dl",
        )

        # 1. Run a backup via API (with CSRF)
        run_res = await client.post(
            "/api/v1/admin/backups/run",
            headers={CSRF_HEADER_NAME: csrf},
        )
        assert run_res.status_code == 200
        uploaded_key = run_res.json()["uploaded_key"]

        # 2. Overview lists the uploaded archive
        overview_res = await client.get("/api/v1/admin/backups")
        assert overview_res.status_code == 200
        overview = overview_res.json()
        assert overview["configured"] is True
        assert overview["last_backup_status"] == "success"
        assert len(overview["items"]) == 1
        assert overview["items"][0]["key"] == uploaded_key

        # 3. Manual download from bucket by key
        bucket_dl = await client.get(
            "/api/v1/admin/backups/download",
            params={"key": uploaded_key},
        )
        assert bucket_dl.status_code == 200
        assert bucket_dl.headers["content-type"] == "application/gzip"
        assert "attachment; filename=" in bucket_dl.headers["content-disposition"]
        assert gzip.decompress(bucket_dl.content) == _SAMPLE_SQL

        # 4. Manual live SQL dump download (no key)
        live_dl = await client.get("/api/v1/admin/backups/download")
        assert live_dl.status_code == 200
        assert live_dl.headers["content-type"] == "application/gzip"
        assert gzip.decompress(live_dl.content) == _SAMPLE_SQL

        # 5. Path traversal, invalid tier, nested subpath, and unsafe filename chars return 400
        invalid_keys = (
            "aethertech/../../etc/passwd.sql.gz",
            "aethertech/monthly/aethertech-2026-03-01_210000.sql.gz",
            "aethertech/daily/nested/aethertech-2026-03-01_210000.sql.gz",
            'aethertech/daily/bad"name.sql.gz',
            "aethertech/daily/bad;name.sql.gz",
            "aethertech/daily/bad name.sql.gz",
        )
        for invalid_key in invalid_keys:
            bad_key = await client.get(
                "/api/v1/admin/backups/download",
                params={"key": invalid_key},
            )
            assert bad_key.status_code == 400, f"Expected 400 for key: {invalid_key!r}"

    # Verify audit logs recorded both downloads and the manual run
    download_logs = list(
        (
            await db_session.scalars(
                select(AuditLog)
                .where(AuditLog.action == "backup.manual_download")
                .order_by(AuditLog.id.asc())
            )
        ).all()
    )
    assert len(download_logs) == 2
    assert download_logs[0].after is not None
    assert download_logs[0].after["source"] == "bucket"
    assert download_logs[0].after["key"] == uploaded_key
    assert download_logs[1].after is not None
    assert download_logs[1].after["source"] == "live_dump"

    run_logs = list(
        (
            await db_session.scalars(
                select(AuditLog).where(AuditLog.action == "backup.manual_run")
            )
        ).all()
    )
    assert len(run_logs) == 1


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
async def test_backup_endpoints_rbac_matrix_and_csrf(
    db_session: AsyncSession,
    test_settings: Settings,
    actor_kind: str,
    expected_status: int,
) -> None:
    """All backup endpoints enforce settings:manage (Super Admin only) + CSRF on POST /run."""
    settings = _make_backup_settings(test_settings)
    storage = FakeBackupStorageAdapter()
    app = _build_backup_app(db_session, settings, storage)

    async with AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://testserver",
    ) as client:
        csrf = await _login_actor(
            client,
            db_session,
            actor_kind=actor_kind,
            email_prefix=f"rbac-backup-{actor_kind}",
        )

        get_res = await client.get("/api/v1/admin/backups")
        assert get_res.status_code == expected_status

        dl_res = await client.get("/api/v1/admin/backups/download")
        assert dl_res.status_code == expected_status

        post_res = await client.post(
            "/api/v1/admin/backups/run",
            headers={CSRF_HEADER_NAME: csrf},
        )
        assert post_res.status_code == expected_status

        if actor_kind == ROLE_SUPER_ADMIN:
            no_csrf = await client.post("/api/v1/admin/backups/run")
            assert no_csrf.status_code == 403


async def test_backup_retention_settings_admin_only(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Backup retention settings are editable by Super Admin and never exposed publicly."""
    public_res = await client.get("/api/v1/settings/public")
    assert public_res.status_code == 200
    public_data = public_res.json()
    assert "backup_daily_retention" not in public_data
    assert "backup_weekly_retention" not in public_data

    csrf = await _login_actor(
        client,
        db_session,
        actor_kind=ROLE_SUPER_ADMIN,
        email_prefix="backup-ret-settings",
    )
    get_res = await client.get("/api/v1/admin/settings")
    assert get_res.status_code == 200
    assert get_res.json()["backup_daily_retention"] == 14
    assert get_res.json()["backup_weekly_retention"] == 8

    patch_res = await client.patch(
        "/api/v1/admin/settings",
        headers={CSRF_HEADER_NAME: csrf},
        json={"backup_daily_retention": 21, "backup_weekly_retention": 12},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["backup_daily_retention"] == 21
    assert patch_res.json()["backup_weekly_retention"] == 12
