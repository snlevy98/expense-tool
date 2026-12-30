"""
Business logic for transactions: list with filters, update, delete, CSV export.
"""

import csv
import io
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.category import Category
from app.models.subcategory import Subcategory
from app.models.transaction import Transaction
from app.schemas.transaction import ReviewItem, TransactionOut, TransactionUpdate
from app.services import budget_lifecycle
from app.services.budget_math import (
    effective_category_expr,
    effective_subcategory_expr,
)


def _build_filters(
    query,
    account_id: uuid.UUID | None,
    category_id: uuid.UUID | None,
    subcategory_id: uuid.UUID | None,
    date_from: date | None,
    date_to: date | None,
    amount_min: Decimal | None,
    amount_max: Decimal | None,
    is_recurring: bool | None,
    uncategorized: bool | None = None,
    exclude_amazon: bool = False,
    amazon_only: bool = False,
    search: str | None = None,
):
    conditions = []
    if account_id:
        conditions.append(Transaction.account_id == account_id)
    if uncategorized:
        conditions.append(Transaction.category_id.is_(None))
    elif category_id:
        # Effective attribution: unreviewed transactions match via their AI
        # suggestion, so filtered lists agree with the budget Spent numbers.
        conditions.append(effective_category_expr() == category_id)
    if exclude_amazon:
        conditions.append(Transaction.merchant_name != "Amazon")
    if amazon_only:
        conditions.append(Transaction.merchant_name == "Amazon")
    if subcategory_id:
        conditions.append(effective_subcategory_expr() == subcategory_id)
    if date_from:
        conditions.append(Transaction.transaction_date >= date_from)
    if date_to:
        conditions.append(Transaction.transaction_date <= date_to)
    if amount_min is not None:
        conditions.append(Transaction.amount >= amount_min)
    if amount_max is not None:
        conditions.append(Transaction.amount <= amount_max)
    if is_recurring is not None:
        conditions.append(Transaction.is_recurring == is_recurring)
    if search:
        term = f"%{search}%"
        conditions.append(or_(
            Transaction.merchant_name.ilike(term),
            Transaction.raw_description.ilike(term),
        ))
    if conditions:
        query = query.where(and_(*conditions))
    return query


def _apply_sort(query, sort_by: str, sort_dir: str):
    column_map = {
        "date": Transaction.transaction_date,
        "transaction_date": Transaction.transaction_date,
        "amount": Transaction.amount,
        "merchant_name": Transaction.merchant_name,
    }
    col = column_map.get(sort_by, Transaction.transaction_date)
    if sort_dir == "asc":
        return query.order_by(col.asc())
    return query.order_by(col.desc())


def _to_transaction_out(txn: Transaction) -> TransactionOut:
    return TransactionOut(
        id=txn.id,
        account_id=txn.account_id,
        category_id=txn.category_id,
        subcategory_id=txn.subcategory_id,
        transaction_date=txn.transaction_date,
        raw_description=txn.raw_description,
        merchant_name=txn.merchant_name,
        amount=Decimal(str(txn.amount)),
        ai_suggested_category_id=txn.ai_suggested_category_id,
        ai_suggested_subcategory_id=txn.ai_suggested_subcategory_id,
        is_recurring=txn.is_recurring,
        import_source=txn.import_source,
        import_batch_id=txn.import_batch_id,
        budget_excluded=txn.budget_excluded,
        budget_excluded_source=txn.budget_excluded_source,
        note=txn.note,
        split_parent_id=txn.split_parent_id,
        bank_amount=None if txn.bank_amount is None else Decimal(str(txn.bank_amount)),
        created_at=txn.created_at,
        updated_at=txn.updated_at,
        category_name=txn.category.name if txn.category else None,
        subcategory_name=txn.subcategory.name if txn.subcategory else None,
        account_name=txn.account.name if txn.account else None,
    )


