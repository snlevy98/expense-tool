import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class TransactionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_id: uuid.UUID
    category_id: uuid.UUID | None
    subcategory_id: uuid.UUID | None
    transaction_date: date
    raw_description: str
    merchant_name: str
    amount: Decimal
    ai_suggested_category_id: uuid.UUID | None
    ai_suggested_subcategory_id: uuid.UUID | None
    is_recurring: bool
    import_source: str
    import_batch_id: uuid.UUID | None
    external_reference: str | None = None
    budget_excluded: bool = False
    budget_excluded_source: str | None = None
    note: str | None = None
    split_parent_id: uuid.UUID | None = None
    bank_amount: Decimal | None = None
    created_at: datetime
    updated_at: datetime

    # Joined names
    category_name: str | None = None
    subcategory_name: str | None = None
    account_name: str | None = None


class TransactionUpdate(BaseModel):
    category_id: uuid.UUID | None = None
    subcategory_id: uuid.UUID | None = None
    # The column holds 200; a longer name used to fail with a 500.
    merchant_name: str | None = Field(default=None, max_length=200)
    raw_description: str | None = None
    amount: Decimal | None = None
    transaction_date: date | None = None
    # Blank clears it.
    note: str | None = Field(default=None, max_length=500)

    @field_validator("merchant_name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            raise ValueError("merchant_name can't be blank")
        return value

    @field_validator("note")
    @classmethod
    def _blank_note_is_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class ReviewIds(BaseModel):
    """A transaction's confirmed category and subcategory: both, or neither."""

    category_id: uuid.UUID | None = None
    subcategory_id: uuid.UUID | None = None


class ReviewItem(ReviewIds):
    """File one transaction, but only if it still holds `expected`.

    category_id and subcategory_id are what to set. Null for both puts the
    transaction back in the queue, which is how an undo is sent.
    """

    transaction_id: uuid.UUID
    expected: ReviewIds


class ReviewRequest(BaseModel):
    items: list[ReviewItem]


class ReviewResult(BaseModel):
    transaction_id: uuid.UUID
    # filed: changed as asked. already: it held that already (a retry, or the
    # same choice made elsewhere). changed: it no longer held `expected`, so it
    # was left alone. missing: no such transaction.
    status: str
    current: ReviewIds | None = None


class ReviewResponse(BaseModel):
    results: list[ReviewResult]
    filed: int
    already: int
    changed: int
    missing: int


class SplitPart(BaseModel):
    """One part of a split. Every part but the last gives its amount; the last
    is null and takes whatever is left."""

    category_id: uuid.UUID
    subcategory_id: uuid.UUID
    amount: Decimal | None = None


class SplitExpected(ReviewIds):
    """What the caller saw: unfiled, at this amount. A transaction that no
    longer matches is not split, and is reported as changed."""

    amount: Decimal


class SplitRequest(BaseModel):
    parts: list[SplitPart]
    expected: SplitExpected


class SplitPartOut(BaseModel):
    """A row of a split as it now stands. `bank` is the row the bank knows
    about, which is always the last part."""

    id: uuid.UUID
    amount: Decimal
    category_id: uuid.UUID | None
    subcategory_id: uuid.UUID | None
    transaction_date: date
    budget_excluded: bool
    bank: bool


class SplitCurrent(ReviewIds):
    amount: Decimal


class SplitResponse(BaseModel):
    # split: done. changed: it no longer matched `expected`, so nothing was
    # done. missing: no such transaction.
    status: str
    current: SplitCurrent | None = None
    parts: list[SplitPartOut] = []
    bank_amount: Decimal | None = None


class UnsplitPart(BaseModel):
    """A row as the split left it. Undo goes ahead only if every row still
    matches."""

    id: uuid.UUID
    amount: Decimal
    category_id: uuid.UUID | None
    subcategory_id: uuid.UUID | None
    transaction_date: date
    budget_excluded: bool = False


class UnsplitRequest(BaseModel):
    parts: list[UnsplitPart]
    bank_amount: Decimal
    restore: ReviewIds = ReviewIds()


class UnsplitResponse(BaseModel):
    # unsplit: done. changed: some row differs from what the split left (the
    # ids are listed), so nothing was done. missing: the bank's row is gone.
    status: str
    changed: list[uuid.UUID] = []


class ImportPreviewItem(BaseModel):
    index: int
    raw_description: str
    merchant_name: str
    amount: Decimal
    transaction_date: date
    import_source: str
    external_reference: str | None = None
    ai_suggested_category_id: uuid.UUID | None = None
    ai_suggested_subcategory_id: uuid.UUID | None = None
    matched_transaction_id: uuid.UUID | None = None


class VenmoUnmatchedItem(BaseModel):
    transaction_date: date
    amount: Decimal
    merchant_name: str
    raw_description: str


class ImportPreviewResponse(BaseModel):
    transactions: list[ImportPreviewItem]
    duplicates_skipped: int = 0
    venmo_unmatched: list[VenmoUnmatchedItem] = []


class ImportConfirmItem(BaseModel):
    raw_description: str
    merchant_name: str
    amount: Decimal
    transaction_date: date
    import_source: str
    account_id: uuid.UUID
    external_reference: str | None = None
    category_id: uuid.UUID | None = None
    subcategory_id: uuid.UUID | None = None
    ai_suggested_category_id: uuid.UUID | None = None
    ai_suggested_subcategory_id: uuid.UUID | None = None
    # frontend sets True for rows that went through /enrich, with or without
    # getting a suggestion there
    ai_enriched: bool = False
    matched_transaction_id: uuid.UUID | None = None  # set for Venmo→bank matches


class ImportConfirmRequest(BaseModel):
    transactions: list[ImportConfirmItem]


class PaginatedTransactions(BaseModel):
    items: list[TransactionOut]
    total: int


class EnrichItem(BaseModel):
    index: int
    raw_description: str
    merchant_name: str
    amount: Decimal


class EnrichRequest(BaseModel):
    transactions: list[EnrichItem]
    account_type: str | None = None


class EnrichResult(BaseModel):
    index: int
    merchant_name: str
    ai_suggested_category_id: uuid.UUID | None = None
    ai_suggested_subcategory_id: uuid.UUID | None = None


class EnrichResponse(BaseModel):
    results: list[EnrichResult]


class EnrichPendingResponse(BaseModel):
    queued: int
    message: str


class EnrichStatusResponse(BaseModel):
    running: bool
    processed: int
    total: int
    # Rows still without a suggestion: ones the next run will try, and ones
    # that used up their attempts (Auto-categorize tries those again).
    waiting: int
    given_up: int
    # Why the rows above are still there, as of the last try.
    last_error: str | None
    last_error_at: datetime | None
    # What is wrong with the AI settings right now, if anything.
    settings_problem: str | None
    month_spend_usd: float
    monthly_cap_usd: float | None
