"""
Category suggestions with scores: who makes them, what is stored, and what
counts as sure.

What is stored in transactions.suggestion:

    {"source": "model",
     "categories": [{"id": "<uuid>", "p": 0.6412,
                     "subs": [{"id": "<uuid>", "p": 0.7105}]}]}

  - source is "model" (the tracker's own classifier), "claude", or "rule"
    (a merchant rule: services/merchant_rules.py documents its extra keys).
    A rule row is always sure, whatever SURE_THRESHOLD says; enrichment and
    the rule endpoints set that, not this module.
  - Entries are best first. The first category and its first subcategory always
    equal ai_suggested_category_id / ai_suggested_subcategory_id, which budgets
    read.
  - A category's p is the chance it is right. A subcategory's p is the chance
    it is right if the category is.
  - p can be null: suggested, but there is nothing to score it against. Show the
    name alone, after scored entries. It is never sure.
  - "model" rows hold every active category the classifier knows. "claude" rows
    hold up to three, with up to three subcategories each.

An empty suggestion (older rows, CSV imports) means: use the ai_suggested_* ids,
name only, not sure.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.category import Category
from app.models.transaction import Transaction
from app.services import ai_service
from app.services.ai_service import Codes
from app.services.ai_usage import Ledger
from app.services.claude_client import ClaudeStopped
from app.services.ml import categorize

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The two decisions the accuracy test makes (jobs/backtest_suggestions.py).
# It prints the values to put here. Nothing else has to change.
# ---------------------------------------------------------------------------

# Which rows Claude's answer is used for:
#   "all"              every row
#   "below_threshold"  rows whose best category the classifier scores under
#                      categorize.CATEGORY_CONFIDENCE_THRESHOLD
#   "fallback_only"    only when there is too little history to train on
#
# Set by the accuracy test of 2026-12-29: on 550 filed rows Claude got
# category and subcategory right on 356 (64.7%) and the classifier on 318
# (57.8%), and in August 85 to 68 of 140.
CLAUDE_HANDLES = "all"

# A row is sure when Claude and the classifier pick the same category and
# subcategory and the classifier's score is at least this. None: nothing is
# sure, and Claude is only asked about the rows it handles.
#
# None after the same test: in July 118 rows would have been sure and 97 of
# them (82.2%) were right, under the 90% the rule asks of each month.
SURE_THRESHOLD: float | None = None

# ---------------------------------------------------------------------------

MAX_ATTEMPTS = 3


def is_amazon(raw_description: str | None) -> bool:
    upper = (raw_description or "").upper()
    return "AMAZON" in upper or "AMZN" in upper


def top_ids(suggestion: dict) -> tuple[uuid.UUID, uuid.UUID | None]:
    """The pick that goes in ai_suggested_category_id / _subcategory_id."""
    best = suggestion["categories"][0]
    return (
        uuid.UUID(best["id"]),
        uuid.UUID(best["subs"][0]["id"]) if best["subs"] else None,
    )


def score_of(suggestion: dict) -> float | None:
    """Category score x subcategory score of the top pick. None if either is
    missing."""
    best = suggestion["categories"][0]
    if best["p"] is None or not best["subs"] or best["subs"][0]["p"] is None:
        return None
    return best["p"] * best["subs"][0]["p"]


def claude_handles(model: dict | None) -> bool:
    """Is this row Claude's to settle, given what the classifier said?"""
    if model is None or CLAUDE_HANDLES == "all":
        return True
    return (
        CLAUDE_HANDLES == "below_threshold"
        and model["categories"][0]["p"] < categorize.CATEGORY_CONFIDENCE_THRESHOLD
    )


def is_sure(model: dict | None, claude: dict | None, threshold: float | None) -> bool:
    """Claude's own score never makes a row sure, only its agreement does."""
    if threshold is None or model is None or claude is None:
        return False
    score = score_of(model)
    return score is not None and score >= threshold and top_ids(model) == top_ids(claude)


# ---------------------------------------------------------------------------
# What the household has already filed
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Filed:
    """One confirmed transaction."""

    merchant_name: str
    raw_description: str
    amount: str
    category_id: str
    subcategory_id: str | None
    suggested_category_id: str | None


def training_rows(filed: list[Filed], known_category_ids: set[str]) -> list[dict]:
    """Rows for the classifier. One where the household overruled the
    suggestion counts three times, unless the suggestion named a category that
    no longer exists: that was never a choice between the two."""
    return [
        {
            "merchant_name": f.merchant_name,
            "raw_description": f.raw_description,
            "amount": f.amount,
            "category_id": f.category_id,
            "subcategory_id": f.subcategory_id,
            "weight": (
                3.0
                if f.suggested_category_id in known_category_ids
                and f.suggested_category_id != f.category_id
                else 1.0
            ),
        }
        for f in filed
    ]


def filing_history(filed: list[Filed], categories: list[dict]) -> str:
    """Every merchant filed before and how, in the codes the prompt uses."""
    codes = Codes(categories).of_id
    names: dict[str, str] = {}
    counts: dict[str, dict[str, int]] = {}
    for f in filed:
        code = codes.get(f.subcategory_id or f.category_id)
        key = f.merchant_name.strip().lower()
        if code is None or not key:
            continue
        names.setdefault(key, " ".join(f.merchant_name.split()).replace("|", "/"))
        by_code = counts.setdefault(key, {})
        by_code[code] = by_code.get(code, 0) + 1
    lines = []
    for key in sorted(counts):
        ways = sorted(counts[key].items(), key=lambda kv: (-kv[1], kv[0]))
        lines.append(f"{names[key]} | " + ", ".join(f"{c} x{n}" for c, n in ways))
    return "\n".join(lines)