async def get_transactions(
    db: AsyncSession,
    account_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    subcategory_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    is_recurring: bool | None = None,
    uncategorized: bool | None = None,
    exclude_amazon: bool = False,
    search: str | None = None,
    sort_by: str = "date",
    sort_dir: str = "desc",
    skip: int = 0,
    limit: int = 100,
) -> dict:
    # Count query (same filters, no sort/pagination)
    count_query = select(func.count()).select_from(Transaction)
    count_query = _build_filters(
        count_query, account_id, category_id, subcategory_id,
        date_from, date_to, amount_min, amount_max, is_recurring, uncategorized,
        exclude_amazon=exclude_amazon, search=search,
    )
    total: int = (await db.execute(count_query)).scalar_one()

    # Data query
    query = select(Transaction).options(
        selectinload(Transaction.category),
        selectinload(Transaction.subcategory),
        selectinload(Transaction.account),
    )
    query = _build_filters(
        query, account_id, category_id, subcategory_id,
        date_from, date_to, amount_min, amount_max, is_recurring, uncategorized,
        exclude_amazon=exclude_amazon, search=search,
    )
    query = _apply_sort(query, sort_by, sort_dir)
    query = query.offset(skip).limit(limit)

    result = await db.execute(query)
    transactions = result.scalars().all()
    return {"items": [_to_transaction_out(t) for t in transactions], "total": total}


async def update_transaction(
    db: AsyncSession,
    transaction_id: uuid.UUID,
    body: TransactionUpdate,
) -> TransactionOut | None:
    result = await db.execute(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .options(
            selectinload(Transaction.category),
            selectinload(Transaction.subcategory),
            selectinload(Transaction.account),
        )
    )
    txn = result.scalar_one_or_none()
    if not txn:
        return None

    before = budget_lifecycle.budget_snapshot(txn)

    update_data = body.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(txn, field, value)

    await db.flush()
    await db.refresh(txn)

    # Re-settle any settled months this edit touched (FR-4.4). Confirming a
    # suggestion as it stands touches none: the charge already counted there.
    # Recomputing anyway could still lower a saved balance, by drawing an old
    # overage the balance couldn't cover when the month closed.
    after = budget_lifecycle.budget_snapshot(txn)
    if after != before:
        await budget_lifecycle.reconcile_transaction_change(db, [before, after])
    return _to_transaction_out(txn)


async def set_budget_exclusion(
    db: AsyncSession, transaction_id: uuid.UUID, excluded: bool
) -> TransactionOut | None:
    """Manually flag/unflag a transaction as budget-excluded (FR-4.2).
    The manual source always overrides rules (FR-4.3)."""
    result = await db.execute(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .options(
            selectinload(Transaction.category),
            selectinload(Transaction.subcategory),
            selectinload(Transaction.account),
        )
    )
    txn = result.scalar_one_or_none()
    if not txn:
        return None

    before = budget_lifecycle.budget_snapshot(txn)
    txn.budget_excluded = excluded
    txn.budget_excluded_source = "manual"
    await db.flush()
    # The database sets updated_at, so the flush leaves it unloaded, and
    # reading it later can't load it in async code. Without this the answer
    # failed and the change was rolled back.
    await db.refresh(txn)

    # Re-settle only if the charge moved in or out of a budget. Asking for the
    # state it already has must not settle its month again (see update_transaction).
    after = budget_lifecycle.budget_snapshot(txn)
    if after != before:
        await budget_lifecycle.reconcile_transaction_change(db, [before, after])
    return _to_transaction_out(txn)


MAX_REVIEW_ITEMS = 200


class ReviewRefused(ValueError):
    """The whole request is refused and nothing was written. The text is for the caller."""


async def _check_review_ids(db: AsyncSession, items: list[ReviewItem]) -> None:
    """Every target is both ids or neither, active, and the subcategory belongs
    to the category. `expected` is compared, not validated: it describes what
    the caller saw, which may be anything."""
    if not items:
        raise ReviewRefused("items is empty")
    if len(items) > MAX_REVIEW_ITEMS:
        raise ReviewRefused(f"at most {MAX_REVIEW_ITEMS} items at a time")
    ids = [item.transaction_id for item in items]
    if len(set(ids)) != len(ids):
        raise ReviewRefused("a transaction appears more than once")
    wanted = {item.subcategory_id for item in items if item.subcategory_id}
    subs = {}
    if wanted:
        rows = await db.execute(
            select(Subcategory.id, Subcategory.category_id, Subcategory.is_active, Category.is_active)
            .join(Category, Category.id == Subcategory.category_id)
            .where(Subcategory.id.in_(wanted))
        )
        subs = {row[0]: (row[1], row[2] and row[3]) for row in rows}
    for item in items:
        if (item.category_id is None) != (item.subcategory_id is None):
            raise ReviewRefused("give both category_id and subcategory_id, or neither")
        if item.subcategory_id is None:
            continue
        found = subs.get(item.subcategory_id)
        if found is None or not found[1]:
            raise ReviewRefused(f"subcategory {item.subcategory_id} is unknown or inactive")
        if found[0] != item.category_id:
            raise ReviewRefused(
                f"subcategory {item.subcategory_id} does not belong to category {item.category_id}"
            )


