"""Transactional service for Collections, product assignment, automatic groups, and badges."""

import logging
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from core.permissions import CATALOG_MANAGE
from models.admin import AdminUser
from models.base import utc_now
from models.collection import Collection
from models.product import Product
from repositories import audit_repository, collection_repository
from schemas.collection import (
    AutomaticGroupResponse,
    CollectionDetailResponse,
    CollectionProductSummaryResponse,
    CollectionResponse,
    CollectionSeoSchema,
    ProductBadgeSchema,
    PublicCollectionDetailResponse,
    PublicCollectionResponse,
    PublicProductCardResponse,
)
from services.auth_service import get_admin_permissions
from services.inventory_service import get_available_stock_map
from utils.helpers import log_json_event

logger = logging.getLogger("aethertech.collections")

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _normalize_optional_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return _ensure_utc(dt)


def _normalize_slug(raw: str) -> str:
    slug = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-")
    if not slug:
        raise ValidationDomainError(
            "Collection slug cannot be empty.",
            field_errors={"slug": "Provide a valid alphanumeric slug."},
        )
    if len(slug) > 160:
        slug = slug[:160].strip("-")
    if not slug:
        raise ValidationDomainError(
            "Collection slug cannot be empty.",
            field_errors={"slug": "Provide a valid alphanumeric slug."},
        )
    return slug


def _require_non_null[T](value: T | None, *, field: str, message: str) -> T:
    if value is None:
        raise ValidationDomainError(message, field_errors={field: f"{field} cannot be null."})
    return value


def _validate_date_window(starts_at: datetime | None, ends_at: datetime | None) -> None:
    if starts_at is not None and ends_at is not None and ends_at < starts_at:
        raise ValidationDomainError(
            "Collection end date must be greater than or equal to start date.",
            field_errors={"ends_at": "ends_at must be greater than or equal to starts_at."},
        )


def _snapshot_collection(collection: Collection) -> dict[str, object]:
    return {
        "name": collection.name,
        "slug": collection.slug,
        "banner_url": collection.banner_url,
        "description": collection.description,
        "starts_at": (
            _ensure_utc(collection.starts_at).isoformat()
            if collection.starts_at is not None
            else None
        ),
        "ends_at": (
            _ensure_utc(collection.ends_at).isoformat() if collection.ends_at is not None else None
        ),
        "is_active": collection.is_active,
        "show_on_home": collection.show_on_home,
        "home_position": collection.home_position,
        "seo": dict(collection.seo) if collection.seo is not None else None,
    }


def _primary_image_url(product: Product) -> str | None:
    if not product.images:
        return None
    ordered_images = sorted(product.images, key=lambda img: (img.position, img.id))
    return ordered_images[0].url


def _is_product_in_stock(product: Product) -> bool:
    return any(
        variant.is_active and (not variant.track_stock or variant.stock > 0)
        for variant in product.variants
    )


def _to_collection_response(collection: Collection, *, product_count: int) -> CollectionResponse:
    seo_model = CollectionSeoSchema.model_validate(collection.seo) if collection.seo else None
    return CollectionResponse(
        id=collection.id,
        name=collection.name,
        slug=collection.slug,
        banner_url=collection.banner_url,
        description=collection.description,
        starts_at=_normalize_optional_utc(collection.starts_at),
        ends_at=_normalize_optional_utc(collection.ends_at),
        is_active=collection.is_active,
        show_on_home=collection.show_on_home,
        home_position=collection.home_position,
        seo=seo_model,
        product_count=product_count,
        created_at=_ensure_utc(collection.created_at),
        updated_at=_ensure_utc(collection.updated_at),
    )


def _to_public_collection_response(
    collection: Collection,
    *,
    product_count: int,
) -> PublicCollectionResponse:
    seo_model = CollectionSeoSchema.model_validate(collection.seo) if collection.seo else None
    return PublicCollectionResponse(
        id=collection.id,
        name=collection.name,
        slug=collection.slug,
        banner_url=collection.banner_url,
        description=collection.description,
        starts_at=_normalize_optional_utc(collection.starts_at),
        ends_at=_normalize_optional_utc(collection.ends_at),
        show_on_home=collection.show_on_home,
        home_position=collection.home_position,
        seo=seo_model,
        product_count=product_count,
    )