async def load_categories(db: AsyncSession) -> list[dict]:
    """Active categories and subcategories, in one fixed order."""
    result = await db.execute(
        select(Category)
        .options(selectinload(Category.subcategories))
        .where(Category.is_active.is_(True))
    )
    return [
        {
            "id": str(c.id),
            "name": c.name,
            "subcategories": [
                {"id": str(s.id), "name": s.name}
                for s in sorted(c.subcategories, key=lambda s: (s.name, str(s.id)))
                if s.is_active
            ],
        }
        for c in sorted(result.scalars(), key=lambda c: (c.name, str(c.id)))
    ]


async def load_filed(db: AsyncSession) -> list[Filed]:
    """Confirmed transactions, newest first. Amazon rows are left out: they go
    through their own flow, and one name covers everything bought there."""
    result = await db.execute(
        select(
            Transaction.merchant_name,
            Transaction.raw_description,
            Transaction.amount,
            Transaction.category_id,
            Transaction.subcategory_id,
            Transaction.ai_suggested_category_id,
        )
        .where(Transaction.category_id.isnot(None))
        .order_by(Transaction.transaction_date.desc(), Transaction.id)
    )
    return [
        Filed(
            merchant_name=r.merchant_name or "",
            raw_description=r.raw_description or "",
            amount=str(r.amount),
            category_id=str(r.category_id),
            subcategory_id=str(r.subcategory_id) if r.subcategory_id else None,
            suggested_category_id=(
                str(r.ai_suggested_category_id) if r.ai_suggested_category_id else None
            ),
        )
        for r in result
        if r.merchant_name != "Amazon" and not is_amazon(r.raw_description)
    ]


# ---------------------------------------------------------------------------
# The classifier, kept in memory
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Context:
    """Everything needed to suggest a category, loaded once per run."""

    categories: list[dict]
    history: str
    model: categorize.Model | None


_Fingerprint = tuple[int, datetime | None, frozenset[str]]
_trained: tuple[_Fingerprint, categorize.Model | None] | None = None
_train_lock = asyncio.Lock()


async def load_context(db: AsyncSession) -> Context:
    """Trains the classifier if any confirmed row has changed since last time.
    It lives in memory only, because Render's free disk is wiped on restart."""
    global _trained
    categories = await load_categories(db)
    filed = await load_filed(db)
    known = {c["id"] for c in categories}
    count, newest = (
        await db.execute(
            select(func.count(), func.max(Transaction.updated_at)).where(
                Transaction.category_id.isnot(None)
            )
        )
    ).one()
    fingerprint = (count, newest, frozenset(known))
    async with _train_lock:  # two imports at once would train twice, side by side
        if _trained is None or _trained[0] != fingerprint:
            model = await asyncio.to_thread(
                categorize.train_in_memory, training_rows(filed, known)
            )
            _trained = (fingerprint, model)
        model = _trained[1]
    return Context(categories, filing_history(filed, categories), model)


# ---------------------------------------------------------------------------
# Suggesting
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Outcome:
    """What to do with one row. No suggestion means it stays waiting."""

    suggestion: dict | None = None
    sure: bool = False
    # Claude was asked about this row and gave nothing usable for it.
    failed: bool = False


async def suggest(
    rows: list[dict],
    context: Context,
    *,
    stopped: ClaudeStopped | None = None,
    ledger: Ledger | None = None,
) -> tuple[list[Outcome], ClaudeStopped | None]:
    """One outcome per row, and why Claude can't be asked if it can't.

    Each row: {"merchant_name", "raw_description", "amount"} and "attempts", how
    often it has failed before. Pass `stopped` from an earlier batch to keep
    from asking again. Rows that aren't Claude's to settle are settled anyway.
    """
    by_model: list[dict | None] = (
        await asyncio.to_thread(context.model.score, rows, context.categories)
        if context.model else [None] * len(rows)
    )
    asked = [
        i for i, model in enumerate(by_model)
        if claude_handles(model) or SURE_THRESHOLD is not None
    ]
    by_claude: dict[int, dict] = {}
    if asked and stopped is None:
        try:
            answers = await ai_service.suggest_categories(
                [rows[i] for i in asked],
                context.categories,
                history=context.history,
                ledger=ledger,
            )
            by_claude = {asked[n]: answer for n, answer in answers.items()}
        except ClaudeStopped as exc:
            stopped = exc

    outcomes = []
    for i, model in enumerate(by_model):
        claude = by_claude.get(i)
        if not claude_handles(model):
            outcomes.append(Outcome(model, sure=is_sure(model, claude, SURE_THRESHOLD)))
        elif claude:
            outcomes.append(Outcome(claude, sure=is_sure(model, claude, SURE_THRESHOLD)))
        elif stopped:
            outcomes.append(Outcome())
        elif rows[i].get("attempts", 0) + 1 >= MAX_ATTEMPTS:
            # Out of tries: the classifier's low score is better than nothing.
            # With no classifier there is nothing, and the row stays as it is.
            outcomes.append(Outcome(model, failed=True))
        else:
            outcomes.append(Outcome(failed=True))
    return outcomes, stopped
