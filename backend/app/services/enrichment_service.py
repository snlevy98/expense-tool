"""
Background AI enrichment: readable merchant names and category suggestions.

A run works through every transaction that is waiting, whoever asked for it. It
is started after a bank sync, after a CSV import, and by the Auto-categorize
button (POST /api/transactions/enrich-pending). Asking while one is running
makes it go round again, so nothing that arrives meanwhile is missed.

A row is done (ai_enriched) only once it has a suggestion or someone filed it.
Anything else leaves it waiting, with the reason and time on the row, where
GET /api/transactions/enrich-status can show them after a restart.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.models.transaction import Transaction
from app.services import (
    ai_service,
    ai_usage,
    budget_lifecycle,
    budget_service,
    merchant_rules,
    suggestions,
)
from app.services.claude_client import ClaudeStopped, settings_problem
from app.services.suggestions import MAX_ATTEMPTS, Context, Outcome

logger = logging.getLogger(__name__)

NO_ANSWER = "Claude gave no usable answer for this transaction"

# One run at a time. A second request sets _again instead of running.
_enrichment_lock = asyncio.Lock()
_again = False

# Progress counters — updated during a run, reset when a new run starts.
_enrichment_total: int = 0
_enrichment_processed: int = 0

# Not finished, and not handled by the Amazon flow, which names its rows "Amazon".
_UNFINISHED = and_(
    Transaction.ai_enriched.is_(False),
    Transaction.category_id.is_(None),
    Transaction.merchant_name != "Amazon",
)
WAITING = and_(_UNFINISHED, Transaction.enrich_attempts < MAX_ATTEMPTS)
GIVEN_UP = and_(_UNFINISHED, Transaction.enrich_attempts >= MAX_ATTEMPTS)


def is_enrichment_running() -> bool:
    """Return True if a background enrichment task is currently active."""
    return _enrichment_lock.locked()


async def get_enrichment_status(db: AsyncSession) -> dict:
    """Progress of the current run, what is left, and why."""
    waiting, given_up = (
        await db.execute(
            select(
                func.count().filter(WAITING), func.count().filter(GIVEN_UP)
            ).select_from(Transaction)
        )
    ).one()
    last = (
        await db.execute(
            select(Transaction.enrich_error, Transaction.enrich_error_at)
            .where(_UNFINISHED, Transaction.enrich_error.isnot(None))
            .order_by(Transaction.enrich_error_at.desc())
            .limit(1)
        )
    ).first()
    cap = ai_usage.monthly_cap()
    return {
        "running": _enrichment_lock.locked(),
        "processed": _enrichment_processed,
        "total": _enrichment_total,
        "waiting": waiting,
        "given_up": given_up,
        "last_error": last.enrich_error if last else None,
        "last_error_at": last.enrich_error_at if last else None,
        "settings_problem": settings_problem(),
        "month_spend_usd": float(await ai_usage.month_spend()),
        "monthly_cap_usd": None if cap is None else float(cap),
    }


async def retry_waiting(db: AsyncSession) -> int:
    """Give rows that ran out of attempts a fresh start. Returns how many rows
    are now waiting. The caller commits."""
    await db.execute(
        update(Transaction).where(GIVEN_UP).values(enrich_attempts=0)
        .execution_options(synchronize_session=False)
    )
    return await db.scalar(select(func.count()).select_from(Transaction).where(WAITING))


async def run_background_enrichment() -> None:
    """Fire-and-forget: opens its own sessions and never raises. Commit new
    rows before calling this, or the run won't see them."""
    global _again, _enrichment_total, _enrichment_processed
    if _enrichment_lock.locked():
        _again = True
        return
    async with _enrichment_lock:
        _enrichment_total = _enrichment_processed = 0
        while True:
            _again = False
            try:
                await _work_through_waiting()
            except Exception as exc:
                logger.exception("Background enrichment failed")
                await _note_error(exc)
            if not _again:
                return


