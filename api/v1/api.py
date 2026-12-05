"""API v1 router registry."""

from fastapi import APIRouter

from api.v1.admin import auth as admin_auth
from api.v1.admin import categories as admin_categories
from api.v1.admin import users as admin_users
from api.v1.endpoints import auth, categories

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(categories.router)
api_router.include_router(admin_auth.router)
api_router.include_router(admin_users.router)
api_router.include_router(admin_categories.router)