async def review_transactions(db: AsyncSession, items: list[ReviewItem]) -> dict:
    """File many transactions at once, or put them back (Sage's review screen).

    One database transaction. Each row is locked, in id order like enrichment's
    save, and changed only if it still holds what the caller saw (`expected`).
    Then budget months are settled again **once**, for every row whose budget
    snapshot moved. Confirming a suggestion as it stands moves none, so it
    settles nothing (see update_transaction). The stored suggestion is never
    touched, so a transaction put back comes back with its scores.
    """
    await _check_review_ids(db, items)
    rows = await db.execute(
        select(Transaction)
        .where(Transaction.id.in_([item.transaction_id for item in items]))
        .order_by(Transaction.id)
        .with_for_update()
    )
    current = {txn.id: txn for txn in rows.scalars()}

    results: list[dict] = []
    moved: list[Transaction] = []
    befores: dict[uuid.UUID, dict] = {}
    for item in items:
        txn = current.get(item.transaction_id)
        if txn is None:
            results.append({"transaction_id": item.transaction_id, "status": "missing"})
            continue
        now = {"category_id": txn.category_id, "subcategory_id": txn.subcategory_id}
        target = {"category_id": item.category_id, "subcategory_id": item.subcategory_id}
        expected = {
            "category_id": item.expected.category_id,
            "subcategory_id": item.expected.subcategory_id,
        }
        if now == target:
            status = "already"
        elif now != expected:
            status = "changed"
        else:
            befores[txn.id] = budget_lifecycle.budget_snapshot(txn)
            txn.category_id = item.category_id
            txn.subcategory_id = item.subcategory_id
            moved.append(txn)
            status = "filed"
        results.append({"transaction_id": txn.id, "status": status, "current": now})

    if moved:
        await db.flush()
        for txn in moved:
            # The database sets updated_at, and async code can't load it later.
            await db.refresh(txn)
    snapshots: list[dict] = []
    for txn in moved:
        after = budget_lifecycle.budget_snapshot(txn)
        if after != befores[txn.id]:
            snapshots += [befores[txn.id], after]
    if snapshots:
        await budget_lifecycle.reconcile_transaction_change(db, snapshots)

    for result in results:
        txn = current.get(result["transaction_id"])
        if txn is not None and result["status"] == "filed":
            result["current"] = {"category_id": txn.category_id, "subcategory_id": txn.subcategory_id}
    counts = {key: sum(r["status"] == key for r in results) for key in ("filed", "already", "changed", "missing")}
    return {"results": results, **counts}


async def delete_transaction(
    db: AsyncSession, transaction_id: uuid.UUID
) -> bool:
    result = await db.execute(
        select(Transaction).where(Transaction.id == transaction_id)
    )
    txn = result.scalar_one_or_none()
    if not txn:
        return False

    # Capture budget-relevant values before the hard delete (FR-4.4)
    before = budget_lifecycle.budget_snapshot(txn)

    await db.delete(txn)
    await db.flush()

    await budget_lifecycle.reconcile_transaction_change(db, [before])
    return True


async def export_transactions_csv(
    db: AsyncSession,
    account_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    subcategory_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    is_recurring: bool | None = None,
    search: str | None = None,
    sort_by: str = "date",
    sort_dir: str = "desc",
) -> str:
    """Return all matching transactions as a CSV string."""
    query = select(Transaction).options(
        selectinload(Transaction.category),
        selectinload(Transaction.subcategory),
        selectinload(Transaction.account),
    )
    query = _build_filters(
        query, account_id, category_id, subcategory_id,
        date_from, date_to, amount_min, amount_max, is_recurring, search=search,
    )
    query = _apply_sort(query, sort_by, sort_dir)

    result = await db.execute(query)
    transactions = result.scalars().all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "id", "date", "merchant_name", "raw_description",
        "amount", "category", "subcategory", "account",
        "is_recurring", "import_source", "import_batch_id",
    ])
    for t in transactions:
        writer.writerow([
            str(t.id),
            t.transaction_date.isoformat(),
            t.merchant_name,
            t.raw_description,
            t.amount,
            t.category.name if t.category else "",
            t.subcategory.name if t.subcategory else "",
            t.account.name if t.account else "",
            t.is_recurring,
            t.import_source,
            str(t.import_batch_id) if t.import_batch_id else "",
        ])
    return output.getvalue()
