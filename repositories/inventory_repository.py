"""Async repository for inventory queries, stock ledger, reservations, and row locking."""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    ColumnElement,
    Select,
    Subquery,
    and_,
    case,
    func,
    not_,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.admin import AdminUser
from models.base import utc_now
from models.product import Product
from models.product_variant import ProductVariant
from models.stock_ledger import StockLedger
from models.stock_reservation import StockReservation


def db_utc_now_expr(db: AsyncSession) -> Any:
    """Return a UTC-safe current-timestamp SQL expression for PostgreSQL or SQLite."""
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        return func.strftime("%Y-%m-%d %H:%M:%f", "now")
    return func.now()


async def get_db_now(db: AsyncSession) -> datetime:
    """Fetch current UTC timestamp from PostgreSQL (or UTC Python clock on SQLite)."""
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        now_val = await db.scalar(select(func.now()))
        if isinstance(now_val, datetime):
            return now_val.astimezone(UTC) if now_val.tzinfo else now_val.replace(tzinfo=UTC)
    return utc_now()


async def acquire_phone_product_advisory_locks(
    db: AsyncSession,
    pairs: Sequence[tuple[str, int]],
) -> None:
    """Serialize (phone, product_id) pairs on PostgreSQL using transaction advisory locks."""
    if not pairs:
        return
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return

    for phone, product_id in sorted(set(pairs)):
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:phone), CAST(:product_id AS integer))"),
            {"phone": phone, "product_id": product_id},
        )


async def get_variant_product_refs(
    db: AsyncSession,
    variant_ids: Sequence[int],
) -> list[tuple[int, int, bool]]:
    """Return (variant_id, product_id, track_stock) tuples for non-deleted products."""
    unique_ids = sorted(set(variant_ids))
    if not unique_ids:
        return []
    result = await db.execute(
        select(ProductVariant.id, ProductVariant.product_id, ProductVariant.track_stock)
        .join(Product, Product.id == ProductVariant.product_id)
        .where(ProductVariant.id.in_(unique_ids), Product.deleted_at.is_(None))
    )
    return [(int(row[0]), int(row[1]), bool(row[2])) for row in result.all()]


async def lock_variants_ordered(
    db: AsyncSession,
    variant_ids: Sequence[int],
    *,
    include_deleted_product: bool = False,
) -> list[ProductVariant]:
    """Lock ProductVariant rows in ascending variant_id order with FOR UPDATE."""
    unique_ids = sorted(set(variant_ids))
    if not unique_ids:
        return []

    stmt = (
        select(ProductVariant)
        .join(Product, Product.id == ProductVariant.product_id)
        .options(selectinload(ProductVariant.product))
        .where(ProductVariant.id.in_(unique_ids))
        .order_by(ProductVariant.id.asc())
        .with_for_update(of=ProductVariant)
    )
    if not include_deleted_product:
        stmt = stmt.where(Product.deleted_at.is_(None))

    scalars = await db.scalars(stmt)
    return list(scalars.all())


async def get_active_reserved_qty_map(
    db: AsyncSession,
    variant_ids: Sequence[int],
    *,
    exclude_order_id: int | None = None,
) -> dict[int, int]:
    """Return active unreleased & unexpired reservation totals keyed by variant_id."""
    unique_ids = sorted(set(variant_ids))
    if not unique_ids:
        return {}

    now_expr = db_utc_now_expr(db)
    stmt = (
        select(
            StockReservation.variant_id,
            func.coalesce(func.sum(StockReservation.qty), 0),
        )
        .where(
            StockReservation.variant_id.in_(unique_ids),
            StockReservation.released_at.is_(None),
            StockReservation.expires_at > now_expr,
        )
        .group_by(StockReservation.variant_id)
    )
    if exclude_order_id is not None:
        stmt = stmt.where(StockReservation.order_id != exclude_order_id)

    result = await db.execute(stmt)
    return {int(row[0]): int(row[1]) for row in result.all()}


async def get_physical_stock_map(
    db: AsyncSession,
    variant_ids: Sequence[int],
) -> dict[int, int]:
    """Return physical stock keyed by variant_id."""
    unique_ids = sorted(set(variant_ids))
    if not unique_ids:
        return {}
    result = await db.execute(
        select(ProductVariant.id, ProductVariant.stock).where(ProductVariant.id.in_(unique_ids))
    )
    return {int(row[0]): int(row[1]) for row in result.all()}


async def has_other_active_reservation_for_phone_product(
    db: AsyncSession,
    *,
    phone: str,
    product_ids: Sequence[int],
    exclude_order_id: int,
) -> bool:
    """Return True if another active reservation exists for (phone, product_id)."""
    unique_pids = sorted(set(product_ids))
    if not unique_pids:
        return False
    now_expr = db_utc_now_expr(db)
    found = await db.scalar(
        select(StockReservation.id)
        .where(
            StockReservation.phone == phone,
            StockReservation.product_id.in_(unique_pids),
            StockReservation.order_id != exclude_order_id,
            StockReservation.released_at.is_(None),
            StockReservation.expires_at > now_expr,
        )
        .limit(1)
    )
    return found is not None


