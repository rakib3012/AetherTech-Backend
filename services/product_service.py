"""Transactional service for Product & Variant CRUD, JSONB specs validation, and RBAC gating."""

import asyncio
import logging
import math
import re
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import (
    INVENTORY_CONFIGURE,
    INVENTORY_COST,
    INVENTORY_SKU_UPDATE,
    INVENTORY_VIEW,
    PRODUCT_MANAGE,
)
from integrations.storage import StorageInterface, process_product_image
from models.admin import AdminUser
from models.base import utc_now
from models.product import Product
from models.product_image import ProductImage
from models.product_variant import ProductVariant
from repositories import (
    attribute_repository,
    audit_repository,
    brand_repository,
    category_repository,
    inventory_repository,
    product_repository,
)
from schemas.product import ProductImageResponse, ProductResponse, ProductSeoSchema
from schemas.product_variant import ProductVariantCreateRequest, ProductVariantResponse
from services.auth_service import get_admin_permissions
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.products")

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _normalize_slug(raw: str) -> str:
    slug = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-")
    if not slug:
        raise ValidationDomainError(
            "Product slug cannot be empty.",
            field_errors={"slug": "Provide a valid alphanumeric slug."},
        )
    if len(slug) > 220:
        slug = slug[:220].strip("-")
    if not slug:
        raise ValidationDomainError(
            "Product slug cannot be empty.",
            field_errors={"slug": "Provide a valid alphanumeric slug."},
        )
    return slug


def _snapshot_variant(variant: ProductVariant) -> dict[str, object]:
    return {
        "product_id": variant.product_id,
        "sku": variant.sku,
        "options": dict(variant.options),
        "price": str(variant.price),
        "stock": variant.stock,
        "track_stock": variant.track_stock,
        "low_stock_alert": variant.low_stock_alert,
        "unit_cost": str(variant.unit_cost) if variant.unit_cost is not None else None,
        "is_active": variant.is_active,
    }


def _snapshot_product(product: Product) -> dict[str, object]:
    return {
        "name": product.name,
        "slug": product.slug,
        "category_id": product.category_id,
        "brand_id": product.brand_id,
        "product_type": product.product_type,
        "price": str(product.price),
        "offer_price": str(product.offer_price) if product.offer_price is not None else None,
        "specs": dict(product.specs),
        "warranty_type": product.warranty_type,
        "warranty_months": product.warranty_months,
        "delivery_charge": (
            str(product.delivery_charge) if product.delivery_charge is not None else None
        ),
        "always_charge_delivery": product.always_charge_delivery,
        "free_delivery": product.free_delivery,
        "always_reserve": product.always_reserve,
        "best_selling_pin": product.best_selling_pin,
        "short_description": product.short_description,
        "description": product.description,
        "seo": dict(product.seo) if product.seo is not None else None,
        "is_active": product.is_active,
        "deleted_at": product.deleted_at.isoformat() if product.deleted_at is not None else None,
        "variant_skus": [v.sku for v in product.variants],
    }


def _to_variant_response(
    variant: ProductVariant,
    *,
    include_unit_cost: bool,
) -> ProductVariantResponse:
    dto = ProductVariantResponse.model_validate(variant)
    if not include_unit_cost:
        return dto.model_copy(update={"unit_cost": None})
    return dto


def _to_product_response(
    product: Product,
    *,
    include_unit_cost: bool,
) -> ProductResponse:
    dto = ProductResponse.model_validate(product)
    if not include_unit_cost:
        redacted_variants = [v.model_copy(update={"unit_cost": None}) for v in dto.variants]
        return dto.model_copy(update={"variants": redacted_variants})
    return dto


async def _ensure_product_read(db: AsyncSession, actor: AdminUser) -> frozenset[str]:
    perms = frozenset(await get_admin_permissions(db, actor.role))
    if PRODUCT_MANAGE not in perms and INVENTORY_VIEW not in perms:
        raise PermissionDeniedError(
            f"Missing required permission: {PRODUCT_MANAGE} or {INVENTORY_VIEW}"
        )
    return perms


