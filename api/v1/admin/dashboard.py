"""Admin Dashboard endpoint (`/api/v1/admin/dashboard`)."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_permission
from core.database import get_db
from core.permissions import REPORT_VIEW
from schemas.dashboard import DashboardRange, DashboardResponse
from services import dashboard_service
from services.auth_service import AdminSessionContext

router = APIRouter(prefix="/admin/dashboard", tags=["Admin Dashboard"])


@router.get("", response_model=DashboardResponse)
async def get_admin_dashboard(
    principal: Annotated[AdminSessionContext, Depends(require_permission(REPORT_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    date_range: Annotated[DashboardRange, Query(alias="range")] = "today",
    start_date: Annotated[date | None, Query()] = None,
    end_date: Annotated[date | None, Query()] = None,
) -> DashboardResponse:
    """Return dashboard status counts and cash cards (Operator gets limited today-only counts)."""
    return await dashboard_service.get_admin_dashboard(
        db,
        actor=principal.admin,
        date_range=date_range,
        start_date=start_date,
        end_date=end_date,
    )
