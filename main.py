"""FastAPI application entrypoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from api.v1.api import api_router
from core.config import get_settings
from core.database import get_session_factory
from core.exceptions import register_exception_handlers
from schemas.common import HealthResponse
from services import auth_service


@asynccontextmanager
async def lifespan(_application: FastAPI) -> AsyncIterator[None]:
    """Seed RBAC roles/permissions and optional initial Super Admin on startup."""
    settings = get_settings()
    if settings.SEED_ON_STARTUP:
        session_factory = get_session_factory()
        async with session_factory() as db:
            await auth_service.seed_rbac_and_super_admin(db, settings)
    yield


def create_app() -> FastAPI:
    """Build and configure the FastAPI application."""
    settings = get_settings()
    application = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-CSRF-Token", "Idempotency-Key"],
    )

    register_exception_handlers(application)
    if settings.APP_ENV == "local":
        media_dir = Path(__file__).resolve().parent / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        application.mount("/media", StaticFiles(directory=str(media_dir)), name="media")
    application.include_router(api_router, prefix="/api/v1")

    @application.get("/health", response_model=HealthResponse, tags=["Health"])
    async def health_check() -> HealthResponse:
        return HealthResponse(status="ok")

    return application


app = create_app()