def resolve_product_badge(
    product: Product,
    *,
    now: datetime,
    new_arrivals_days: int,
    best_selling_ids: set[int],
) -> ProductBadgeSchema | None:
    """Resolve the single storefront badge for a product (discount > new > best_selling)."""
    if (
        product.offer_price is not None
        and product.price > Decimal("0")
        and product.offer_price < product.price
    ):
        pct = int(
            ((product.price - product.offer_price) * Decimal("100") / product.price).quantize(
                Decimal("1"),
                rounding=ROUND_HALF_UP,
            )
        )
        pct = max(pct, 1)
        return ProductBadgeSchema(
            type="discount",
            label=f"{pct}% OFF",
            discount_percent=pct,
        )

    cutoff = _ensure_utc(now) - timedelta(days=new_arrivals_days)
    if _ensure_utc(product.created_at) >= cutoff:
        return ProductBadgeSchema(type="new", label="New")

    if product.id in best_selling_ids or product.best_selling_pin:
        return ProductBadgeSchema(type="best_selling", label="Best Selling")

    return None


def _extract_rank_fields(
    candidate: Product | tuple[int, bool, datetime],
) -> tuple[int, bool, datetime]:
    if isinstance(candidate, tuple):
        return candidate
    return (candidate.id, candidate.best_selling_pin, candidate.created_at)


def compute_best_selling_product_ids(
    candidates: Sequence[Product | tuple[int, bool, datetime]],
    *,
    best_selling_count: int,
    delivered_units_by_product: Mapping[int, int] | None = None,
) -> list[int]:
    """Select ranked best-selling product IDs combining pins and delivered-unit counts."""
    if best_selling_count <= 0:
        return []
    units_map = delivered_units_by_product or {}
    eligible: list[tuple[int, bool, datetime]] = []
    for candidate in candidates:
        product_id, is_pinned, created_at = _extract_rank_fields(candidate)
        if is_pinned or units_map.get(product_id, 0) > 0:
            eligible.append((product_id, is_pinned, created_at))

    eligible.sort(
        key=lambda row: (
            1 if row[1] else 0,
            units_map.get(row[0], 0),
            _ensure_utc(row[2]),
            row[0],
        ),
        reverse=True,
    )
    return [row[0] for row in eligible[:best_selling_count]]


async def to_public_product_cards(
    db: AsyncSession,
    products: Sequence[Product],
    *,
    now: datetime,
    new_arrivals_days: int,
    best_selling_ids: set[int],
) -> list[PublicProductCardResponse]:
    """Build public cards with reservation-aware stock using the shared stock calculation."""
    variant_ids = [
        variant.id
        for product in products
        for variant in product.variants
        if variant.is_active and variant.track_stock
    ]
    available_by_variant = await get_available_stock_map(db, variant_ids)
    cards: list[PublicProductCardResponse] = []
    for product in products:
        active_variants = [variant for variant in product.variants if variant.is_active]
        has_untracked_variant = any(not variant.track_stock for variant in active_variants)
        available_stock = (
            None
            if has_untracked_variant
            else sum(available_by_variant.get(variant.id, 0) for variant in active_variants)
        )
        cards.append(
            PublicProductCardResponse(
                id=product.id,
                name=product.name,
                slug=product.slug,
                price=product.price,
                offer_price=product.offer_price,
                primary_image_url=_primary_image_url(product),
                badge=resolve_product_badge(
                    product,
                    now=now,
                    new_arrivals_days=new_arrivals_days,
                    best_selling_ids=best_selling_ids,
                ),
                in_stock=has_untracked_variant or (available_stock or 0) > 0,
                available_stock=available_stock,
                best_selling_pin=product.best_selling_pin,
            )
        )
    return cards


async def _ensure_catalog_manage(db: AsyncSession, actor: AdminUser) -> None:
    perms = await get_admin_permissions(db, actor.role)
    if CATALOG_MANAGE not in perms:
        raise PermissionDeniedError(f"Missing required permission: {CATALOG_MANAGE}")


async def list_admin_collections(
    db: AsyncSession,
    *,
    actor: AdminUser,
    page: int,
    page_size: int,
    search: str | None = None,
    is_active: bool | None = None,
    show_on_home: bool | None = None,
) -> tuple[list[CollectionResponse], int]:
    """Return paginated, filtered collections with product counts for admin management."""
    await _ensure_catalog_manage(db, actor)
    rows, total = await collection_repository.list_admin_collections(
        db,
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
        show_on_home=show_on_home,
    )
    return [
        _to_collection_response(collection, product_count=count) for collection, count in rows
    ], total


