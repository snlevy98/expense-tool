"""
Splitting one charge into parts in different categories, and undoing it.

It follows the split-charge contract Plaid sync relies on (Increment 33,
plaid_service._apply_sync_updates):

  - The bank's row keeps its id and `external_reference`, records what the bank
    charged in `bank_amount`, and becomes the **last** part: it holds whatever
    the other parts leave.
  - Every other part is a new row with `split_parent_id` pointing at it.

So when the bank later changes the charge, the difference lands on the last
part and the parts still add up to it; when it removes the charge, the parts go
too; a charge re-posted under a new id keeps its split.

Parts add up to the charge to the cent. A refund (a negative charge) splits
into negative parts. A transaction that is already split, or is a part of one,
is refused.

Undo deletes the parts the split made and gives the bank's row back its whole
amount and no category, so it waits for review again with its suggestion
intact. It refuses, and changes nothing, if any row differs from what the split
left: refiled, edited, or changed by the bank.

Both settle budget months once, for the pairs whose spending moved.
"""

import uuid
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.subcategory import Subcategory
from app.models.transaction import Transaction
from app.services import budget_lifecycle

MAX_PARTS = 10
CENT = Decimal("0.01")
IMPORT_SOURCE = "split"


class SplitRefused(ValueError):
    """Nothing was written. The text is for the caller."""


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT)


def _part_out(txn: Transaction, bank: bool) -> dict:
    return {
        "id": txn.id,
        "amount": _money(txn.amount),
        "category_id": txn.category_id,
        "subcategory_id": txn.subcategory_id,
        "transaction_date": txn.transaction_date,
        "budget_excluded": bool(txn.budget_excluded),
        "bank": bank,
    }


async def _check_pairs(db: AsyncSession, pairs: list[tuple[uuid.UUID, uuid.UUID]]) -> None:
    wanted = {sub for _, sub in pairs}
    rows = await db.execute(
        select(Subcategory.id, Subcategory.category_id, Subcategory.is_active, Category.is_active)
        .join(Category, Category.id == Subcategory.category_id)
        .where(Subcategory.id.in_(wanted))
    )
    found = {row[0]: (row[1], row[2] and row[3]) for row in rows}
    for cat, sub in pairs:
        known = found.get(sub)
        if known is None or not known[1]:
            raise SplitRefused(f"subcategory {sub} is unknown or inactive")
        if known[0] != cat:
            raise SplitRefused(f"subcategory {sub} does not belong to category {cat}")


def _amount_of(value, sign: int) -> Decimal:
    amount = Decimal(str(value))
    if amount != amount.quantize(CENT):
        raise SplitRefused("amounts are whole cents")
    amount = amount.quantize(CENT)
    if amount == 0 or (amount > 0) != (sign > 0):
        raise SplitRefused(
            "each part must be a refund too" if sign < 0 else "each part must be more than zero"
        )
    return amount