async def _ensure_product_manage(db: AsyncSession, actor: AdminUser) -> frozenset[str]:
    perms = frozenset(await get_admin_permissions(db, actor.role))
    if PRODUCT_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {PRODUCT_MANAGE}")
    return perms


async def _validate_category_and_brand(
    db: AsyncSession,
    *,
    category_id: int,
    brand_id: int | None,
) -> None:
    if await category_repository.get_category_by_id(db, category_id) is None:
        raise NotFoundError("Category not found.")
    if brand_id is not None and await brand_repository.get_brand_by_id(db, brand_id) is None:
        raise NotFoundError("Brand not found.")


async def _validate_specs_for_category(
    db: AsyncSession,
    *,
    category_id: int,
    specs: dict[str, Any],
) -> dict[str, Any]:
    attr_defs = await attribute_repository.list_attribute_defs_for_category(
        db,
        category_id=category_id,
    )
    defs_by_key = {attr.key: attr for attr in attr_defs}
    field_errors: dict[str, str] = {}

    for key, value in specs.items():
        attr = defs_by_key.get(key)
        if attr is None:
            field_errors[f"specs.{key}"] = f"Unknown attribute '{key}' for this category."
            continue

        if attr.type == "text":
            if not isinstance(value, str):
                field_errors[f"specs.{key}"] = f"Attribute '{key}' must be a string."
        elif attr.type == "number":
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                field_errors[f"specs.{key}"] = f"Attribute '{key}' must be a finite number."
        elif attr.type == "boolean":
            if not isinstance(value, bool):
                field_errors[f"specs.{key}"] = f"Attribute '{key}' must be a boolean."
        elif attr.type == "select":
            allowed = attr.options or []
            if not isinstance(value, str) or value not in allowed:
                field_errors[f"specs.{key}"] = (
                    f"Attribute '{key}' must be one of the configured options."
                )

    if field_errors:
        raise ValidationDomainError(
            "Product specs failed category attribute validation.",
            field_errors=field_errors,
        )
    return dict(specs)


def _validate_product_invariants(
    *,
    product_type: str,
    variant_count: int,
    price: Decimal,
    offer_price: Decimal | None,
    always_charge_delivery: bool,
    free_delivery: bool,
) -> None:
    if offer_price is not None and offer_price >= price:
        raise ValidationDomainError(
            "Offer price must be strictly less than regular price.",
            field_errors={"offer_price": "Offer price must be less than price."},
        )
    if always_charge_delivery and free_delivery:
        raise ValidationDomainError(
            "always_charge_delivery and free_delivery cannot both be enabled.",
            field_errors={
                "free_delivery": "Cannot enable free_delivery when always_charge_delivery is true."
            },
        )
    if product_type == "single" and variant_count != 1:
        raise ValidationDomainError(
            "A single product must have exactly 1 variant.",
            field_errors={"product_type": "Single products require exactly 1 variant."},
        )
    if product_type == "variable" and variant_count < 1:
        raise ValidationDomainError(
            "A variable product must have at least 1 variant.",
            field_errors={"variants": "Provide at least 1 variant."},
        )


def _require_non_null[T](value: T | None, *, field: str, message: str) -> T:
    if value is None:
        raise ValidationDomainError(message, field_errors={field: f"{field} cannot be null."})
    return value


async def list_admin_products(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    search: str | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
    is_active: bool | None = None,
    product_type: str | None = None,
) -> tuple[list[ProductResponse], int]:
    """Return paginated, filtered products with unit_cost gated by inventory:cost."""
    perms = await _ensure_product_read(db, actor)
    include_cost = INVENTORY_COST in perms
    items, total = await product_repository.list_products(
        db,
        page=page,
        page_size=page_size,
        search=search,
        category_id=category_id,
        brand_id=brand_id,
        is_active=is_active,
        product_type=product_type,
    )
    return [_to_product_response(item, include_unit_cost=include_cost) for item in items], total


