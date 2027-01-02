"""Scheduled CLI entrypoint for off-server PostgreSQL backups (T30).

Run via:
    python -m scripts.run_backup

Exits 0 on success and 1 on failure after recording failure status and sending
a fail-open Web Push alert to subscribed Super Admins (when VAPID is configured).
"""

from __future__ import annotations

import asyncio
import logging
import sys

from core.config import get_settings
from core.database import get_session_factory
from integrations.backup_storage import (
    get_backup_storage_adapter,
    sanitize_backup_error,
)
from integrations.web_push import PyWebPushAdapter, is_web_push_configured
from services import backup_service
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.scripts.run_backup")


async def _run() -> int:
    settings = get_settings()
    storage = get_backup_storage_adapter(settings)
    push_adapter = (
        PyWebPushAdapter(
            vapid_private_key=settings.VAPID_PRIVATE_KEY,
            vapid_subject=settings.VAPID_SUBJECT,
            timeout_seconds=settings.WEB_PUSH_TIMEOUT_SECONDS,
        )
        if is_web_push_configured(settings)
        else None
    )

    session_factory = get_session_factory()
    async with session_factory() as db:
        try:
            result = await backup_service.run_off_server_backup(
                db,
                settings=settings,
                storage=storage,
                push_adapter=push_adapter,
            )
        except Exception as exc:
            log_json_event(
                logger,
                "backup.cli_failed",
                error=sanitize_backup_error(str(exc)),
            )
            return 1

    log_json_event(
        logger,
        "backup.cli_succeeded",
        uploaded_key=result.uploaded_key,
        weekly_key=result.weekly_key,
        size_bytes=result.size_bytes,
        pruned_count=result.pruned_count,
    )
    return 0


def main() -> int:
    """Configure logging and execute the async backup job."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())