async def create_stock_reservation(
    db: AsyncSession,
    *,
    order_id: int,
    product_id: int,
    variant_id: int,
    phone: str,
    qty: int,
    expires_at: datetime,
) -> StockReservation:
    """Insert a StockReservation hold row and flush."""
    reservation = StockReservation(
        order_id=order_id,
        product_id=product_id,
        variant_id=variant_id,
        phone=phone,
        qty=qty,
        expires_at=expires_at,
    )
    db.add(reservation)
    await db.flush()
    return reservation


async def release_order_reservations(
    db: AsyncSession,
    *,
    order_id: int,
    released_at: datetime,
) -> int:
    """Mark all active reservations for an order as released (idempotent)."""
    result = await db.execute(
        update(StockReservation)
        .where(
            StockReservation.order_id == order_id,
            StockReservation.released_at.is_(None),
        )
        .values(released_at=released_at)
    )
    cursor_result = cast(CursorResult[Any], result)
    return int(cursor_result.rowcount or 0)


async def atomic_adjust_variant_stock(
    db: AsyncSession,
    *,
    variant_id: int,
    delta: int,
    updated_at: datetime,
    unit_cost: Decimal | None = None,
    update_unit_cost: bool = False,
) -> int | None:
    """Atomically apply stock delta with non-negative guard and return new stock."""
    values: dict[str, Any] = {
        "stock": ProductVariant.stock + delta,
        "updated_at": updated_at,
    }
    if update_unit_cost:
        values["unit_cost"] = unit_cost

    stmt = update(ProductVariant).where(ProductVariant.id == variant_id)
    if delta < 0:
        stmt = stmt.where(ProductVariant.stock >= -delta)
    stmt = (
        stmt.values(**values)
        .returning(ProductVariant.stock)
        .execution_options(synchronize_session=False)
    )
    new_stock = await db.scalar(stmt)
    return int(new_stock) if new_stock is not None else None


async def create_stock_ledger_entry(
    db: AsyncSession,
    *,
    variant_id: int,
    delta: int,
    reason: str,
    stock_after: int,
    note: str | None = None,
    order_id: int | None = None,
    approval_id: int | None = None,
    admin_id: int | None = None,
) -> StockLedger:
    """Insert a StockLedger row and flush."""
    entry = StockLedger(
        variant_id=variant_id,
        delta=delta,
        reason=reason,
        note=note,
        order_id=order_id,
        approval_id=approval_id,
        admin_id=admin_id,
        stock_after=stock_after,
    )
    db.add(entry)
    await db.flush()
    return entry


async def get_order_ledger_rows(
    db: AsyncSession,
    *,
    order_id: int,
    reasons: Sequence[str],
    approval_id: int | None = None,
) -> list[StockLedger]:
    """Fetch StockLedger rows for an order matching any of the given reasons."""
    stmt = (
        select(StockLedger)
        .where(StockLedger.order_id == order_id, StockLedger.reason.in_(list(reasons)))
        .order_by(StockLedger.variant_id.asc(), StockLedger.id.asc())
    )
    if approval_id is not None:
        stmt = stmt.where(StockLedger.approval_id == approval_id)
    scalars = await db.scalars(stmt)
    return list(scalars.all())


def _active_reserved_subquery(db: AsyncSession) -> Subquery:
    now_expr = db_utc_now_expr(db)
    return (
        select(
            StockReservation.variant_id.label("variant_id"),
            func.coalesce(func.sum(StockReservation.qty), 0).label("reserved_qty"),
        )
        .where(
            StockReservation.released_at.is_(None),
            StockReservation.expires_at > now_expr,
        )
        .group_by(StockReservation.variant_id)
        .subquery()
    )


def active_reserved_qty_subquery(db: AsyncSession) -> Subquery:
    """Return active reservation totals keyed by variant for catalog stock filters."""
    return _active_reserved_subquery(db)


