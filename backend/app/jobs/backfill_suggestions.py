"""
Backfill: give a suggestion to transactions that were marked as done without
ever getting one.

Run it from backend/, in this order:

  python -m app.jobs.backfill_suggestions --propose
      Makes the suggestions and saves them to a private file. Changes no
      transaction. Asks Claude about the rows it handles, so it costs money
      and adds to the cost log.

  python -m app.jobs.backfill_suggestions
      DRY RUN, and the default. Makes the whole change in one database
      transaction, reports it, then cancels it.

  python -m app.jobs.backfill_suggestions --apply
      The real thing, from the same file. Saves a copy of what it will touch,
      makes the change, and commits only if everything came out as it did in
      the dry run, to the cent.

A suggestion puts a charge into a budget, so this moves saved balances in months
that are already closed. Every affected month is worked out again once, oldest
first, after all the suggestions are in.

Running --apply twice is safe: the second time nothing is left to change.
Transactions that arrive meanwhile don't get in the way. Ones that got stuck
after the file was made are counted, for another round.
"""

import argparse
import asyncio
import json
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal, engine
from app.models.budget import Budget
from app.models.budget_month import BudgetMonth
from app.models.category import Category
from app.models.saved_balance import SavedBalance, SavedBalanceEvent
from app.models.subcategory import Subcategory
from app.models.transaction import Transaction
from app.services import ai_service, budget_lifecycle, budget_math, suggestions
from app.services.budget_math import ZERO

REPO = Path(__file__).resolve().parents[3]
PRIVATE = Path.home() / "expense-tool-private" / "backfill"

STUCK = and_(
    Transaction.ai_enriched.is_(True),
    Transaction.category_id.is_(None),
    Transaction.ai_suggested_category_id.is_(None),
    Transaction.merchant_name != "Amazon",
)

Month = tuple[int, int]  # (year, month), so that sorting is by date


# ---------------------------------------------------------------------------
# 1. Propose
# ---------------------------------------------------------------------------

async def propose(db: AsyncSession) -> dict:
    """Suggestions for every stuck row, made exactly as a normal run does."""
    rows = (
        await db.execute(
            select(
                Transaction.id,
                Transaction.merchant_name,
                Transaction.raw_description,
                Transaction.amount,
            )
            .where(STUCK)
            .order_by(Transaction.transaction_date, Transaction.id)
        )
    ).all()
    context = await suggestions.load_context(db)
    proposed = []
    for batch in ai_service.batches(rows):
        outcomes, stopped = await suggestions.suggest(
            [
                {
                    "merchant_name": r.merchant_name,
                    "raw_description": r.raw_description,
                    "amount": str(r.amount),
                    # One round is all there is, so a row Claude can't answer
                    # takes the classifier's low score now.
                    "attempts": suggestions.MAX_ATTEMPTS - 1,
                }
                for r in batch
            ],
            context,
        )
        if stopped:
            raise SystemExit(f"Stopped: {stopped}. Nothing was saved.")
        proposed += [
            {"id": str(r.id), "suggestion": o.suggestion, "sure": o.sure}
            for r, o in zip(batch, outcomes)
            if o.suggestion
        ]
        print(f"  {len(proposed)} of {len(rows)} rows have a suggestion")
    return {
        "made_at": datetime.now(timezone.utc).isoformat(),
        "stuck_rows": len(rows),
        "rows": proposed,
    }


# ---------------------------------------------------------------------------
# 2. Make the change, inside the caller's transaction
# ---------------------------------------------------------------------------

@dataclass
class Change:
    """What was changed. `state` is what the real run has to find and produce
    again; the rest is for the report and the saved copy."""

    state: dict
    changed: list[dict] = field(default_factory=list)
    skipped: int = 0
    stuck_elsewhere: Counter = field(default_factory=Counter)
    months: list[dict] = field(default_factory=list)
    balances: list[dict] = field(default_factory=list)
    before: dict = field(default_factory=dict)


async def _balances(db: AsyncSession) -> dict[uuid.UUID, Decimal]:
    result = await db.execute(select(SavedBalance.subcategory_id, SavedBalance.balance))
    return {r.subcategory_id: Decimal(r.balance) for r in result}