async def split_transaction(
    db: AsyncSession, transaction_id: uuid.UUID, parts: list, expected
) -> dict:
    """Split one waiting transaction. `parts` are SplitPart (the last with no
    amount); `expected` is what the caller saw: unfiled, at this amount."""
    if not 2 <= len(parts) <= MAX_PARTS:
        raise SplitRefused(f"a split has 2 to {MAX_PARTS} parts")
    if parts[-1].amount is not None:
        raise SplitRefused("the last part takes whatever is left, so it has no amount")
    if any(p.amount is None for p in parts[:-1]):
        raise SplitRefused("every part but the last needs an amount")
    await _check_pairs(db, [(p.category_id, p.subcategory_id) for p in parts])

    txn = (
        await db.execute(
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if txn is None:
        return {"status": "missing"}
    children = (
        await db.execute(select(Transaction.id).where(Transaction.split_parent_id == txn.id))
    ).first()
    if txn.bank_amount is not None or txn.split_parent_id is not None or children:
        raise SplitRefused("this transaction is already split")

    total = _money(txn.amount)
    current = {"category_id": txn.category_id, "subcategory_id": txn.subcategory_id, "amount": total}
    if (
        txn.category_id != expected.category_id
        or txn.subcategory_id != expected.subcategory_id
        or total != _money(expected.amount)
    ):
        return {"status": "changed", "current": current}
    if total == 0:
        raise SplitRefused("there is nothing to split in a charge of 0")

    sign = 1 if total > 0 else -1
    given = [_amount_of(p.amount, sign) for p in parts[:-1]]
    rest = total - sum(given, Decimal("0"))
    if rest == 0 or (rest > 0) != (sign > 0):
        raise SplitRefused(f"the parts add up to more than {abs(total)}")

    before = budget_lifecycle.budget_snapshot(txn)
    made: list[Transaction] = []
    for part, amount in zip(parts[:-1], given):
        child = Transaction(
            id=uuid.uuid4(),
            account_id=txn.account_id,
            transaction_date=txn.transaction_date,
            raw_description=txn.raw_description,
            merchant_name=txn.merchant_name,
            amount=amount,
            category_id=part.category_id,
            subcategory_id=part.subcategory_id,
            ai_suggested_category_id=part.category_id,
            ai_suggested_subcategory_id=part.subcategory_id,
            ai_enriched=True,
            is_recurring=False,
            import_source=IMPORT_SOURCE,
            import_batch_id=txn.import_batch_id,
            # A charge left out of the budget stays out in every part (Levy, 2026-12-29).
            budget_excluded=txn.budget_excluded,
            budget_excluded_source=txn.budget_excluded_source,
            split_parent_id=txn.id,
        )
        db.add(child)
        made.append(child)

    last = parts[-1]
    txn.bank_amount = total
    txn.amount = rest
    txn.category_id = last.category_id
    txn.subcategory_id = last.subcategory_id
    await db.flush()
    for row in (txn, *made):
        # The database sets created_at and updated_at; async code can't load them later.
        await db.refresh(row)

    afters = [budget_lifecycle.budget_snapshot(row) for row in (txn, *made)]
    pairs = budget_lifecycle.changed_pairs([before], afters)
    if pairs:
        await budget_lifecycle.reconcile_transaction_change(db, pairs)
    return {
        "status": "split",
        "parts": [*(_part_out(c, False) for c in made), _part_out(txn, True)],
        "bank_amount": total,
    }


def _matches(txn: Transaction, part) -> bool:
    return (
        _money(txn.amount) == _money(part.amount)
        and txn.transaction_date == part.transaction_date
        and txn.category_id == part.category_id
        and txn.subcategory_id == part.subcategory_id
        and bool(txn.budget_excluded) == bool(part.budget_excluded)
    )


async def unsplit_transaction(
    db: AsyncSession, transaction_id: uuid.UUID, parts: list, bank_amount, restore
) -> dict:
    """Undo a split, all or nothing. `parts` are the rows as the split left
    them, the bank's row included; `restore` is the category to put back on
    the bank's row (normally none)."""
    if (restore.category_id is None) != (restore.subcategory_id is None):
        raise SplitRefused("give both category_id and subcategory_id, or neither")
    if restore.subcategory_id is not None:
        await _check_pairs(db, [(restore.category_id, restore.subcategory_id)])

    rows = (
        await db.execute(
            select(Transaction)
            .where(or_(Transaction.id == transaction_id, Transaction.split_parent_id == transaction_id))
            .order_by(Transaction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    bank = next((r for r in rows if r.id == transaction_id), None)
    if bank is None:
        return {"status": "missing", "changed": []}

    by_id = {p.id: p for p in parts}
    changed = [
        r.id for r in rows if r.id not in by_id or not _matches(r, by_id[r.id])
    ]
    changed += [pid for pid in by_id if pid not in {r.id for r in rows}]
    if (
        bank.bank_amount is None
        or _money(bank.bank_amount) != _money(bank_amount)
        or bank.split_parent_id is not None
    ) and bank.id not in changed:
        changed.append(bank.id)
    if changed:
        return {"status": "changed", "changed": changed}

    befores = [budget_lifecycle.budget_snapshot(r) for r in rows]
    for child in rows:
        if child.id != bank.id:
            await db.delete(child)
    bank.amount = _money(bank.bank_amount)
    bank.bank_amount = None
    bank.category_id = restore.category_id
    bank.subcategory_id = restore.subcategory_id
    await db.flush()
    await db.refresh(bank)

    pairs = budget_lifecycle.changed_pairs(befores, [budget_lifecycle.budget_snapshot(bank)])
    if pairs:
        await budget_lifecycle.reconcile_transaction_change(db, pairs)
    return {"status": "unsplit", "changed": []}
