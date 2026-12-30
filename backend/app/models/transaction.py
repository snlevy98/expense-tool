import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin


class Transaction(Base, TimestampMixin):
    __tablename__ = "transactions"
    __table_args__ = (
        # Partial index over unenriched rows only — stays small as rows process.
        Index(
            "ix_transactions_ai_enriched_false",
            "ai_enriched",
            postgresql_where=text("ai_enriched = false"),
        ),
        # Covers the budget Spent aggregation (subcategory + date + exclusion).
        Index(
            "ix_transactions_subcat_date",
            "subcategory_id",
            "transaction_date",
            "budget_excluded",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id"), nullable=False
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id"), nullable=True
    )
    subcategory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("subcategories.id"), nullable=True
    )
    transaction_date: Mapped[date] = mapped_column(Date, nullable=False)
    raw_description: Mapped[str] = mapped_column(Text, nullable=False)
    merchant_name: Mapped[str] = mapped_column(String(200), nullable=False)
    amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    ai_suggested_category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    ai_suggested_subcategory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # Everything that was suggested, with scores, in the shape documented in
    # services/suggestions.py. Its top pick always equals the two ids above.
    # Empty on rows from before scores existed and on CSV imports.
    suggestion: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    suggestion_sure: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    is_recurring: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # True once the row needs nothing more from enrichment. A row that got no
    # suggestion stays False, so the next run picks it up again.
    ai_enriched: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enrich_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    enrich_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    enrich_error_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    import_source: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    external_reference: Mapped[str | None] = mapped_column(
        String(200), nullable=True, index=True
    )
    # Budget exclusion (FR-4.2): a flagged transaction is ignored by all budget
    # math. Distinct from categories.budget_excluded, which marks a whole
    # category (Income, Investments) as outside the budget system entirely.
    budget_excluded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    budget_excluded_source: Mapped[str | None] = mapped_column(
        String(10), nullable=True  # 'manual' | 'rule'
    )
    # A split charge (Amazon itemization). The row the bank knows about stays
    # as the taxes/fees remainder and records the amount the bank charged; each
    # item row points back at it. Without both, a later Plaid change to that
    # charge would put the full amount back beside its items.
    split_parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    bank_amount: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    # What the household wrote about this charge. Nothing else reads it.
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    account:Mapped["Account"] = relationship(  # noqa: F821
        "Account", back_populates="transactions"
    )
    category: Mapped["Category | None"] = relationship(  # noqa: F821
        "Category", back_populates="transactions"
    )
    subcategory: Mapped["Subcategory | None"] = relationship(  # noqa: F821
        "Subcategory", back_populates="transactions"
    )