async def _applied(db: AsyncSession) -> dict[tuple[uuid.UUID, Month], Decimal]:
    """What each closed month has already done to each saved balance."""
    e = SavedBalanceEvent
    result = await db.execute(
        select(e.subcategory_id, e.year, e.month, func.sum(e.delta).label("delta"))
        .where(e.reason.in_(e.BALANCE_AFFECTING_REASONS), e.month.isnot(None))
        .group_by(e.subcategory_id, e.year, e.month)
    )
    return {(r.subcategory_id, (r.year, r.month)): Decimal(r.delta) for r in result}


async def _spent(db: AsyncSession, months) -> dict[tuple[uuid.UUID, Month], Decimal]:
    spent = {}
    for year, month in months:
        for sub, amount in (
            await budget_math.get_spent_by_subcategory(db, month, year)
        ).items():
            spent[sub, (year, month)] = amount
    return spent


async def make_change(db: AsyncSession, proposal: dict) -> Change:
    """Puts the proposal in and settles the affected months again. Flushes, and
    leaves committing or cancelling to the caller."""
    # Don't queue behind something else and hold everyone up.
    await db.execute(text("SET LOCAL lock_timeout = '10s'"))
    wanted = {uuid.UUID(r["id"]): r for r in proposal["rows"]}
    rows = (
        await db.execute(
            select(Transaction)
            .where(Transaction.id.in_(list(wanted)), STUCK)
            .order_by(Transaction.id)
            .with_for_update()
        )
    ).scalars().all()
    change = Change(state={}, skipped=len(wanted) - len(rows))
    for r in await db.execute(
        select(Transaction.transaction_date).where(STUCK, Transaction.id.notin_(list(wanted)))
    ):
        change.stuck_elsewhere[r.transaction_date.year, r.transaction_date.month] += 1

    month_rows = (
        await db.execute(select(BudgetMonth.year, BudgetMonth.month, BudgetMonth.settled_at))
    ).all()
    closed = {(m.year, m.month) for m in month_rows if m.settled_at is not None}
    all_months = {(m.year, m.month) for m in month_rows}
    caps = {
        (b.subcategory_id, (b.year, b.month)): Decimal(b.amount)
        for b in await db.execute(
            select(Budget.subcategory_id, Budget.year, Budget.month, Budget.amount)
            .where(Budget.subcategory_id.isnot(None))
        )
    }
    balances_before = await _balances(db)
    applied_before = await _applied(db)
    spent_before = await _spent(db, all_months)
    change.before = await _copy(db, [t.id for t in rows])

    snapshots = []
    touched: set[tuple[uuid.UUID, Month]] = set()
    for txn in rows:
        row = wanted[txn.id]
        category, subcategory = suggestions.top_ids(row["suggestion"])
        snapshots.append(budget_lifecycle.budget_snapshot(txn))
        txn.ai_suggested_category_id = category
        txn.ai_suggested_subcategory_id = subcategory
        txn.suggestion = row["suggestion"]
        txn.suggestion_sure = row["sure"]
        snapshots.append(budget_lifecycle.budget_snapshot(txn))
        month = (txn.transaction_date.year, txn.transaction_date.month)
        counts = (subcategory, month) in caps and not txn.budget_excluded
        if counts:
            touched.add((subcategory, month))
        change.changed.append(
            {
                "id": str(txn.id), "month": month, "amount": Decimal(txn.amount),
                "source": row["suggestion"]["source"], "counts": counts,
            }
        )
    await db.flush()
    await budget_lifecycle.reconcile_transaction_change(db, snapshots)
    await db.flush()

    balances_after = await _balances(db)
    applied_after = await _applied(db)
    spent_after = await _spent(db, all_months)
    names = {
        r.id: f"{r.category} > {r.name}"
        for r in await db.execute(
            select(Subcategory.id, Subcategory.name, Category.name.label("category"))
            .join(Category, Subcategory.category_id == Category.id)
        )
    }

    # --- Per subcategory and month ------------------------------------------
    in_budget = sorted(
        touched, key=lambda k: (names[k[0]], k[1])
    )
    for sub, month in in_budget:
        cap, spent = caps[sub, month], spent_after.get((sub, month), ZERO)
        is_closed = month in closed and sub in balances_before
        change.months.append(
            {
                "name": names[sub], "month": month, "closed": is_closed, "cap": cap,
                "spent_before": spent_before.get((sub, month), ZERO), "spent_after": spent,
                # How much of the overage the saved balance couldn't cover
                "shortfall": max(
                    ZERO, applied_after.get((sub, month), ZERO) - (cap - spent)
                ) if is_closed else ZERO,
            }
        )

    # --- Per saved balance ---------------------------------------------------
    first_closed: dict[uuid.UUID, Month] = {}
    for sub, month in in_budget:
        if month in closed and sub in balances_before:
            first_closed[sub] = min(month, first_closed.get(sub, month))

    def closed_in_order(sub: uuid.UUID, spent: dict) -> Decimal:
        """The balance if every month from the first affected one had been
        closed in order, with this spending."""
        again = sorted(m for m in closed if m >= first_closed[sub] and (sub, m) in caps)
        running = balances_before[sub] - sum(
            (applied_before.get((sub, m), ZERO) for m in again), ZERO
        )
        for m in again:
            delta, _ = budget_math.settlement_outcome(
                caps[sub, m], spent.get((sub, m), ZERO), running
            )
            running += delta
        return running

    for sub, balance in sorted(balances_before.items(), key=lambda kv: names[kv[0]]):
        affected = sub in first_closed
        change.balances.append(
            {
                "name": names[sub], "before": balance, "after": balances_after[sub],
                "right_first_time": closed_in_order(sub, spent_after) if affected else balance,
                "affected": affected,
                # The same sum with today's spending should give today's balance.
                "checks_out": not affected or closed_in_order(sub, spent_before) == balance,
            }
        )

    change.state = {
        "rows": {
            str(t.id): [
                str(t.transaction_date), str(t.amount), t.budget_excluded,
                str(t.ai_suggested_category_id), str(t.ai_suggested_subcategory_id),
            ]
            for t in rows
        },
        "caps": {
            f"{sub} {m[0]}-{m[1]:02d}": str(caps[sub, m])
            for sub in first_closed
            for m in sorted(closed) if (sub, m) in caps
        },
        "saved_before": {str(sub): str(balances_before[sub]) for sub in sorted(first_closed)},
        "saved_after": {str(sub): str(balances_after[sub]) for sub in sorted(first_closed)},
    }
    return change


