"""API v1 router registry."""

from fastapi import APIRouter

from api.v1.admin import attributes as admin_attributes
from api.v1.admin import auth as admin_auth
from api.v1.admin import backups as admin_backups
from api.v1.admin import brands as admin_brands
from api.v1.admin import categories as admin_categories
from api.v1.admin import cms as admin_cms
from api.v1.admin import collections as admin_collections
from api.v1.admin import coupons as admin_coupons
from api.v1.admin import courier as admin_courier
from api.v1.admin import dashboard as admin_dashboard
from api.v1.admin import incomplete_orders as admin_incomplete_orders
from api.v1.admin import inventory as admin_inventory
from api.v1.admin import orders as admin_orders
from api.v1.admin import products as admin_products
from api.v1.admin import push as admin_push
from api.v1.admin import risk as admin_risk
from api.v1.admin import settings as admin_settings
from api.v1.admin import users as admin_users
from api.v1.endpoints import (
    attributes,
    auth,
    brands,
    cart,
    catalog,
    categories,
    cms,
    collections,
    courier_webhook,
    customer,
    incomplete_orders,
    orders,
    products,
    settings,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(customer.router)
api_router.include_router(categories.router)
api_router.include_router(brands.router)
api_router.include_router(attributes.router)
api_router.include_router(collections.router)
api_router.include_router(products.router)
api_router.include_router(catalog.router)
api_router.include_router(cart.router)
api_router.include_router(orders.router)
api_router.include_router(incomplete_orders.router)
api_router.include_router(courier_webhook.router)
api_router.include_router(cms.router)
api_router.include_router(settings.router)
api_router.include_router(admin_auth.router)
api_router.include_router(admin_users.router)
api_router.include_router(admin_categories.router)
api_router.include_router(admin_brands.router)
api_router.include_router(admin_attributes.router)
api_router.include_router(admin_products.router)
api_router.include_router(admin_collections.router)
api_router.include_router(admin_inventory.router)
api_router.include_router(admin_orders.router)
api_router.include_router(admin_push.router)
api_router.include_router(admin_incomplete_orders.router)
api_router.include_router(admin_courier.router)
api_router.include_router(admin_risk.router)
api_router.include_router(admin_coupons.router)
api_router.include_router(admin_cms.router)
api_router.include_router(admin_dashboard.router)
api_router.include_router(admin_settings.router)
api_router.include_router(admin_backups.router)