async def get_admin_product(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
) -> ProductResponse:
    """Fetch a single product by ID with unit_cost gated by inventory:cost."""
    perms = await _ensure_product_read(db, actor)
    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")
    return _to_product_response(product, include_unit_cost=INVENTORY_COST in perms)


async def create_product(
    db: AsyncSession,
    *,
    actor: AdminUser,
    name: str,
    slug: str | None,
    category_id: int,
    brand_id: int | None,
    product_type: str,
    price: Decimal,
    offer_price: Decimal | None,
    specs: dict[str, Any],
    warranty_type: str | None,
    warranty_months: int | None,
    delivery_charge: Decimal | None,
    always_charge_delivery: bool,
    free_delivery: bool,
    always_reserve: bool,
    best_selling_pin: bool,
    short_description: str | None,
    description: str | None,
    seo: ProductSeoSchema | None,
    is_active: bool,
    variants: list[ProductVariantCreateRequest],
    ip: str,
) -> ProductResponse:
    """Create a product with variants, validate specs against category schema, and audit."""
    perms = await _ensure_product_manage(db, actor)
    include_cost = INVENTORY_COST in perms

    if not include_cost and any(v.unit_cost is not None for v in variants):
        raise PermissionDeniedError(f"Missing required permission: {INVENTORY_COST}")

    normalized_slug = _normalize_slug(slug if slug is not None else name)
    await _validate_category_and_brand(db, category_id=category_id, brand_id=brand_id)
    _validate_product_invariants(
        product_type=product_type,
        variant_count=len(variants),
        price=price,
        offer_price=offer_price,
        always_charge_delivery=always_charge_delivery,
        free_delivery=free_delivery,
    )
    validated_specs = await _validate_specs_for_category(
        db,
        category_id=category_id,
        specs=specs,
    )

    if (
        await product_repository.get_product_by_slug(db, normalized_slug, include_deleted=True)
        is not None
    ):
        raise ConflictError(
            "A product with this slug already exists.",
            field_errors={"slug": "Slug is already in use."},
        )

    skus = [variant.sku for variant in variants]
    existing_skus = await product_repository.get_variants_by_skus(db, skus)
    if existing_skus:
        dup_sku = existing_skus[0].sku
        raise ConflictError(
            f"SKU '{dup_sku}' is already in use.",
            field_errors={"sku": f"SKU '{dup_sku}' already exists."},
        )

    variants_data = [
        {
            "sku": v.sku,
            "options": dict(v.options),
            "price": v.price,
            "stock": v.stock,
            "track_stock": v.track_stock,
            "low_stock_alert": v.low_stock_alert,
            "unit_cost": v.unit_cost,
            "is_active": v.is_active,
        }
        for v in variants
    ]

    try:
        product = await product_repository.create_product(
            db,
            name=name,
            slug=normalized_slug,
            category_id=category_id,
            brand_id=brand_id,
            product_type=product_type,
            price=price,
            offer_price=offer_price,
            specs=validated_specs,
            warranty_type=warranty_type,
            warranty_months=warranty_months,
            delivery_charge=delivery_charge,
            always_charge_delivery=always_charge_delivery,
            free_delivery=free_delivery,
            always_reserve=always_reserve,
            best_selling_pin=best_selling_pin,
            short_description=short_description,
            description=description,
            seo=seo.model_dump() if seo is not None else None,
            is_active=is_active,
            variants_data=variants_data,
        )
        for variant in product.variants:
            if variant.stock > 0:
                await inventory_repository.create_stock_ledger_entry(
                    db,
                    variant_id=variant.id,
                    delta=variant.stock,
                    reason="initial_stock",
                    note="Initial product stock",
                    admin_id=actor.id,
                    stock_after=variant.stock,
                )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product.created",
            entity=f"product:{product.id}",
            before=None,
            after=_snapshot_product(product),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Product slug or variant SKU already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "product.created",
        actor_id=actor.id,
        product_id=product.id,
        slug=product.slug,
        variant_count=len(product.variants),
        ip=ip,
    )
    return _to_product_response(product, include_unit_cost=include_cost)


