"""
CSV import router: /preview, /enrich, and /confirm endpoints.

/preview  — parses + deduplicates only; returns immediately (no AI)
/enrich   — AI merchant normalization + category suggestion for a batch;
             returns 503 if it's worth retrying, 502 if it isn't
/confirm  — saves confirmed transactions to the database
"""

import asyncio
import logging
import uuid
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.middleware.auth import require_auth
from app.models.account import Account
from app.models.transaction import Transaction
from app.schemas.transaction import (
    EnrichRequest,
    EnrichResponse,
    EnrichResult,
    ImportConfirmRequest,
    ImportPreviewItem,
    ImportPreviewResponse,
    VenmoUnmatchedItem,
)
from app.services import ai_service, budget_lifecycle, budget_service, suggestions
from app.services.claude_client import ClaudeStopped
from app.services.csv_service import parse_file
from app.services.enrichment_service import run_background_enrichment

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/import", tags=["import"])


@router.post("/preview", response_model=ImportPreviewResponse)
async def preview_import(
    file: UploadFile,
    account_id: uuid.UUID = Form(...),
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> ImportPreviewResponse:
    """
    Parse an uploaded CSV/Excel file, deduplicate against existing transactions,
    and return a preview immediately. AI enrichment happens via POST /enrich.
    """
    allowed_extensions = (".csv", ".xlsx", ".xls")
    fname = (file.filename or "").lower()
    if not any(fname.endswith(ext) for ext in allowed_extensions):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only CSV and Excel (.xlsx, .xls) files are accepted.",
        )

    account_result = await db.execute(select(Account).where(Account.id == account_id))
    account = account_result.scalar_one_or_none()
    account_type = account.type if account else None
    sign_convention = account.sign_convention if account else "positive_expense"

    contents = await file.read()
    try:
        parsed_rows = parse_file(
            contents,
            filename=file.filename or "upload.csv",
            account_type=account_type,
            sign_convention=sign_convention,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if not parsed_rows:
        return ImportPreviewResponse(transactions=[], duplicates_skipped=0)

    # ---- Venmo bank-transfer matching ----
    # Rows where funding source / destination is a real bank account (not Venmo balance)
    # correspond to a charge or deposit that also appears on the linked bank statement.
    # Try to find the existing bank transaction (amount exact, date ±3 days, description
    # contains "venmo") and record its ID so /confirm can update it instead of inserting.
    venmo_unmatched: list[VenmoUnmatchedItem] = []
    for row in parsed_rows:
        if not row.get("is_venmo_bank_transfer"):
            continue
        date_val = row["transaction_date"]
        amount_val = row["amount"]
        match_result = await db.execute(
            select(Transaction).where(
                and_(
                    Transaction.amount == amount_val,
                    Transaction.transaction_date >= date_val - timedelta(days=3),
                    Transaction.transaction_date <= date_val + timedelta(days=3),
                    Transaction.raw_description.ilike("%venmo%"),
                )
            ).limit(1)
        )
        matched_txn = match_result.scalar_one_or_none()
        if matched_txn:
            row["matched_transaction_id"] = str(matched_txn.id)
        else:
            venmo_unmatched.append(
                VenmoUnmatchedItem(
                    transaction_date=date_val,
                    amount=amount_val,
                    merchant_name=row.get("merchant_name", ""),
                    raw_description=row.get("raw_description", ""),
                )
            )

    # Drop unmatched bank-transfer rows — they have no place to land
    parsed_rows = [
        r for r in parsed_rows
        if not r.get("is_venmo_bank_transfer") or r.get("matched_transaction_id")
    ]

    if not parsed_rows and not venmo_unmatched:
        return ImportPreviewResponse(transactions=[], duplicates_skipped=0)

    # ---- Duplicate detection ----

    # --- External-reference deduplication (for banks that export a unique ID) ---
    refs_in_file = [r["external_reference"] for r in parsed_rows if r.get("external_reference")]
    existing_refs: set[str] = set()
    if refs_in_file:
        ref_result = await db.execute(
            select(Transaction.external_reference).where(
                and_(
                    Transaction.account_id == account_id,
                    Transaction.external_reference.in_(refs_in_file),
                )
            )
        )
        existing_refs = {row[0] for row in ref_result.fetchall() if row[0]}

    # --- Fingerprint deduplication (date + amount + description) ---
    # Count how many times each unique fingerprint appears in this import file.
    # Then query the DB for how many existing transactions match each fingerprint.
    # We consume one DB match per import row — so if two identical rows are in
    # the file but only one is in the DB, the first is a duplicate and the second
    # is imported as new.
    no_ref_rows = [r for r in parsed_rows if not r.get("external_reference")]
    import_fp_counts: Counter = Counter()
    for row in no_ref_rows:
        # Use native types (date, Decimal) as keys — both are hashable and are what
        # asyncpg expects in parameterised queries against Date/Numeric columns.
        fp = (row["transaction_date"], row["amount"], row["raw_description"])
        import_fp_counts[fp] += 1

    fp_db_counts: dict[tuple, int] = {}
    for fp in import_fp_counts:
        date_val, amount_val, desc_val = fp
        count_result = await db.execute(
            select(func.count()).select_from(Transaction).where(
                and_(
                    Transaction.account_id == account_id,
                    Transaction.transaction_date == date_val,   # date object
                    Transaction.amount == amount_val,           # Decimal object
                    Transaction.raw_description == desc_val,
                )
            )
        )
        fp_db_counts[fp] = count_result.scalar_one()

    # Track how many DB matches we've consumed per fingerprint as we scan rows
    fp_consumed: Counter = Counter()

    def _is_duplicate(row: dict) -> bool:
        ref = row.get("external_reference")
        if ref:
            return ref in existing_refs
        fp = (row["transaction_date"], row["amount"], row["raw_description"])
        db_count = fp_db_counts.get(fp, 0)
        if db_count == 0:
            return False
        # Consume one DB match — subsequent identical rows in the same file are new
        if fp_consumed[fp] < db_count:
            fp_consumed[fp] += 1
            return True
        return False

    unique_rows = [r for r in parsed_rows if not _is_duplicate(r)]
    duplicates_skipped = len(parsed_rows) - len(unique_rows)

    if not unique_rows:
        return ImportPreviewResponse(
            transactions=[],
            duplicates_skipped=duplicates_skipped,
            venmo_unmatched=venmo_unmatched,
        )

    # Build preview items with raw data — AI enrichment happens client-side via /enrich
    preview_items = [
        ImportPreviewItem(
            index=idx,
            raw_description=row["raw_description"],
            merchant_name=row.get("merchant_name") or row["raw_description"],
            amount=Decimal(str(row["amount"])),
            transaction_date=row["transaction_date"],
            import_source=row["import_source"],
            external_reference=row.get("external_reference"),
            ai_suggested_category_id=None,
            ai_suggested_subcategory_id=None,
            matched_transaction_id=uuid.UUID(row["matched_transaction_id"])
                if row.get("matched_transaction_id") else None,
        )
        for idx, row in enumerate(unique_rows)
    ]

    return ImportPreviewResponse(
        transactions=preview_items,
        duplicates_skipped=duplicates_skipped,
        venmo_unmatched=venmo_unmatched,
    )


@router.post("/enrich", response_model=EnrichResponse)
async def enrich_batch(
    body: EnrichRequest,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> EnrichResponse:
    """
    AI-enrich a batch of transactions: normalize merchant names and suggest categories.
    Returns 503 when Claude is briefly unavailable, so the client can retry with
    backoff, and 502 when trying again won't help.
    """
    if not body.transactions:
        return EnrichResponse(results=[])

    context = await suggestions.load_context(db)

    # Amazon transactions skip AI entirely: they have their own flow
    regular = [
        item for item in body.transactions if not suggestions.is_amazon(item.raw_description)
    ]
    names: dict[int, str] = {}
    try:
        # Skipped for Venmo, since merchant_name is already set to the other
        # person's name during CSV parsing.
        if (body.account_type or "").lower() != "venmo":
            names = await ai_service.clean_merchant_names(
                [
                    {"raw_description": t.raw_description, "merchant_name": t.merchant_name}
                    for t in regular
                ]
            )
        outcomes, stopped = await suggestions.suggest(
            [
                {
                    "merchant_name": names.get(i, t.merchant_name),
                    "raw_description": t.raw_description,
                    "amount": str(t.amount),
                }
                for i, t in enumerate(regular)
            ],
            context,
        )
        if stopped:
            raise stopped
    except ClaudeStopped as exc:
        # The page retries a 503 for about a minute, so anything waiting can't
        # fix gets a different code. Either way the rows can still be imported,
        # and stay waiting for a later run.
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE if exc.temporary
                else status.HTTP_502_BAD_GATEWAY
            ),
            detail=f"AI suggestions are unavailable: {exc}.",
        ) from exc

    results = {
        item.index: EnrichResult(index=item.index, merchant_name="Amazon")
        for item in body.transactions
    }
    for i, (item, outcome) in enumerate(zip(regular, outcomes)):
        category_id, subcategory_id = (
            suggestions.top_ids(outcome.suggestion) if outcome.suggestion else (None, None)
        )
        results[item.index] = EnrichResult(
            index=item.index,
            merchant_name=names.get(i, item.merchant_name),
            ai_suggested_category_id=category_id,
            ai_suggested_subcategory_id=subcategory_id,
        )
    return EnrichResponse(results=list(results.values()))


