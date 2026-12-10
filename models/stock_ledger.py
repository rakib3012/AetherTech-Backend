"""StockLedger ORM model for immutable variant stock mutation auditability."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.base import Base, utc_now

if TYPE_CHECKING:
    from models.admin import AdminUser
    from models.product_variant import ProductVariant


class StockLedger(Base):
    """Immutable ledger entry recording every variant physical stock mutation."""

    __tablename__ = "stock_ledger"
    __table_args__ = (
        CheckConstraint("delta != 0", name="ck_stock_ledger_delta_nonzero"),
        CheckConstraint(
            "reason IN ("
            "'initial_stock', 'stock_in', 'bulk_stock_in', 'adjustment', 'damage', "
            "'order_confirm', 'order_cancel_restore', 'order_fake_restore', 'return_restock'"
            ")",
            name="ck_stock_ledger_reason_valid",
        ),
        CheckConstraint("stock_after >= 0", name="ck_stock_ledger_stock_after_nonneg"),
        Index(
            "uq_stock_ledger_order_variant_confirm",
            "order_id",
            "variant_id",
            unique=True,
            postgresql_where=text("order_id IS NOT NULL AND reason = 'order_confirm'"),
            sqlite_where=text("order_id IS NOT NULL AND reason = 'order_confirm'"),
        ),
        Index(
            "uq_stock_ledger_order_variant_restore",
            "order_id",
            "variant_id",
            unique=True,
            postgresql_where=text(
                "order_id IS NOT NULL AND reason IN ('order_cancel_restore', 'order_fake_restore')"
            ),
            sqlite_where=text(
                "order_id IS NOT NULL AND reason IN ('order_cancel_restore', 'order_fake_restore')"
            ),
        ),
        Index(
            "uq_stock_ledger_return_approval",
            "order_id",
            "variant_id",
            "approval_id",
            unique=True,
            postgresql_where=text("approval_id IS NOT NULL AND reason = 'return_restock'"),
            sqlite_where=text("approval_id IS NOT NULL AND reason = 'return_restock'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    variant_id: Mapped[int] = mapped_column(
        ForeignKey("product_variants.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(40), index=True, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id", name="fk_stock_ledger_order_id_orders", ondelete="RESTRICT"),
        index=True,
        nullable=True,
    )
    approval_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="RESTRICT"),
        index=True,
        nullable=True,
    )
    stock_after: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        index=True,
        nullable=False,
    )

    variant: Mapped[ProductVariant] = relationship("ProductVariant")
    admin: Mapped[AdminUser | None] = relationship("AdminUser")