async def update_product(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    fields_set: set[str],
    name: str | None,
    slug: str | None,
    category_id: int | None,
    brand_id: int | None,
    product_type: str | None,
    price: Decimal | None,
    offer_price: Decimal | None,
    specs: dict[str, Any] | None,
    warranty_type: str | None,
    warranty_months: int | None,
    delivery_charge: Decimal | None,
    always_charge_delivery: bool | None,
    free_delivery: bool | None,
    always_reserve: bool | None,
    best_selling_pin: bool | None,
    short_description: str | None,
    description: str | None,
    seo: ProductSeoSchema | None,
    is_active: bool | None,
    ip: str,
) -> ProductResponse:
    """Update a product, re-validate category/specs/invariants, and write an audit log."""
    perms = await _ensure_product_manage(db, actor)
    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    before_state = _snapshot_product(product)

    target_category_id = product.category_id
    if "category_id" in fields_set:
        target_category_id = _require_non_null(
            category_id,
            field="category_id",
            message="Category ID cannot be null.",
        )

    target_brand_id = brand_id if "brand_id" in fields_set else product.brand_id
    if "category_id" in fields_set or ("brand_id" in fields_set and target_brand_id is not None):
        await _validate_category_and_brand(
            db,
            category_id=target_category_id,
            brand_id=target_brand_id,
        )

    if "name" in fields_set:
        product.name = _require_non_null(name, field="name", message="Product name cannot be null.")

    if "slug" in fields_set:
        raw_slug = _require_non_null(slug, field="slug", message="Product slug cannot be null.")
        normalized_slug = _normalize_slug(raw_slug)
        existing = await product_repository.get_product_by_slug(
            db,
            normalized_slug,
            include_deleted=True,
        )
        if existing is not None and existing.id != product.id:
            raise ConflictError(
                "A product with this slug already exists.",
                field_errors={"slug": "Slug is already in use."},
            )
        product.slug = normalized_slug

    target_product_type = product.product_type
    if "product_type" in fields_set:
        target_product_type = _require_non_null(
            product_type,
            field="product_type",
            message="Product type cannot be null.",
        )

    target_price = product.price
    if "price" in fields_set:
        target_price = _require_non_null(price, field="price", message="Price cannot be null.")

    target_offer_price = offer_price if "offer_price" in fields_set else product.offer_price

    target_always_charge = product.always_charge_delivery
    if "always_charge_delivery" in fields_set:
        target_always_charge = _require_non_null(
            always_charge_delivery,
            field="always_charge_delivery",
            message="always_charge_delivery cannot be null.",
        )

    target_free_delivery = product.free_delivery
    if "free_delivery" in fields_set:
        target_free_delivery = _require_non_null(
            free_delivery,
            field="free_delivery",
            message="free_delivery cannot be null.",
        )

    variant_count = await product_repository.count_variants_for_product(db, product.id)
    _validate_product_invariants(
        product_type=target_product_type,
        variant_count=variant_count,
        price=target_price,
        offer_price=target_offer_price,
        always_charge_delivery=target_always_charge,
        free_delivery=target_free_delivery,
    )

    if "specs" in fields_set:
        candidate_specs = _require_non_null(
            specs,
            field="specs",
            message="Product specs cannot be null.",
        )
        product.specs = await _validate_specs_for_category(
            db,
            category_id=target_category_id,
            specs=candidate_specs,
        )
    elif target_category_id != product.category_id:
        product.specs = await _validate_specs_for_category(
            db,
            category_id=target_category_id,
            specs=product.specs,
        )

    product.category_id = target_category_id
    product.brand_id = target_brand_id
    product.product_type = target_product_type
    product.price = target_price
    product.offer_price = target_offer_price
    product.always_charge_delivery = target_always_charge
    product.free_delivery = target_free_delivery

    if "warranty_type" in fields_set:
        product.warranty_type = warranty_type
    if "warranty_months" in fields_set:
        product.warranty_months = warranty_months
    if "delivery_charge" in fields_set:
        product.delivery_charge = delivery_charge
    if "always_reserve" in fields_set:
        product.always_reserve = _require_non_null(
            always_reserve,
            field="always_reserve",
            message="always_reserve cannot be null.",
        )
    if "best_selling_pin" in fields_set:
        product.best_selling_pin = _require_non_null(
            best_selling_pin,
            field="best_selling_pin",
            message="best_selling_pin cannot be null.",
        )
    if "short_description" in fields_set:
        product.short_description = short_description
    if "description" in fields_set:
        product.description = description
    if "seo" in fields_set:
        product.seo = seo.model_dump() if seo is not None else None
    if "is_active" in fields_set:
        product.is_active = _require_non_null(
            is_active,
            field="is_active",
            message="is_active cannot be null.",
        )

    after_state = _snapshot_product(product)

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product.updated",
            entity=f"product:{product.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A product with this slug already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "product.updated",
        actor_id=actor.id,
        product_id=product.id,
        ip=ip,
    )
    return _to_product_response(product, include_unit_cost=INVENTORY_COST in perms)