def _apply_inventory_filters[*Ts](
    stmt: Select[*Ts],
    *,
    reserved_expr: ColumnElement[Any],
    search: str | None,
    low_stock: bool | None,
    track_stock: bool | None,
    category_id: int | None,
    brand_id: int | None,
    active_products_only: bool,
) -> Select[*Ts]:
    stmt = stmt.where(Product.deleted_at.is_(None))
    if active_products_only:
        stmt = stmt.where(Product.is_active.is_(True), ProductVariant.is_active.is_(True))
    if category_id is not None:
        stmt = stmt.where(Product.category_id == category_id)
    if brand_id is not None:
        stmt = stmt.where(Product.brand_id == brand_id)
    if track_stock is not None:
        stmt = stmt.where(ProductVariant.track_stock.is_(track_stock))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                Product.name.ilike(pattern),
                Product.slug.ilike(pattern),
                ProductVariant.sku.ilike(pattern),
            )
        )
    available_expr = ProductVariant.stock - reserved_expr
    low_stock_cond = and_(
        ProductVariant.track_stock.is_(True),
        available_expr <= ProductVariant.low_stock_alert,
    )
    if low_stock is True:
        stmt = stmt.where(low_stock_cond)
    elif low_stock is False:
        stmt = stmt.where(not_(low_stock_cond))
    return stmt


