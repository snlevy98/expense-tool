"""
The accuracy test: the classifier and Claude on transactions that were already
filed, each seeing only what had been filed before that import.

Run it from backend/. READER_ENV is a file holding EXPENSE_DATABASE_URL, the
read-only login (Sage's .env).

  python -m app.jobs.backtest_suggestions --env READER_ENV
      Free. Scores the classifier and says what the paid run would send.

  python -m app.jobs.backtest_suggestions --env READER_ENV --ask-claude
      Paid. Asks Claude about the same rows, applies the rules below and prints
      the two values to put in services/suggestions.py.

It reads the hosted database as assistant_ro and writes nothing there. The
answers and the cost of every call go to a private folder outside the repo,
because the tracker's own cost log may not exist yet. They hold ids, picks and
numbers, no names. If a run is interrupted, the same command carries on where it
stopped, and what was already spent still counts towards the limit.

------------------------------------------------------------------------------
THE RULES WERE FIXED BEFORE ANY RESULT WAS SEEN (2026-12-18). Don't adjust them
to fit one. "Right" means category and subcategory.

Who goes first:
  1. Claude handles every row if it is right at least 5 points more often than
     the classifier over all the rows, and is also ahead in August.
  2. Otherwise Claude handles only rows the classifier scores under 0.40, if it
     gets the category right at least 5 points more often on those rows.
  3. Otherwise the classifier handles every row, and Claude steps in only when
     there is too little history to train on.

What counts as sure:
  - Claude and the classifier pick the same category and subcategory, and the
    classifier's score (category x subcategory) is at least a threshold.
  - The threshold is the lowest of 0, 0.1 ... 0.9 that was 95% right on earlier
    months. June picks it for July; June and July pick it for August.
  - It passes only if, over July and August together, at least 60 rows are
    marked sure, at least 95% of them are right, and neither month is under 90%.
  - If it fails, nothing is sure.
------------------------------------------------------------------------------
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    # backend/.env holds the tracker's own login, which can write. This job has
    # no business with it, so take it away before anything can read it.
    os.environ["DATABASE_URL"] = "postgresql+asyncpg://unused@127.0.0.1:1/unused"

from dotenv import dotenv_values
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.transaction import Transaction
from app.services import ai_service, suggestions
from app.services.ai_usage import Tokens
from app.services.claude_client import ClaudeStopped
from app.services.ml import categorize
from app.services.suggestions import Filed

REPO = Path(__file__).resolve().parents[3]
PRIVATE = Path.home() / "expense-tool-private" / "accuracy-test"

# Import days (Chicago time) of the rows under test. August came in two imports,
# and the second could learn from the first.
FOLDS = [
    ("June", date(2026, 6, 12), date(2026, 7, 1)),
    ("July", date(2026, 7, 20), date(2026, 8, 1)),
    ("August", date(2026, 8, 11), date(2026, 8, 12)),
    ("August", date(2026, 8, 17), date(2026, 8, 18)),
]
EXPECTED = {"June": 198, "July": 212, "August": 140}
MONTHS = list(EXPECTED)

STOP_AT = Decimal("0.50")
# More than any one call can cost (16,000 tokens out is $0.008), kept in hand so
# the total can't pass STOP_AT.
ONE_CALL = Decimal("0.01")

THRESHOLDS = [i / 10 for i in range(10)]


@dataclass(frozen=True)
class Row:
    id: str
    created_at: datetime
    updated_at: datetime
    filed: Filed


@dataclass(frozen=True)
class Answer:
    """One row under test: what it was filed as, and both suggestions."""

    id: str
    month: str
    filed_as: tuple[str, str | None]
    model: dict | None
    claude: dict | None


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------

def _pick(suggestion: dict | None) -> tuple[str | None, str | None]:
    if suggestion is None:
        return None, None
    category, subcategory = suggestions.top_ids(suggestion)
    return str(category), str(subcategory) if subcategory else None


def right(suggestion: dict | None, answer: Answer) -> bool:
    return suggestion is not None and _pick(suggestion) == answer.filed_as


def right_category(suggestion: dict | None, answer: Answer) -> bool:
    return suggestion is not None and _pick(suggestion)[0] == answer.filed_as[0]


def _ahead_by_5_points(claude: int, model: int, rows: int) -> bool:
    # In whole rows, so 27.5 of 550 isn't decided by how 0.05 is stored.
    return rows > 0 and (claude - model) * 100 >= 5 * rows


def who_goes_first(answers: list[Answer]) -> str:
    """The value for suggestions.CLAUDE_HANDLES."""
    claude = sum(right(a.claude, a) for a in answers)
    model = sum(right(a.model, a) for a in answers)
    august = [a for a in answers if a.month == "August"]
    ahead_in_august = sum(right(a.claude, a) for a in august) > sum(
        right(a.model, a) for a in august
    )
    if _ahead_by_5_points(claude, model, len(answers)) and ahead_in_august:
        return "all"
    low = low_scored(answers)
    if _ahead_by_5_points(
        sum(right_category(a.claude, a) for a in low),
        sum(right_category(a.model, a) for a in low),
        len(low),
    ):
        return "below_threshold"
    return "fallback_only"


def low_scored(answers: list[Answer]) -> list[Answer]:
    return [
        a for a in answers
        if a.model is None
        or a.model["categories"][0]["p"] < categorize.CATEGORY_CONFIDENCE_THRESHOLD
    ]


def marked_sure(answers: list[Answer], threshold: float | None) -> list[Answer]:
    return [a for a in answers if suggestions.is_sure(a.model, a.claude, threshold)]


def pick_threshold(answers: list[Answer]) -> float | None:
    """The lowest threshold that was at least 95% right, or None."""
    for threshold in THRESHOLDS:
        sure = marked_sure(answers, threshold)
        if sure and sum(right(a.claude, a) for a in sure) * 100 >= 95 * len(sure):
            return threshold
    return None


@dataclass(frozen=True)
class SureResult:
    passed: bool
    # (month, threshold picked on earlier months, marked sure, of those right)
    months: list[tuple[str, float | None, int, int]]
    # For suggestions.SURE_THRESHOLD, picked the same way on all three months.
    threshold: float | None


def what_is_sure(answers: list[Answer]) -> SureResult:
    months = []
    for i, month in enumerate(MONTHS[1:], 1):
        threshold = pick_threshold([a for a in answers if a.month in MONTHS[:i]])
        sure = marked_sure([a for a in answers if a.month == month], threshold)
        months.append((month, threshold, len(sure), sum(right(a.claude, a) for a in sure)))
    total = sum(n for _, _, n, _ in months)
    ok = sum(k for _, _, _, k in months)
    passed = (
        total >= 60
        and ok * 100 >= 95 * total
        # A month with nothing marked has no percentage, so it can't be said to
        # be over 90% either.
        and all(n > 0 and k * 100 >= 90 * n for _, _, n, k in months)
    )
    threshold = pick_threshold(answers) if passed else None
    return SureResult(passed and threshold is not None, months, threshold)


# ---------------------------------------------------------------------------
# Reading, as assistant_ro and nothing else
# ---------------------------------------------------------------------------

async def read(url: str, *, role: str = "assistant_ro") -> tuple[list[dict], list[Row]]:
    """(categories, confirmed non-Amazon rows)."""
    engine = create_async_engine(
        url, poolclass=NullPool, execution_options={"postgresql_readonly": True}
    )
    try:
        async with AsyncSession(engine) as db:
            user, read_only = (
                await db.execute(
                    text("SELECT current_user, current_setting('transaction_read_only')")
                )
            ).one()
            if user != role or read_only != "on":
                raise SystemExit(f"This has to be the read-only login {role}. Stopping.")
            categories = await suggestions.load_categories(db)
            result = await db.execute(
                select(
                    Transaction.id,
                    Transaction.created_at,
                    Transaction.updated_at,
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
            rows = [
                Row(
                    id=str(r.id),
                    created_at=r.created_at,
                    updated_at=r.updated_at,
                    filed=Filed(
                        merchant_name=r.merchant_name,
                        raw_description=r.raw_description,
                        amount=str(r.amount),
                        category_id=str(r.category_id),
                        subcategory_id=str(r.subcategory_id) if r.subcategory_id else None,
                        suggested_category_id=(
                            str(r.ai_suggested_category_id)
                            if r.ai_suggested_category_id else None
                        ),
                    ),
                )
                for r in result
                if r.merchant_name != "Amazon" and not suggestions.is_amazon(r.raw_description)
            ]
            return categories, rows
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------

def folds(rows: list[Row]) -> Iterable[tuple[str, list[Row], list[Filed]]]:
    """(month, rows under test, what was already filed when they arrived)."""
    chicago = ZoneInfo("America/Chicago")
    for month, start, end in FOLDS:
        tested = [
            r for r in rows if start <= r.created_at.astimezone(chicago).date() < end
        ]
        if not tested:
            continue
        arrived = min(r.created_at for r in tested)
        # updated_at too: a row filed or corrected later wasn't known yet.
        earlier = [
            r.filed for r in rows if r.created_at < arrived and r.updated_at < arrived
        ]
        yield month, tested, earlier


def _as_row(row: Row) -> dict:
    return {
        "merchant_name": row.filed.merchant_name,
        "raw_description": row.filed.raw_description,
        "amount": row.filed.amount,
    }


class FileLedger:
    """What this test has spent, over every run of it."""

    def __init__(self, path: Path, stop_at: Decimal) -> None:
        self._path = path
        self._stop_at = stop_at
        self.calls = _read_lines(path)

    def cap(self) -> Decimal:
        return self._stop_at - ONE_CALL

    async def spent(self) -> Decimal:
        return self.total()

    def total(self) -> Decimal:
        return sum((Decimal(c["cost_usd"]) for c in self.calls), Decimal(0))

    async def record(self, *, feature, model, tokens: Tokens, cost, request_id, outcome) -> None:
        call = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "feature": "accuracy_test",
            "model": model,
            "input_tokens": tokens.input,
            "output_tokens": tokens.output,
            "cache_write_tokens": tokens.cache_write,
            "cache_read_tokens": tokens.cache_read,
            "cost_usd": str(cost),
            "request_id": request_id,
            "outcome": outcome,
        }
        _append_line(self._path, call)
        self.calls.append(call)


def _read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _append_line(path: Path, value: dict) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(value) + "\n")


async def run(
    categories: list[dict],
    rows: list[Row],
    *,
    ask_claude: bool,
    out: Path,
    stop_at: Decimal = STOP_AT,
) -> tuple[list[Answer], int, ClaudeStopped | None]:
    """(answers, characters the prompts hold, why it stopped early)."""
    known = {c["id"] for c in categories}
    answered: dict[str, dict | None] = {}
    ledger = None
    if ask_claude:
        out.mkdir(parents=True, exist_ok=True)
        ledger = FileLedger(out / "usage.jsonl", stop_at)
        answered = {a["id"]: a["claude"] for a in _read_lines(out / "answers.jsonl")}

    answers: list[Answer] = []
    characters = 0
    for month, tested, earlier in folds(rows):
        model = categorize.train_in_memory(suggestions.training_rows(earlier, known))
        scored = (
            model.score([_as_row(r) for r in tested], categories)
            if model else [None] * len(tested)
        )
        history = suggestions.filing_history(earlier, categories)
        for batch in ai_service.batches([r for r in tested if r.id not in answered]):
            characters += len(history) + sum(
                len(v) for r in batch for v in _as_row(r).values()
            )
            if not ask_claude:
                continue
            try:
                found = await ai_service.suggest_categories(
                    [_as_row(r) for r in batch], categories, history=history, ledger=ledger
                )
            except ClaudeStopped as exc:
                return answers, characters, exc
            for i, row in enumerate(batch):
                answered[row.id] = found.get(i)
                _append_line(out / "answers.jsonl", {"id": row.id, "claude": found.get(i)})
            print(f"  {month}: {len(answered)} rows answered, ${ledger.total():.4f} spent")
        answers += [
            Answer(
                id=r.id,
                month=month,
                filed_as=(r.filed.category_id, r.filed.subcategory_id),
                model=scored[i],
                claude=answered.get(r.id),
            )
            for i, r in enumerate(tested)
        ]
    return answers, characters, None


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _percent(part: int, whole: int) -> str:
    return f"{part}/{whole} ({part / whole:.1%})" if whole else "0/0"


def report_accuracy(name: str, which, answers: list[Answer]) -> None:
    print(f"\n{name}")
    for label, group in [("All", answers)] + [
        (m, [a for a in answers if a.month == m]) for m in MONTHS
    ]:
        n = len(group)
        print(
            f"  {label:<7} category {_percent(sum(right_category(which(a), a) for a in group), n)}"
            f", category and subcategory {_percent(sum(right(which(a), a) for a in group), n)}"
        )
    no_sub = sum(a.filed_as[1] is None for a in answers)
    if no_sub:
        print(f"  ({no_sub} rows were filed without a subcategory, so a suggested one counts as wrong)")


def report_percentages(answers: list[Answer]) -> None:
    """How far Claude's own scores are from how often it is right."""
    print("\nClaude's category score against reality (no-score rows left out)")
    scored = [
        (a.claude["categories"][0]["p"], right_category(a.claude, a))
        for a in answers
        if a.claude and a.claude["categories"][0]["p"] is not None
    ]
    gap = 0.0
    for low in range(0, 100, 10):
        group = [(p, ok) for p, ok in scored if min(int(p * 100), 99) // 10 * 10 == low]
        if group:
            said = sum(p for p, _ in group) / len(group)
            was = sum(ok for _, ok in group) / len(group)
            gap += abs(said - was) * len(group)
            print(f"  {low:>2}-{low + 10}%: {len(group)} rows, said {said:.0%}, was right {was:.0%}")
    if scored:
        print(f"  Average gap: {gap / len(scored) * 100:.0f} points")


def report_decisions(answers: list[Answer]) -> None:
    low = low_scored(answers)
    print(f"\nRows the classifier scores under {categorize.CATEGORY_CONFIDENCE_THRESHOLD}")
    print(f"  Claude's category right {_percent(sum(right_category(a.claude, a) for a in low), len(low))}")
    print(f"  Classifier's            {_percent(sum(right_category(a.model, a) for a in low), len(low))}")
    sure = what_is_sure(answers)
    print("\nSure")
    for month, threshold, n, k in sure.months:
        print(f"  {month}: threshold {threshold}, {_percent(k, n)} right")
    print(f"  Rule {'PASSED' if sure.passed else 'failed: nothing is sure'}")
    print("\nPut these in app/services/suggestions.py:")
    print(f'  CLAUDE_HANDLES = "{who_goes_first(answers)}"')
    print(f"  SURE_THRESHOLD = {sure.threshold}")


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.backtest_suggestions")
    parser.add_argument("--env", required=True, type=Path, help="file holding EXPENSE_DATABASE_URL")
    parser.add_argument("--ask-claude", action="store_true", help="make the paid calls")
    parser.add_argument("--out", type=Path, default=PRIVATE, help="private folder for the answers")
    parser.add_argument(
        "--other-rows", action="store_true",
        help="go on even if the rows under test aren't the ones the rules were written for",
    )
    args = parser.parse_args(argv)
    out = args.out.resolve()
    if REPO in (out, *out.parents):
        raise SystemExit("--out has to be outside the repository.")
    url = dotenv_values(args.env).get("EXPENSE_DATABASE_URL")
    if not url:
        raise SystemExit("EXPENSE_DATABASE_URL isn't in that file.")

    categories, rows = await read(url)
    counts = {m: 0 for m in MONTHS}
    for month, tested, _ in folds(rows):
        counts[month] += len(tested)
    print(f"Rows under test: {counts}, {sum(counts.values())} in all")
    if counts != EXPECTED and not args.other_rows:
        raise SystemExit(f"Expected {EXPECTED}. Stopping before anything is sent.")

    answers, characters, stopped = await run(
        categories, rows, ask_claude=args.ask_claude, out=out
    )
    if stopped:
        print(f"\nStopped: {stopped}. No rule was applied. Run the same command to carry on.")
        return 1
    report_accuracy("Classifier", lambda a: a.model, answers)
    if not args.ask_claude:
        calls = sum(-(-len(tested) // ai_service.BATCH) for _, tested, _ in folds(rows))
        print(
            f"\nNothing was sent. --ask-claude would make about {calls} calls holding "
            f"{characters:,} characters of filings and transactions, plus the category "
            "list and instructions."
        )
        return 0
    report_accuracy("Claude", lambda a: a.claude, answers)
    report_percentages(answers)
    report_decisions(answers)
    calls = _read_lines(out / "usage.jsonl")
    print(
        f"\nCost: ${sum(Decimal(c['cost_usd']) for c in calls):.4f} over {len(calls)} calls, "
        f"{sum(c['input_tokens'] for c in calls):,} tokens in, "
        f"{sum(c['output_tokens'] for c in calls):,} out. Saved in {out}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