async def delete_product(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    ip: str,
) -> None:
    """Soft-delete a product (set deleted_at and is_active=False) and write an audit log."""
    await _ensure_product_manage(db, actor)
    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    before_state = _snapshot_product(product)
    try:
        product.deleted_at = utc_now()
        product.is_active = False
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product.deleted",
            entity=f"product:{product_id}",
            before=before_state,
            after=_snapshot_product(product),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(logger, "product.deleted", actor_id=actor.id, product_id=product_id, ip=ip)


async def create_variant(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    sku: str,
    options: dict[str, str],
    price: Decimal,
    stock: int,
    track_stock: bool,
    low_stock_alert: int,
    unit_cost: Decimal | None,
    is_active: bool,
    ip: str,
) -> ProductVariantResponse:
    """Add a new variant to an existing variable product and write an audit log."""
    perms = await _ensure_product_manage(db, actor)
    include_cost = INVENTORY_COST in perms
    if not include_cost and unit_cost is not None:
        raise PermissionDeniedError(f"Missing required permission: {INVENTORY_COST}")

    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    variant_count = await product_repository.count_variants_for_product(db, product_id)
    if product.product_type == "single" and variant_count >= 1:
        raise ValidationDomainError(
            "Cannot add another variant to a 'single' product. Switch product_type to 'variable'.",
            field_errors={"product_type": "Product is configured as 'single'."},
        )

    if await product_repository.get_variant_by_sku(db, sku) is not None:
        raise ConflictError(
            f"SKU '{sku}' is already in use.",
            field_errors={"sku": "SKU is already in use."},
        )

    try:
        variant = await product_repository.create_variant(
            db,
            product_id=product_id,
            sku=sku,
            options=dict(options),
            price=price,
            stock=stock,
            track_stock=track_stock,
            low_stock_alert=low_stock_alert,
            unit_cost=unit_cost,
            is_active=is_active,
        )
        if variant.stock > 0:
            await inventory_repository.create_stock_ledger_entry(
                db,
                variant_id=variant.id,
                delta=variant.stock,
                reason="initial_stock",
                note="Initial variant stock",
                admin_id=actor.id,
                stock_after=variant.stock,
            )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product_variant.created",
            entity=f"product_variant:{variant.id}",
            before=None,
            after=_snapshot_variant(variant),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(f"SKU '{sku}' is already in use.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "product_variant.created",
        actor_id=actor.id,
        product_id=product_id,
        variant_id=variant.id,
        sku=variant.sku,
        ip=ip,
    )
    return _to_variant_response(variant, include_unit_cost=include_cost)