# ---------------------------------------------------------------------------
# One pass over everything waiting
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Row:
    """A waiting transaction as it was when the run read it."""

    id: uuid.UUID
    merchant_name: str
    raw_description: str
    amount: str
    attempts: int


async def _work_through_waiting() -> None:
    global _enrichment_total, _enrichment_processed
    async with AsyncSessionLocal() as db:
        await _finish_rows_that_need_no_ai(db)
        await db.commit()
        rows = [
            _Row(r.id, r.merchant_name, r.raw_description, str(r.amount), r.enrich_attempts)
            for r in await db.execute(
                select(
                    Transaction.id,
                    Transaction.merchant_name,
                    Transaction.raw_description,
                    Transaction.amount,
                    Transaction.enrich_attempts,
                )
                .where(WAITING)
                .order_by(Transaction.transaction_date.desc(), Transaction.id)
            )
        ]
        if not rows:
            return
        context = await suggestions.load_context(db)
    if not context.categories:
        logger.warning("There are no active categories to suggest from")
        return

    _enrichment_total = _enrichment_processed + len(rows)
    logger.info("Background enrichment starting for %d transactions", len(rows))
    stopped: ClaudeStopped | None = None
    settled = 0
    for batch in ai_service.batches(rows):
        try:
            done, stopped = await _enrich_batch(batch, context, stopped)
            settled += done
        except Exception as exc:
            # This batch stays waiting. Don't let it hold up the others.
            logger.exception("An enrichment batch failed")
            await _note_error(exc, [r.id for r in batch])
        _enrichment_processed += len(batch)
    if stopped:
        logger.warning(
            "Background enrichment stopped asking Claude: %s. %d of %d rows settled, "
            "the rest stay waiting.", stopped.text, settled, len(rows),
        )
    else:
        logger.info("Background enrichment complete: %d of %d rows settled", settled, len(rows))


async def _finish_rows_that_need_no_ai(db: AsyncSession) -> None:
    """Amazon charges get their name and wait for their own flow. Rows someone
    filed before a suggestion arrived are simply done."""
    # updated_at is when someone last changed the row, so it stays as it is.
    done = {"ai_enriched": True, "enrich_error": None, "enrich_error_at": None,
            "updated_at": Transaction.updated_at}
    raw = func.upper(Transaction.raw_description)
    await db.execute(
        update(Transaction)
        .where(
            Transaction.ai_enriched.is_(False),
            Transaction.category_id.is_(None),
            or_(raw.contains("AMAZON"), raw.contains("AMZN")),
            # Not the pieces of an order that was already split into its items.
            Transaction.split_parent_id.is_(None),
            Transaction.bank_amount.is_(None),
            Transaction.import_source != "amazon_itemization",
        )
        .values(merchant_name="Amazon", **done)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(Transaction)
        .where(
            Transaction.ai_enriched.is_(False),
            Transaction.category_id.isnot(None),
            Transaction.merchant_name != "Amazon",
        )
        .values(**done)
        .execution_options(synchronize_session=False)
    )


async def _enrich_batch(
    rows: list[_Row], context: Context, stopped: ClaudeStopped | None
) -> tuple[int, ClaudeStopped | None]:
    """Returns how many rows were settled, and why Claude can't be asked."""
    names: dict[int, str] = {}
    if stopped is None:
        try:
            names = await ai_service.clean_merchant_names(
                [
                    {"raw_description": r.raw_description, "merchant_name": r.merchant_name}
                    for r in rows
                ]
            )
        except ClaudeStopped as exc:
            stopped = exc
    outcomes, stopped = await suggestions.suggest(
        [
            {
                "merchant_name": names.get(i, r.merchant_name),
                "raw_description": r.raw_description,
                "amount": r.amount,
                "attempts": r.attempts,
            }
            for i, r in enumerate(rows)
        ],
        context,
        stopped=stopped,
    )
    async with AsyncSessionLocal() as db:
        settled = await _save(db, rows, names, outcomes, stopped)
        await db.commit()
    return settled, stopped