async def list_inventory_overview(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    low_stock: bool | None = None,
    track_stock: bool | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
    active_products_only: bool = False,
) -> tuple[list[tuple[ProductVariant, Product, int]], int]:
    """Return paginated inventory variant rows with reserved quantity and total count."""
    reserved_subq = _active_reserved_subquery(db)
    reserved_expr = func.coalesce(reserved_subq.c.reserved_qty, 0)

    base_stmt = (
        select(ProductVariant, Product, reserved_expr.label("reserved_qty"))
        .join(Product, Product.id == ProductVariant.product_id)
        .outerjoin(reserved_subq, reserved_subq.c.variant_id == ProductVariant.id)
    )
    count_stmt = (
        select(func.count(ProductVariant.id))
        .join(Product, Product.id == ProductVariant.product_id)
        .outerjoin(reserved_subq, reserved_subq.c.variant_id == ProductVariant.id)
    )

    base_stmt = _apply_inventory_filters(
        base_stmt,
        reserved_expr=reserved_expr,
        search=search,
        low_stock=low_stock,
        track_stock=track_stock,
        category_id=category_id,
        brand_id=brand_id,
        active_products_only=active_products_only,
    )
    count_stmt = _apply_inventory_filters(
        count_stmt,
        reserved_expr=reserved_expr,
        search=search,
        low_stock=low_stock,
        track_stock=track_stock,
        category_id=category_id,
        brand_id=brand_id,
        active_products_only=active_products_only,
    )

    total = int((await db.scalar(count_stmt)) or 0)
    result = await db.execute(
        base_stmt.order_by(Product.id.desc(), ProductVariant.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = [(row[0], row[1], int(row[2])) for row in result.all()]
    return rows, total


async def list_inventory_export_rows(
    db: AsyncSession,
    *,
    search: str | None = None,
    low_stock: bool | None = None,
    track_stock: bool | None = None,
    category_id: int | None = None,
    brand_id: int | None = None,
) -> list[tuple[ProductVariant, Product, int]]:
    """Return all matching inventory variant rows ordered deterministically for CSV export."""
    reserved_subq = _active_reserved_subquery(db)
    reserved_expr = func.coalesce(reserved_subq.c.reserved_qty, 0)

    stmt = (
        select(ProductVariant, Product, reserved_expr.label("reserved_qty"))
        .join(Product, Product.id == ProductVariant.product_id)
        .outerjoin(reserved_subq, reserved_subq.c.variant_id == ProductVariant.id)
    )
    stmt = _apply_inventory_filters(
        stmt,
        reserved_expr=reserved_expr,
        search=search,
        low_stock=low_stock,
        track_stock=track_stock,
        category_id=category_id,
        brand_id=brand_id,
        active_products_only=False,
    )
    result = await db.execute(stmt.order_by(Product.id.asc(), ProductVariant.id.asc()))
    return [(row[0], row[1], int(row[2])) for row in result.all()]


async def get_inventory_kpis(db: AsyncSession) -> dict[str, Any]:
    """Compute overview KPI counts and optional stock cost value across non-deleted products."""
    reserved_subq = _active_reserved_subquery(db)
    reserved_expr = func.coalesce(reserved_subq.c.reserved_qty, 0)
    available_expr = ProductVariant.stock - reserved_expr

    low_stock_case = case(
        (
            and_(
                Product.is_active.is_(True),
                ProductVariant.is_active.is_(True),
                ProductVariant.track_stock.is_(True),
                available_expr <= ProductVariant.low_stock_alert,
            ),
            1,
        ),
        else_=0,
    )
    out_of_stock_case = case(
        (
            and_(
                Product.is_active.is_(True),
                ProductVariant.is_active.is_(True),
                ProductVariant.track_stock.is_(True),
                available_expr <= 0,
            ),
            1,
        ),
        else_=0,
    )
    tracked_case = case((ProductVariant.track_stock.is_(True), 1), else_=0)
    stock_value_expr = func.coalesce(
        func.sum(
            case(
                (
                    ProductVariant.unit_cost.is_not(None),
                    ProductVariant.stock * ProductVariant.unit_cost,
                ),
                else_=Decimal("0.00"),
            )
        ),
        Decimal("0.00"),
    )

    stmt = (
        select(
            func.count(ProductVariant.id),
            func.coalesce(func.sum(tracked_case), 0),
            func.coalesce(func.sum(ProductVariant.stock), 0),
            func.coalesce(func.sum(reserved_expr), 0),
            func.coalesce(func.sum(low_stock_case), 0),
            func.coalesce(func.sum(out_of_stock_case), 0),
            stock_value_expr,
        )
        .join(Product, Product.id == ProductVariant.product_id)
        .outerjoin(reserved_subq, reserved_subq.c.variant_id == ProductVariant.id)
        .where(Product.deleted_at.is_(None))
    )
    row = (await db.execute(stmt)).one()
    return {
        "total_variants": int(row[0] or 0),
        "tracked_variants": int(row[1] or 0),
        "total_physical_units": int(row[2] or 0),
        "total_reserved_units": int(row[3] or 0),
        "low_stock_count": int(row[4] or 0),
        "out_of_stock_count": int(row[5] or 0),
        "total_stock_value": Decimal(str(row[6] or "0.00")).quantize(Decimal("0.01")),
    }


async def get_variant_overview_row(
    db: AsyncSession,
    variant_id: int,
) -> tuple[ProductVariant, Product, int] | None:
    """Fetch a single variant with parent non-deleted product and active reserved qty."""
    rows = await get_variant_overview_rows(db, [variant_id])
    return rows[0] if rows else None


async def get_variant_overview_rows(
    db: AsyncSession,
    variant_ids: Sequence[int],
) -> list[tuple[ProductVariant, Product, int]]:
    """Fetch multiple variants with parent non-deleted products and active reserved quantities."""
    unique_ids = sorted(set(variant_ids))
    if not unique_ids:
        return []
    reserved_subq = _active_reserved_subquery(db)
    reserved_expr = func.coalesce(reserved_subq.c.reserved_qty, 0)
    result = await db.execute(
        select(ProductVariant, Product, reserved_expr.label("reserved_qty"))
        .join(Product, Product.id == ProductVariant.product_id)
        .outerjoin(reserved_subq, reserved_subq.c.variant_id == ProductVariant.id)
        .execution_options(populate_existing=True)
        .where(ProductVariant.id.in_(unique_ids), Product.deleted_at.is_(None))
        .order_by(ProductVariant.id.asc())
    )
    return [(row[0], row[1], int(row[2])) for row in result.all()]


async def list_stock_ledger(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    variant_id: int | None = None,
    product_id: int | None = None,
    reason: str | None = None,
    order_id: int | None = None,
) -> tuple[list[tuple[StockLedger, ProductVariant, Product, AdminUser | None]], int]:
    """Return paginated, filtered stock ledger entries with variant/product/admin metadata."""
    stmt = (
        select(StockLedger, ProductVariant, Product, AdminUser)
        .join(ProductVariant, ProductVariant.id == StockLedger.variant_id)
        .join(Product, Product.id == ProductVariant.product_id)
        .outerjoin(AdminUser, AdminUser.id == StockLedger.admin_id)
    )
    count_stmt = (
        select(func.count(StockLedger.id))
        .join(ProductVariant, ProductVariant.id == StockLedger.variant_id)
        .join(Product, Product.id == ProductVariant.product_id)
    )

    if variant_id is not None:
        stmt = stmt.where(StockLedger.variant_id == variant_id)
        count_stmt = count_stmt.where(StockLedger.variant_id == variant_id)
    if product_id is not None:
        stmt = stmt.where(ProductVariant.product_id == product_id)
        count_stmt = count_stmt.where(ProductVariant.product_id == product_id)
    if reason is not None:
        stmt = stmt.where(StockLedger.reason == reason)
        count_stmt = count_stmt.where(StockLedger.reason == reason)
    if order_id is not None:
        stmt = stmt.where(StockLedger.order_id == order_id)
        count_stmt = count_stmt.where(StockLedger.order_id == order_id)

    total = int((await db.scalar(count_stmt)) or 0)
    result = await db.execute(
        stmt.order_by(StockLedger.created_at.desc(), StockLedger.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows: list[tuple[StockLedger, ProductVariant, Product, AdminUser | None]] = [
        (row[0], row[1], row[2], row[3]) for row in result.all()
    ]
    return rows, total


async def list_products_for_sku_sync(db: AsyncSession) -> list[Product]:
    """Return all non-deleted products with variants eager-loaded for SKU consistency checks."""
    scalars = await db.scalars(
        select(Product)
        .options(selectinload(Product.variants))
        .where(Product.deleted_at.is_(None))
        .order_by(Product.id.asc())
    )
    return list(scalars.all())
