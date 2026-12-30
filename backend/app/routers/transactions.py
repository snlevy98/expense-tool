import asyncio
import uuid
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.middleware.auth import require_auth
from app.models.transaction import Transaction
from app.schemas.budget import BudgetExclusionUpdate
from app.schemas.transaction import (
    EnrichPendingResponse,
    EnrichStatusResponse,
    PaginatedTransactions,
    ReviewRequest,
    ReviewResponse,
    SplitRequest,
    SplitResponse,
    TransactionOut,
    TransactionUpdate,
    UnsplitRequest,
    UnsplitResponse,
)
from app.services import split_service
from app.services.claude_client import blocked_reason
from app.services.enrichment_service import (
    get_enrichment_status,
    is_enrichment_running,
    retry_waiting,
    run_background_enrichment,
)
from app.services.transaction_service import (
    ReviewRefused,
    delete_transaction,
    export_transactions_csv,
    get_transactions,
    review_transactions,
    set_budget_exclusion,
    update_transaction,
)

router = APIRouter(prefix="/transactions", tags=["transactions"])


@router.get("/enrich-status", response_model=EnrichStatusResponse)
async def enrich_status(
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> EnrichStatusResponse:
    """Background enrichment: progress, what is left and why, and AI spend."""
    return EnrichStatusResponse(**await get_enrichment_status(db))


@router.get("/uncategorized-count")
async def uncategorized_count(
    exclude_amazon: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> dict:
    conditions = [Transaction.category_id.is_(None)]
    if exclude_amazon:
        conditions.append(Transaction.merchant_name != "Amazon")
    result = await db.execute(
        select(func.count()).select_from(Transaction).where(and_(*conditions))
    )
    return {"count": result.scalar_one()}


@router.post("/review", response_model=ReviewResponse)
async def review_transactions_endpoint(
    body: ReviewRequest,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> ReviewResponse:
    """File up to 200 transactions at once, or put them back (Sage's review
    screen). Each one changes only if it still holds `expected`; the rest are
    reported, not refused. Budget months are settled again once for all of
    them. A bad category or subcategory refuses the whole request with 422."""
    try:
        return ReviewResponse(**await review_transactions(db, body.items))
    except ReviewRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


@router.get("/export")
async def export_transactions(
    account_id: uuid.UUID | None = Query(None),
    category_id: uuid.UUID | None = Query(None),
    subcategory_id: uuid.UUID | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    amount_min: Decimal | None = Query(None),
    amount_max: Decimal | None = Query(None),
    is_recurring: bool | None = Query(None),
    search: str | None = Query(None),
    sort_by: str = Query("date", pattern="^(date|transaction_date|amount|merchant_name)$"),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
):
    csv_content = await export_transactions_csv(
        db,
        account_id=account_id,
        category_id=category_id,
        subcategory_id=subcategory_id,
        date_from=date_from,
        date_to=date_to,
        amount_min=amount_min,
        amount_max=amount_max,
        is_recurring=is_recurring,
        search=search,
        sort_by=sort_by,
        sort_dir=sort_dir,
    )
    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=transactions.csv"},
    )


@router.get("/", response_model=PaginatedTransactions)
async def list_transactions(
    account_id: uuid.UUID | None = Query(None),
    category_id: uuid.UUID | None = Query(None),
    subcategory_id: uuid.UUID | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    amount_min: Decimal | None = Query(None),
    amount_max: Decimal | None = Query(None),
    is_recurring: bool | None = Query(None),
    search: str | None = Query(None),
    sort_by: str = Query("date", pattern="^(date|transaction_date|amount|merchant_name)$"),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
    uncategorized: bool | None = Query(None),
    exclude_amazon: bool = Query(False),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> PaginatedTransactions:
    return await get_transactions(
        db,
        account_id=account_id,
        category_id=category_id,
        subcategory_id=subcategory_id,
        date_from=date_from,
        date_to=date_to,
        amount_min=amount_min,
        amount_max=amount_max,
        is_recurring=is_recurring,
        uncategorized=uncategorized,
        exclude_amazon=exclude_amazon,
        search=search,
        sort_by=sort_by,
        sort_dir=sort_dir,
        skip=skip,
        limit=limit,
    )


@router.put("/{transaction_id}", response_model=TransactionOut)
async def update_transaction_endpoint(
    transaction_id: uuid.UUID,
    body: TransactionUpdate,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> TransactionOut:
    result = await update_transaction(db, transaction_id, body)
    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found"
        )
    return result


@router.post("/{transaction_id}/split", response_model=SplitResponse)
async def split_transaction_endpoint(
    transaction_id: uuid.UUID,
    body: SplitRequest,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> SplitResponse:
    """Split a waiting charge into parts in different categories (Sage's review
    screen). The bank's row becomes the last part and keeps its reference, as
    Plaid sync expects. A transaction that changed since the caller saw it is
    reported as changed, not split."""
    try:
        return SplitResponse(
            **await split_service.split_transaction(db, transaction_id, body.parts, body.expected)
        )
    except split_service.SplitRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


@router.post("/{transaction_id}/unsplit", response_model=UnsplitResponse)
async def unsplit_transaction_endpoint(
    transaction_id: uuid.UUID,
    body: UnsplitRequest,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> UnsplitResponse:
    """Undo a split, all or nothing: refused (as changed) if any row differs
    from what the split left."""
    try:
        return UnsplitResponse(
            **await split_service.unsplit_transaction(
                db, transaction_id, body.parts, body.bank_amount, body.restore
            )
        )
    except split_service.SplitRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


@router.patch("/{transaction_id}/budget-exclusion", response_model=TransactionOut)
async def set_budget_exclusion_endpoint(
    transaction_id: uuid.UUID,
    body: BudgetExclusionUpdate,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> TransactionOut:
    """Flag/unflag a transaction as budget-excluded (FR-4.2)."""
    result = await set_budget_exclusion(db, transaction_id, body.budget_excluded)
    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found"
        )
    return result


@router.delete("/{transaction_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_transaction_endpoint(
    transaction_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> None:
    deleted = await delete_transaction(db, transaction_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found"
        )


@router.post("/enrich-pending", response_model=EnrichPendingResponse)
async def enrich_pending(
    db: AsyncSession = Depends(get_db),
    auth: dict = Depends(require_auth),
) -> EnrichPendingResponse:
    """
    Try every waiting transaction again, including ones that had used up their
    attempts. Returns immediately — enrichment runs as a background task.

    Answers 502 when Claude can't be asked at all (a missing setting, or the
    spending cap), because that is what the page shows as an error. The run
    still starts: it settles the rows that don't need Claude.
    """
    if is_enrichment_running():
        return EnrichPendingResponse(
            queued=0,
            message="Enrichment is already running — suggestions will appear shortly.",
        )

    count = await retry_waiting(db)
    if not count:
        return EnrichPendingResponse(queued=0, message="No transactions need enrichment.")
    # The run has its own sessions, so it has to be able to see the retry.
    await db.commit()

    asyncio.create_task(run_background_enrichment())
    if reason := await blocked_reason():
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"AI suggestions are stopped: {reason}.",
        )
    return EnrichPendingResponse(
        queued=count,
        message=f"Enrichment started for {count} transaction{'s' if count != 1 else ''}.",
    )