async def _save(
    db: AsyncSession,
    rows: list[_Row],
    names: dict[int, str],
    outcomes: list[Outcome],
    stopped: ClaudeStopped | None,
) -> int:
    """Asking took a while, so look at each row again, under a lock, and leave
    alone anything someone has dealt with since."""
    result = await db.execute(
        select(Transaction)
        .where(Transaction.id.in_([r.id for r in rows]))
        .order_by(Transaction.id)
        .with_for_update()
    )
    current = {t.id: t for t in result.scalars()}
    # Read now, not when the run started: a rule deleted meanwhile must not apply.
    rules = await merchant_rules.active_rules_by_key(db)
    settled: list[Transaction] = []
    snapshots: list[dict] = []
    for i, (row, outcome) in enumerate(zip(rows, outcomes)):
        txn = current.get(row.id)
        if txn is None or txn.ai_enriched:
            continue
        if txn.category_id is not None:
            txn.ai_enriched = True
            txn.enrich_error = txn.enrich_error_at = None
            continue
        # The cleaned name, unless someone renamed the row while Claude was asked.
        name = names[i] if i in names and txn.merchant_name == row.merchant_name else txn.merchant_name
        # A merchant rule makes the row sure, whatever Claude said or whether it
        # answered at all. It never files it: category_id stays empty.
        rule = rules.get(merchant_rules.merchant_key(name))
        if outcome.failed and rule is None:
            txn.enrich_attempts += 1
        if outcome.suggestion is None and rule is None:
            txn.enrich_error = (
                NO_ANSWER if outcome.failed else stopped.text[:200] if stopped else None
            )
            txn.enrich_error_at = func.now() if txn.enrich_error else None
            continue

        before = budget_lifecycle.budget_snapshot(txn)
        if rule is not None:
            merchant_rules.put_rule(
                txn,
                rule,
                under=outcome.suggestion,
                under_sure=outcome.sure,
                under_ids=dict(
                    zip(
                        ("category_id", "subcategory_id"),
                        (
                            None if v is None else str(v)
                            for v in suggestions.top_ids(outcome.suggestion)
                        ),
                    )
                )
                if outcome.suggestion
                else {"category_id": None, "subcategory_id": None},
            )
        else:
            txn.ai_suggested_category_id, txn.ai_suggested_subcategory_id = (
                suggestions.top_ids(outcome.suggestion)
            )
            txn.suggestion = outcome.suggestion
            txn.suggestion_sure = outcome.sure
        txn.merchant_name = name
        txn.ai_enriched = True
        txn.enrich_error = txn.enrich_error_at = None
        settled.append(txn)
        snapshots += [before, budget_lifecycle.budget_snapshot(txn)]

    # These sessions don't flush by themselves, and the recompute below reads
    # what was spent from the database.
    await db.flush()
    # Setting an AI suggestion moves unreviewed spend into a budget (effective
    # categorization), so settled months need reconciling like any other
    # budget-relevant mutation (FR-4.4).
    await budget_lifecycle.reconcile_transaction_change(db, snapshots)
    # Re-apply exclusion rules now that merchant names are normalized, so
    # merchant-match rules catch the late-normalized names (FR-4.3).
    await budget_service.apply_exclusion_rules(db, settled)
    return len(settled)


async def _note_error(exc: Exception, ids: list[uuid.UUID] | None = None) -> None:
    """Put an unexpected failure on the rows it left waiting. Only the kind of
    error: its message can hold transaction text."""
    if ids is None:
        which = WAITING
    else:
        which = and_(_UNFINISHED, Transaction.id.in_(ids))
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(Transaction)
                .where(which)
                .values(
                    enrich_error=f"Enrichment failed ({type(exc).__name__})"[:200],
                    enrich_error_at=func.now(),
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
    except Exception:
        logger.exception("Could not record the enrichment failure")
