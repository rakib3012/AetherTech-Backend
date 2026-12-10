"""Public storefront catalog listing and search operations."""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from core.exceptions import NotFoundError, ValidationDomainError
from models.base import utc_now
from repositories import collection_repository, product_repository
from schemas.collection import (
    ProductAutocompleteResponse,
    PublicProductListResponse,
)
from services.collection_service import (
    compute_best_selling_product_ids,
    to_public_product_cards,
)


def _normalize_specs(
    filters: list[str] | None,
    *,
    field_filters: Sequence[tuple[str, str]] = (),
) -> list[tuple[str, str]]:
    specs: list[tuple[str, str]] = []
    for raw_filter in filters or []:
        key, separator, value = raw_filter.partition(":")
        if not separator or not key.strip() or not value.strip():
            raise ValidationDomainError(
                "Invalid product specification filter.",
                field_errors={"spec": "Use the format key:value."},
            )
        specs.append((key.strip(), value.strip()))
    for key, value in field_filters:
        if value.strip():
            specs.append((key.strip(), value.strip()))
    return specs


async def _best_selling_ids(db: AsyncSession, settings: Settings) -> set[int]:
    rank_rows = await collection_repository.list_best_selling_rank_rows(
        db,
        pinned_only=True,
    )
    return set(
        compute_best_selling_product_ids(
            rank_rows,
            best_selling_count=settings.BEST_SELLING_COUNT,
        )
    )


async def list_public_products(
    db: AsyncSession,
    *,
    settings: Settings,
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
    price_min: Decimal | None = None,
    price_max: Decimal | None = None,
    specs: list[str] | None = None,
    spec_fields: Sequence[tuple[str, str]] = (),
    in_stock: bool | None = None,
    offer: bool | None = None,
    collection_slug: str | None = None,
    sort: str = "newest",
    now: datetime | None = None,
) -> PublicProductListResponse:
    """Return active storefront products filtered and paginated on the server."""
    if price_min is not None and price_max is not None and price_min > price_max:
        raise ValidationDomainError(
            "The minimum price must not exceed the maximum price.",
            field_errors={"price_min": "price_min must be less than or equal to price_max."},
        )

    collection_id: int | None = None
    effective_now = now or utc_now()
    if effective_now.tzinfo is None:
        effective_now = effective_now.replace(tzinfo=UTC)
    if collection_slug is not None:
        collection = await collection_repository.get_visible_collection_by_slug(
            db,
            slug=collection_slug.strip().lower(),
            now=effective_now,
        )
        if collection is None:
            raise NotFoundError("Collection not found.")
        collection_id = collection.id

    products, total = await product_repository.list_storefront_products(
        db,
        page=page,
        page_size=page_size,
        search=search,
        category_id=category_id,
        brand_id=brand_id,
        price_min=price_min,
        price_max=price_max,
        specs=_normalize_specs(specs, field_filters=spec_fields),
        in_stock=in_stock,
        offer=offer,
        collection_id=collection_id,
        sort=sort,
    )
    best_selling_ids = await _best_selling_ids(db, settings)
    items = await to_public_product_cards(
        db,
        products,
        now=effective_now,
        new_arrivals_days=settings.NEW_ARRIVALS_DAYS,
        best_selling_ids=best_selling_ids,
    )
    return PublicProductListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def autocomplete_products(
    db: AsyncSession,
    *,
    query: str,
    limit: int,
    settings: Settings,
    now: datetime | None = None,
) -> ProductAutocompleteResponse:
    """Return a short, relevance-ranked product list for storefront autocomplete."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValidationDomainError(
            "Search query cannot be empty.",
            field_errors={"q": "Enter a search term."},
        )
    result = await list_public_products(
        db,
        settings=settings,
        page=1,
        page_size=limit,
        search=cleaned_query,
        now=now,
    )
    return ProductAutocompleteResponse(query=cleaned_query, items=result.items)