async def update_variant(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    variant_id: int,
    fields_set: set[str],
    sku: str | None,
    options: dict[str, str] | None,
    price: Decimal | None,
    track_stock: bool | None,
    low_stock_alert: int | None,
    unit_cost: Decimal | None,
    is_active: bool | None,
    ip: str,
) -> ProductVariantResponse:
    """Update a variant belonging to a product and write an audit log."""
    perms = await _ensure_product_manage(db, actor)
    if "stock" in fields_set:
        raise ValidationDomainError(
            "Direct stock updates are forbidden; use inventory stock-in or adjustment endpoints.",
            field_errors={"stock": "Direct stock update is not allowed."},
        )
    include_cost = INVENTORY_COST in perms
    if not include_cost and "unit_cost" in fields_set:
        raise PermissionDeniedError(f"Missing required permission: {INVENTORY_COST}")
    if ("track_stock" in fields_set or "low_stock_alert" in fields_set) and (
        INVENTORY_CONFIGURE not in perms
    ):
        raise PermissionDeniedError(f"Missing required permission: {INVENTORY_CONFIGURE}")

    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    variant = await product_repository.get_variant_by_id(
        db,
        variant_id,
        product_id=product_id,
    )
    if variant is None:
        raise NotFoundError("Product variant not found.")

    before_state = _snapshot_variant(variant)

    if "sku" in fields_set:
        target_sku = _require_non_null(sku, field="sku", message="SKU cannot be null.")
        if target_sku != variant.sku:
            if INVENTORY_SKU_UPDATE not in perms:
                raise PermissionDeniedError(f"Missing required permission: {INVENTORY_SKU_UPDATE}")
            existing = await product_repository.get_variant_by_sku(db, target_sku)
            if existing is not None and existing.id != variant.id:
                raise ConflictError(
                    f"SKU '{target_sku}' is already in use.",
                    field_errors={"sku": "SKU is already in use."},
                )
        variant.sku = target_sku

    if "options" in fields_set:
        target_options = _require_non_null(
            options,
            field="options",
            message="Variant options cannot be null.",
        )
        variant.options = dict(target_options)

    if "price" in fields_set:
        variant.price = _require_non_null(price, field="price", message="Price cannot be null.")

    if "track_stock" in fields_set:
        variant.track_stock = _require_non_null(
            track_stock,
            field="track_stock",
            message="track_stock cannot be null.",
        )

    if "low_stock_alert" in fields_set:
        variant.low_stock_alert = _require_non_null(
            low_stock_alert,
            field="low_stock_alert",
            message="low_stock_alert cannot be null.",
        )

    if "unit_cost" in fields_set:
        variant.unit_cost = unit_cost

    if "is_active" in fields_set:
        variant.is_active = _require_non_null(
            is_active,
            field="is_active",
            message="is_active cannot be null.",
        )

    after_state = _snapshot_variant(variant)

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product_variant.updated",
            entity=f"product_variant:{variant.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Variant SKU already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "product_variant.updated",
        actor_id=actor.id,
        product_id=product_id,
        variant_id=variant.id,
        ip=ip,
    )
    return _to_variant_response(variant, include_unit_cost=include_cost)


async def delete_variant(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    variant_id: int,
    ip: str,
) -> None:
    """Delete a variant from a product (blocked if it is the last variant) and audit."""
    await _ensure_product_manage(db, actor)
    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    variant = await product_repository.get_variant_by_id(
        db,
        variant_id,
        product_id=product_id,
    )
    if variant is None:
        raise NotFoundError("Product variant not found.")

    variant_count = await product_repository.count_variants_for_product(db, product_id)
    if variant_count <= 1:
        raise ConflictError("Cannot delete the last remaining variant of a product.")

    before_state = _snapshot_variant(variant)
    try:
        await product_repository.delete_variant(db, variant)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product_variant.deleted",
            entity=f"product_variant:{variant_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Product variant is still referenced and cannot be deleted.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "product_variant.deleted",
        actor_id=actor.id,
        product_id=product_id,
        variant_id=variant_id,
        ip=ip,
    )


def _snapshot_image(image: ProductImage) -> dict[str, object]:
    return {
        "product_id": image.product_id,
        "url": image.url,
        "storage_key": image.storage_key,
        "position": image.position,
    }