async def get_admin_collection(
    db: AsyncSession,
    *,
    actor: AdminUser,
    collection_id: int,
) -> CollectionDetailResponse:
    """Fetch a single collection with ordered assigned product summaries."""
    await _ensure_catalog_manage(db, actor)
    collection = await collection_repository.get_collection_by_id(db, collection_id)
    if collection is None:
        raise NotFoundError("Collection not found.")

    product_rows = await collection_repository.list_collection_products(db, collection.id)
    products = [
        CollectionProductSummaryResponse(
            id=product.id,
            name=product.name,
            slug=product.slug,
            price=product.price,
            offer_price=product.offer_price,
            primary_image_url=_primary_image_url(product),
            is_active=product.is_active,
            position=position,
            in_stock=_is_product_in_stock(product),
            best_selling_pin=product.best_selling_pin,
            created_at=_ensure_utc(product.created_at),
        )
        for product, position in product_rows
    ]
    base = _to_collection_response(collection, product_count=len(products))
    return CollectionDetailResponse(**base.model_dump(), products=products)


async def create_collection(
    db: AsyncSession,
    *,
    actor: AdminUser,
    name: str,
    slug: str | None,
    banner_url: str | None,
    description: str | None,
    starts_at: datetime | None,
    ends_at: datetime | None,
    is_active: bool,
    show_on_home: bool,
    home_position: int,
    seo: CollectionSeoSchema | None,
    ip: str,
) -> CollectionResponse:
    """Create a collection, validate slug/date window, and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    normalized_slug = _normalize_slug(slug if slug is not None else name)
    normalized_starts_at = _normalize_optional_utc(starts_at)
    normalized_ends_at = _normalize_optional_utc(ends_at)
    _validate_date_window(normalized_starts_at, normalized_ends_at)

    if await collection_repository.get_collection_by_slug(db, normalized_slug) is not None:
        raise ConflictError(
            "A collection with this slug already exists.",
            field_errors={"slug": "Slug is already in use."},
        )

    try:
        collection = await collection_repository.create_collection(
            db,
            name=name,
            slug=normalized_slug,
            banner_url=banner_url,
            description=description,
            starts_at=normalized_starts_at,
            ends_at=normalized_ends_at,
            is_active=is_active,
            show_on_home=show_on_home,
            home_position=home_position,
            seo=seo.model_dump() if seo is not None else None,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="collection.created",
            entity=f"collection:{collection.id}",
            before=None,
            after=_snapshot_collection(collection),
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A collection with this slug already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "collection.created",
        actor_id=actor.id,
        collection_id=collection.id,
        slug=collection.slug,
        ip=ip,
    )
    return _to_collection_response(collection, product_count=0)


async def update_collection(
    db: AsyncSession,
    *,
    actor: AdminUser,
    collection_id: int,
    fields_set: set[str],
    name: str | None,
    slug: str | None,
    banner_url: str | None,
    description: str | None,
    starts_at: datetime | None,
    ends_at: datetime | None,
    is_active: bool | None,
    show_on_home: bool | None,
    home_position: int | None,
    seo: CollectionSeoSchema | None,
    ip: str,
) -> CollectionResponse:
    """Update collection metadata/window, enforce slug & date rules, and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    collection = await collection_repository.get_collection_by_id(db, collection_id)
    if collection is None:
        raise NotFoundError("Collection not found.")

    before_state = _snapshot_collection(collection)

    target_starts_at = (
        _normalize_optional_utc(starts_at)
        if "starts_at" in fields_set
        else _normalize_optional_utc(collection.starts_at)
    )
    target_ends_at = (
        _normalize_optional_utc(ends_at)
        if "ends_at" in fields_set
        else _normalize_optional_utc(collection.ends_at)
    )
    _validate_date_window(target_starts_at, target_ends_at)

    if "name" in fields_set:
        collection.name = _require_non_null(
            name,
            field="name",
            message="Collection name cannot be null.",
        )

    if "slug" in fields_set:
        raw_slug = _require_non_null(
            slug,
            field="slug",
            message="Collection slug cannot be null.",
        )
        normalized_slug = _normalize_slug(raw_slug)
        existing = await collection_repository.get_collection_by_slug(db, normalized_slug)
        if existing is not None and existing.id != collection.id:
            raise ConflictError(
                "A collection with this slug already exists.",
                field_errors={"slug": "Slug is already in use."},
            )
        collection.slug = normalized_slug

    if "banner_url" in fields_set:
        collection.banner_url = banner_url
    if "description" in fields_set:
        collection.description = description
    collection.starts_at = target_starts_at
    collection.ends_at = target_ends_at
    if "is_active" in fields_set:
        collection.is_active = _require_non_null(
            is_active,
            field="is_active",
            message="is_active cannot be null.",
        )
    if "show_on_home" in fields_set:
        collection.show_on_home = _require_non_null(
            show_on_home,
            field="show_on_home",
            message="show_on_home cannot be null.",
        )
    if "home_position" in fields_set:
        collection.home_position = _require_non_null(
            home_position,
            field="home_position",
            message="home_position cannot be null.",
        )
    if "seo" in fields_set:
        collection.seo = seo.model_dump() if seo is not None else None

    after_state = _snapshot_collection(collection)

    try:
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="collection.updated",
            entity=f"collection:{collection.id}",
            before=before_state,
            after=after_state,
            ip=ip,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("A collection with this slug already exists.") from exc
    except Exception:
        await db.rollback()
        raise

    product_count = await collection_repository.count_collection_products(db, collection.id)
    log_json_event(
        logger,
        "collection.updated",
        actor_id=actor.id,
        collection_id=collection.id,
        ip=ip,
    )
    return _to_collection_response(collection, product_count=product_count)


