"""Async repository for immutable audit log writes and paginated reads."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.audit_log import AuditLog


async def create_audit_log(
    db: AsyncSession,
    *,
    actor_type: str,
    actor_id: int,
    action: str,
    entity: str,
    before: dict[str, object] | None,
    after: dict[str, object] | None,
    ip: str,
) -> AuditLog:
    """Insert an audit log record."""
    entry = AuditLog(
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        entity=entity,
        before=before,
        after=after,
        ip=ip,
    )
    db.add(entry)
    await db.flush()
    return entry


async def list_audit_logs(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    action: str | None = None,
    entity: str | None = None,
) -> tuple[list[AuditLog], int]:
    """Return paginated audit log rows and total count."""
    stmt = select(AuditLog)
    count_stmt = select(func.count(AuditLog.id))

    if action:
        stmt = stmt.where(AuditLog.action == action)
        count_stmt = count_stmt.where(AuditLog.action == action)
    if entity:
        stmt = stmt.where(AuditLog.entity == entity)
        count_stmt = count_stmt.where(AuditLog.entity == entity)

    total = (await db.scalar(count_stmt)) or 0
    scalars = await db.scalars(
        stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(scalars.all()), total