async def _copy(db: AsyncSession, ids: list[uuid.UUID]) -> dict:
    """The affected rows, every saved balance and their whole history."""
    async def table(query) -> list[dict]:
        return [dict(r._mapping) for r in await db.execute(query)]

    t = Transaction.__table__.c
    return {
        "transactions": await table(
            select(
                t.id, t.ai_suggested_category_id, t.ai_suggested_subcategory_id,
                t.suggestion, t.suggestion_sure, t.ai_enriched, t.updated_at,
            ).where(t.id.in_(ids)).order_by(t.id)
        ),
        "saved_balances": await table(select(SavedBalance.__table__)),
        "saved_balance_events": await table(select(SavedBalanceEvent.__table__)),
    }


def differences(dry_run: dict, now: dict) -> list[str]:
    """What no longer matches the dry run, in words."""
    words = {
        "rows": "transactions changed, were filed or are gone",
        "caps": "budget caps changed",
        "saved_before": "saved balances changed",
        "saved_after": "saved balances would come out differently",
    }
    found = []
    for key, what in words.items():
        a, b = dry_run[key], now[key]
        n = sum(a.get(k) != b.get(k) for k in a.keys() | b.keys())
        if n:
            found.append(f"{n} {what}")
    return found


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def report(change: Change) -> None:
    def ym(month: Month) -> str:
        return f"{month[0]}-{month[1]:02d}"

    print("\nPer month         rows  classifier  Claude  added to budgets")
    for month in sorted({r["month"] for r in change.changed}):
        rows = [r for r in change.changed if r["month"] == month]
        source = Counter(r["source"] for r in rows)
        added = sum((r["amount"] for r in rows if r["counts"]), ZERO)
        print(
            f"  {ym(month):<14}{len(rows):>6}{source['model']:>12}{source['claude']:>8}"
            f"{added:>18,.2f}"
        )
    print(f"  {'All':<14}{len(change.changed):>6}")
    if change.skipped:
        print(f"  {change.skipped} rows in the file are no longer stuck and were left alone.")
    if change.stuck_elsewhere:
        print(
            "  Stuck but not in the file, for another round: "
            + ", ".join(f"{ym(m)}: {n}" for m, n in sorted(change.stuck_elsewhere.items()))
        )

    print("\nPer budget and month                         cap   spent before    after  not covered")
    for m in change.months:
        print(
            f"  {m['name'][:30]:<31}{ym(m['month'])}{m['cap']:>9,.0f}{m['spent_before']:>15,.2f}"
            f"{m['spent_after']:>9,.2f}{m['shortfall']:>13,.2f}"
            f"{'' if m['closed'] else '  (open, no saved balance yet)'}"
        )

    print("\nSaved balances                            now      after   if closed right the first time")
    for b in change.balances:
        if b["affected"]:
            print(
                f"  {b['name'][:34]:<35}{b['before']:>10,.2f}{b['after']:>11,.2f}"
                f"{b['right_first_time']:>13,.2f}"
            )
    total = {
        k: sum((b[k] for b in change.balances), ZERO)
        for k in ("before", "after", "right_first_time")
    }
    print(
        f"  {'All of them':<35}{total['before']:>10,.2f}{total['after']:>11,.2f}"
        f"{total['right_first_time']:>13,.2f}"
    )
    affected = [b for b in change.balances if b["affected"]]
    off = [b["name"] for b in affected if not b["checks_out"]]
    print(
        f"  The last column is a comparison, not a plan. The same sum with today's spending\n"
        f"  gives today's balance for {len(affected) - len(off)} of {len(affected)}"
        + (f". Not for: {', '.join(off)}." if off else ".")
    )


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------