async def delete_collection(
    db: AsyncSession,
    *,
    actor: AdminUser,
    collection_id: int,
    ip: str,
) -> None:
    """Delete a collection and write an audit log."""
    await _ensure_catalog_manage(db, actor)
    collection = await collection_repository.get_collection_by_id(db, collection_id)
    if collection is None:
        raise NotFoundError("Collection not found.")

    before_state = _snapshot_collection(collection)
    try:
        await collection_repository.delete_collection(db, collection)
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="collection.deleted",
            entity=f"collection:{collection_id}",
            before=before_state,
            after=None,
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "collection.deleted",
        actor_id=actor.id,
        collection_id=collection_id,
        ip=ip,
    )


async def assign_collection_products(
    db: AsyncSession,
    *,
    actor: AdminUser,
    collection_id: int,
    product_ids: list[int],
    sort_by_newest: bool,
    ip: str,
) -> CollectionDetailResponse:
    """Replace assigned products for a collection preserving manual or newest-first order."""
    await _ensure_catalog_manage(db, actor)
    collection = await collection_repository.get_collection_by_id(db, collection_id)
    if collection is None:
        raise NotFoundError("Collection not found.")

    existing_rows = await collection_repository.list_collection_products(db, collection.id)
    before_ids = [product.id for product, _ in existing_rows]

    products = await collection_repository.get_products_by_ids(db, product_ids)
    products_by_id = {product.id: product for product in products}
    missing_ids = [pid for pid in product_ids if pid not in products_by_id]
    if missing_ids:
        raise NotFoundError(f"Products not found: {missing_ids}")

    ordered_ids = list(product_ids)
    if sort_by_newest:
        ordered_ids.sort(
            key=lambda pid: (_ensure_utc(products_by_id[pid].created_at), pid),
            reverse=True,
        )

    try:
        await collection_repository.replace_collection_products(
            db,
            collection.id,
            ordered_ids,
        )
        await audit_repository.create_audit_log(
            db,
            actor_type="admin",
            actor_id=actor.id,
            action="collection_products.updated",
            entity=f"collection:{collection.id}",
            before={"product_ids": before_ids},
            after={"product_ids": ordered_ids},
            ip=ip,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    log_json_event(
        logger,
        "collection_products.updated",
        actor_id=actor.id,
        collection_id=collection.id,
        product_count=len(ordered_ids),
        ip=ip,
    )
    return await get_admin_collection(db, actor=actor, collection_id=collection.id)


async def list_public_collections(
    db: AsyncSession,
    *,
    home_only: bool = False,
    limit: int | None = None,
    now: datetime | None = None,
) -> list[PublicCollectionResponse]:
    """Return active, in-window public collections that have at least one active product."""
    effective_now = _ensure_utc(now) if now is not None else utc_now()
    rows = await collection_repository.list_visible_collections(
        db,
        now=effective_now,
        home_only=home_only,
        limit=limit,
    )
    return [
        _to_public_collection_response(collection, product_count=count)
        for collection, count in rows
    ]


async def get_public_collection_by_slug(
    db: AsyncSession,
    *,
    slug: str,
    settings: Settings,
    now: datetime | None = None,
    delivered_units_by_product: Mapping[int, int] | None = None,
) -> PublicCollectionDetailResponse:
    """Return a visible public collection and its active product cards with single badges."""
    effective_now = _ensure_utc(now) if now is not None else utc_now()
    normalized_slug = slug.strip().lower()
    collection = await collection_repository.get_visible_collection_by_slug(
        db,
        slug=normalized_slug,
        now=effective_now,
    )
    if collection is None:
        raise NotFoundError("Collection not found.")

    product_rows = await collection_repository.list_collection_products(
        db,
        collection.id,
        active_only=True,
    )
    if not product_rows:
        raise NotFoundError("Collection not found.")

    rank_rows = await collection_repository.list_best_selling_rank_rows(
        db,
        pinned_only=delivered_units_by_product is None,
    )
    best_selling_ids = set(
        compute_best_selling_product_ids(
            rank_rows,
            best_selling_count=settings.BEST_SELLING_COUNT,
            delivered_units_by_product=delivered_units_by_product,
        )
    )

    cards = await to_public_product_cards(
        db,
        [product for product, _ in product_rows],
        now=effective_now,
        new_arrivals_days=settings.NEW_ARRIVALS_DAYS,
        best_selling_ids=best_selling_ids,
    )
    base = _to_public_collection_response(collection, product_count=len(cards))
    return PublicCollectionDetailResponse(**base.model_dump(), products=cards)


async def list_offer_group(
    db: AsyncSession,
    *,
    settings: Settings,
    page: int,
    page_size: int,
    now: datetime | None = None,
) -> AutomaticGroupResponse:
    """Return paginated Offers automatic group products."""
    effective_now = _ensure_utc(now) if now is not None else utc_now()
    products, total = await collection_repository.list_offer_products(
        db,
        page=page,
        page_size=page_size,
    )
    items = await to_public_product_cards(
        db,
        products,
        now=effective_now,
        new_arrivals_days=settings.NEW_ARRIVALS_DAYS,
        best_selling_ids=set(),
    )
    return AutomaticGroupResponse(
        key="offers",
        title="Offers",
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def list_new_arrivals_group(
    db: AsyncSession,
    *,
    settings: Settings,
    page: int,
    page_size: int,
    now: datetime | None = None,
) -> AutomaticGroupResponse:
    """Return paginated New Arrivals automatic group products within NEW_ARRIVALS_DAYS."""
    effective_now = _ensure_utc(now) if now is not None else utc_now()
    cutoff = effective_now - timedelta(days=settings.NEW_ARRIVALS_DAYS)
    products, total = await collection_repository.list_new_arrival_products(
        db,
        cutoff=cutoff,
        page=page,
        page_size=page_size,
    )
    items = await to_public_product_cards(
        db,
        products,
        now=effective_now,
        new_arrivals_days=settings.NEW_ARRIVALS_DAYS,
        best_selling_ids=set(),
    )
    return AutomaticGroupResponse(
        key="new_arrivals",
        title="New Arrivals",
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def list_best_selling_group(
    db: AsyncSession,
    *,
    settings: Settings,
    page: int,
    page_size: int,
    now: datetime | None = None,
    delivered_units_by_product: Mapping[int, int] | None = None,
) -> AutomaticGroupResponse:
    """Return paginated Best Selling automatic group products (pinned + delivered units)."""
    effective_now = _ensure_utc(now) if now is not None else utc_now()
    rank_rows = await collection_repository.list_best_selling_rank_rows(
        db,
        pinned_only=delivered_units_by_product is None,
    )
    ranked_ids = compute_best_selling_product_ids(
        rank_rows,
        best_selling_count=settings.BEST_SELLING_COUNT,
        delivered_units_by_product=delivered_units_by_product,
    )
    best_selling_ids = set(ranked_ids)

    start = (page - 1) * page_size
    end = start + page_size
    page_ids = ranked_ids[start:end]
    page_products = await collection_repository.list_active_products_by_ids(db, page_ids)

    items = await to_public_product_cards(
        db,
        page_products,
        now=effective_now,
        new_arrivals_days=settings.NEW_ARRIVALS_DAYS,
        best_selling_ids=best_selling_ids,
    )
    return AutomaticGroupResponse(
        key="best_selling",
        title="Best Selling",
        items=items,
        total=len(ranked_ids),
        page=page,
        page_size=page_size,
    )