@router.post("/confirm", status_code=status.HTTP_201_CREATED)
async def confirm_import(
    body: ImportConfirmRequest,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> dict:
    """
    Save confirmed transactions to the database.
    Assigns a shared import_batch_id to all rows in the batch.
    Triggers async recurring detection after saving.
    """
    if not body.transactions:
        return {"imported": 0, "import_batch_id": None}

    import_batch_id = uuid.uuid4()
    saved_transactions: list[Transaction] = []

    for item in body.transactions:
        if item.matched_transaction_id:
            # Venmo→bank match: enrich the existing bank transaction in-place.
            # Preserves the original account, amount, date, and any manual categorization.
            match_result = await db.execute(
                select(Transaction).where(Transaction.id == item.matched_transaction_id)
            )
            existing = match_result.scalar_one_or_none()
            if existing:
                existing.merchant_name = item.merchant_name
                existing.raw_description = item.raw_description
                existing.ai_suggested_category_id = item.ai_suggested_category_id
                existing.ai_suggested_subcategory_id = item.ai_suggested_subcategory_id
                existing.suggestion = None  # it described the old ids
                existing.suggestion_sure = False
                existing.ai_enriched = _has_a_category(existing)
                existing.import_batch_id = import_batch_id
                saved_transactions.append(existing)
        else:
            txn = Transaction(
                id=uuid.uuid4(),
                account_id=item.account_id,
                category_id=item.category_id,
                subcategory_id=item.subcategory_id,
                transaction_date=item.transaction_date,
                raw_description=item.raw_description,
                merchant_name=item.merchant_name,
                amount=item.amount,
                ai_suggested_category_id=item.ai_suggested_category_id,
                ai_suggested_subcategory_id=item.ai_suggested_subcategory_id,
                is_recurring=False,
                import_source=item.import_source,
                import_batch_id=import_batch_id,
                external_reference=item.external_reference,
            )
            txn.ai_enriched = _has_a_category(txn)
            db.add(txn)
            saved_transactions.append(txn)

    await db.flush()

    # Late-arriving transactions dated in already-settled months re-settle
    # those months (FR-2.4 / FR-4.4). Venmo match-updates don't change
    # date/amount/subcategory, so only categorized inserts can have an effect.
    await budget_lifecycle.reconcile_transaction_change(
        db, [budget_lifecycle.budget_snapshot(t) for t in saved_transactions]
    )

    # Auto-exclude per the exclusion rules (FR-4.3); re-settles affected months.
    await budget_service.apply_exclusion_rules(db, saved_transactions)

    # The enrichment run has its own sessions, so it has to be able to see the rows.
    await db.commit()

    asyncio.create_task(_run_recurring_detection(saved_transactions, db))

    # Enrich any transactions that got no suggestion before confirm
    if any(not t.ai_enriched for t in saved_transactions):
        asyncio.create_task(run_background_enrichment())

    return {"imported": len(saved_transactions), "import_batch_id": str(import_batch_id)}


def _has_a_category(txn: Transaction) -> bool:
    """Confirmed or suggested. The page's own "enriched" flag isn't enough: it
    also covers rows that were sent for a suggestion and didn't get one."""
    return (txn.category_id or txn.ai_suggested_category_id) is not None


async def _run_recurring_detection(
    new_transactions: list[Transaction], db: AsyncSession
) -> None:
    """Background task: detect recurring patterns in the newly imported batch."""
    try:
        txn_dicts = [
            {
                "id": str(t.id),
                "merchant_name": t.merchant_name,
                "amount": float(t.amount),
                "transaction_date": t.transaction_date,
            }
            for t in new_transactions
        ]
        recurring_ids = await ai_service.detect_recurring(txn_dicts)
        if recurring_ids:
            recurring_uuid_set = {uuid.UUID(rid) for rid in recurring_ids if rid}
            for txn in new_transactions:
                if txn.id in recurring_uuid_set:
                    txn.is_recurring = True
            await db.commit()
    except Exception as exc:
        logger.warning("Background recurring detection failed: %s", exc)