async def upload_product_image(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    raw_bytes: bytes,
    content_type: str | None,
    storage: StorageInterface,
    settings: Settings,
    ip: str,
) -> ProductImageResponse:
    """Validate, convert to 1:1 WebP, upload to storage, persist ProductImage, and audit."""
    await _ensure_product_manage(db, actor)
    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    processed_bytes = await asyncio.to_thread(
        process_product_image,
        raw_bytes,
        content_type=content_type,
        max_bytes=settings.IMAGE_MAX_BYTES,
        target_size=settings.IMAGE_TARGET_SIZE,
        webp_quality=settings.IMAGE_WEBP_QUALITY,
    )

    storage_key = f"products/{product_id}/{uuid4().hex}.webp"
    url = await storage.upload_bytes(
        key=storage_key,
        data=processed_bytes,
        content_type="image/webp",
        cache_control="public, max-age=31536000, immutable",
    )

    try:
        position = await product_repository.get_next_image_position(db, product_id)
        image = await product_repository.create_product_image(
            db,
            product_id=product_id,
            url=url,
            storage_key=storage_key,
            position=position,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product_image.created",
            entity=f"product_image:{image.id}",
            before=None,
            after=_snapshot_image(image),
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            await storage.delete_object(key=storage_key)
        except Exception:
            logger.warning("Failed to clean up orphaned product image key=%s", storage_key)
        raise

    log_json_event(
        logger,
        "product_image.created",
        actor_id=actor.id,
        product_id=product_id,
        image_id=image.id,
        storage_key=storage_key,
        ip=ip,
    )
    return ProductImageResponse.model_validate(image)


async def reorder_product_images(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    image_ids: list[int],
    ip: str,
) -> list[ProductImageResponse]:
    """Reorder all images of a product to positions 0..N-1 and write an audit log."""
    await _ensure_product_manage(db, actor)
    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    if len(set(image_ids)) != len(image_ids):
        raise ValidationDomainError(
            "Duplicate image IDs are not allowed.",
            field_errors={"image_ids": "Duplicate image IDs are not allowed."},
        )

    images = await product_repository.list_product_images(db, product_id)
    current_ids = {img.id for img in images}
    if set(image_ids) != current_ids:
        raise ValidationDomainError(
            "image_ids must exactly match all current images of the product.",
            field_errors={"image_ids": "Provide every image ID belonging to this product."},
        )

    before_order = [{"id": img.id, "position": img.position} for img in images]
    images_by_id = {img.id: img for img in images}
    reordered: list[ProductImage] = []
    for pos, img_id in enumerate(image_ids):
        img = images_by_id[img_id]
        img.position = pos
        reordered.append(img)

    after_order = [{"id": img.id, "position": img.position} for img in reordered]

    try:
        await db.flush()
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product_image.reordered",
            entity=f"product:{product_id}",
            before={"images": before_order},
            after={"images": after_order},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "product_image.reordered",
        actor_id=actor.id,
        product_id=product_id,
        image_count=len(reordered),
        ip=ip,
    )
    return [ProductImageResponse.model_validate(img) for img in reordered]


async def delete_product_image(
    db: AsyncSession,
    *,
    actor: AdminUser,
    product_id: int,
    image_id: int,
    storage: StorageInterface,
    ip: str,
) -> None:
    """Delete a ProductImage record, audit it, and clean up the object in storage."""
    await _ensure_product_manage(db, actor)
    product = await product_repository.get_product_by_id(db, product_id)
    if product is None:
        raise NotFoundError("Product not found.")

    image = await product_repository.get_product_image_by_id(
        db,
        image_id,
        product_id=product_id,
    )
    if image is None:
        raise NotFoundError("Product image not found.")

    storage_key = image.storage_key
    before_state = _snapshot_image(image)
    try:
        await product_repository.delete_product_image(db, image)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="product_image.deleted",
            entity=f"product_image:{image_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    try:
        await storage.delete_object(key=storage_key)
    except Exception:
        logger.warning(
            "Failed to delete remote product image after DB commit key=%s image_id=%s",
            storage_key,
            image_id,
        )

    log_json_event(
        logger,
        "product_image.deleted",
        actor_id=actor.id,
        product_id=product_id,
        image_id=image_id,
        storage_key=storage_key,
        ip=ip,
    )