def _save(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1, default=str), encoding="utf-8")


def _load(path: Path, missing: str) -> dict:
    if not path.exists():
        raise SystemExit(missing)
    return json.loads(path.read_text(encoding="utf-8"))


async def main(argv: list[str], sessions=AsyncSessionLocal) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.backfill_suggestions")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--propose", action="store_true", help="make the suggestions and save them")
    what.add_argument("--apply", action="store_true", help="make the change for real")
    parser.add_argument("--folder", type=Path, default=PRIVATE, help="private folder to keep it in")
    args = parser.parse_args(argv)
    folder = args.folder.resolve()
    if REPO in (folder, *folder.parents):
        raise SystemExit("--folder has to be outside the repository.")
    proposal_file, dry_run_file = folder / "proposal.json", folder / "dry-run.json"

    if args.propose:
        async with sessions() as db:
            proposal = await propose(db)
        _save(proposal_file, proposal)
        # A dry run of an older proposal says nothing about this one.
        dry_run_file.unlink(missing_ok=True)
        print(
            f"Saved suggestions for {len(proposal['rows'])} of {proposal['stuck_rows']} "
            f"stuck rows in {proposal_file}. No transaction was changed."
        )
        return 0

    proposal = _load(proposal_file, "There is no proposal yet. Run it with --propose first.")
    async with sessions() as db:
        if not args.apply:
            print("DRY RUN. Everything below is cancelled at the end.")
            change = await make_change(db, proposal)
            await db.rollback()
            report(change)
            _save(dry_run_file, {"made_at": proposal["made_at"], "state": change.state})
            print("\nDRY RUN finished. Nothing was changed.")
            return 0

        dry_run = _load(dry_run_file, "There is no dry run of this proposal yet. Run one first.")
        change = await make_change(db, proposal)
        if not change.changed:
            await db.rollback()
            print("Nothing to do: none of the rows in the file is stuck any more.")
            return 0
        changed_since = differences(dry_run["state"], change.state)
        if changed_since:
            await db.rollback()
            print(
                "REFUSED, and nothing was changed. Since the dry run: "
                + "; ".join(changed_since) + ". Do another dry run."
            )
            return 1
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        _save(folder / f"before-{stamp}.json", change.before)
        await db.commit()
        report(change)
        print(f"\nDONE. What was there before is in {folder / f'before-{stamp}.json'}")
        return 0


if __name__ == "__main__":
    # In development the engine prints every statement with its values.
    engine.echo = False
    sys.exit(asyncio.run(main(sys.argv[1:])))
