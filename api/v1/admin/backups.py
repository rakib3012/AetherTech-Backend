"""Admin Off-Server Backup & Manual SQL Download endpoints (`/api/v1/admin/backups`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import SETTINGS_MANAGE
from integrations.backup_storage import (
    BackupStorageInterface,
    PgDumpRunner,
    get_backup_storage_dependency,
    get_pg_dump_runner_dependency,
)
from integrations.web_push import WebPushInterface, get_web_push_dependency
from schemas.backup import BackupOverviewResponse, BackupRunResponse
from services import backup_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/backups", tags=["Admin Backups"])


@router.get("", response_model=BackupOverviewResponse)
async def get_admin_backup_overview(
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[BackupStorageInterface | None, Depends(get_backup_storage_dependency)],
) -> BackupOverviewResponse:
    """Return off-server backup configuration status, retention policy, and archive list."""
    return await backup_service.get_backup_overview(
        db,
        actor=principal.admin,
        settings=settings,
        storage=storage,
    )


@router.post("/run", response_model=BackupRunResponse)
async def trigger_admin_backup_run(
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[BackupStorageInterface | None, Depends(get_backup_storage_dependency)],
    dump_runner: Annotated[PgDumpRunner, Depends(get_pg_dump_runner_dependency)],
    push_adapter: Annotated[WebPushInterface | None, Depends(get_web_push_dependency)],
) -> BackupRunResponse:
    """Run an immediate off-server database backup and retention prune (Super Admin only)."""
    return await backup_service.run_off_server_backup(
        db,
        settings=settings,
        storage=storage,
        dump_runner=dump_runner,
        actor=principal.admin,
        push_adapter=push_adapter,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.get("/download")
async def download_admin_backup_sql(
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[BackupStorageInterface | None, Depends(get_backup_storage_dependency)],
    dump_runner: Annotated[PgDumpRunner, Depends(get_pg_dump_runner_dependency)],
    key: Annotated[str | None, Query(max_length=512)] = None,
) -> Response:
    """Download a gzipped SQL backup (from off-server bucket by key, or live pg_dump)."""
    data, filename = await backup_service.download_backup_sql(
        db,
        actor=principal.admin,
        settings=settings,
        storage=storage,
        dump_runner=dump_runner,
        key=key,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return Response(
        content=data,
        media_type="application/gzip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
