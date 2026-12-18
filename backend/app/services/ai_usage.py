"""
What Claude costs: prices, the log, and the monthly cap.

`Ledger` is where a call's cost is recorded and where the cap is read from.
The app uses the one below, backed by the `ai_usage` table. The backtest job
brings its own, backed by a file, so it never writes to the hosted database.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Protocol

from sqlalchemy import func, select

from app.config import settings
from app.db.session import AsyncSessionLocal
from app.models.ai_usage import AiUsage

_MILLION = Decimal(1_000_000)
_PLACES = Decimal("0.000001")  # what the cost_usd column keeps
# Published multipliers on the input price.
_CACHE_WRITE = Decimal("1.25")
_CACHE_READ = Decimal("0.1")


@dataclass(frozen=True)
class Price:
    """Dollars per million tokens."""

    input: Decimal
    output: Decimal


# A model that isn't here is refused before it is called. Logging it as $0
# would leave the cap reading zero for ever.
PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(Decimal("0.10"), Decimal("0.50")),
}


@dataclass(frozen=True)
class Tokens:
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0


def cost_usd(model: str, tokens: Tokens) -> Decimal:
    price = PRICES[model]
    total = (
        Decimal(tokens.input) * price.input
        + Decimal(tokens.cache_write) * price.input * _CACHE_WRITE
        + Decimal(tokens.cache_read) * price.input * _CACHE_READ
        + Decimal(tokens.output) * price.output
    ) / _MILLION
    return total.quantize(_PLACES, rounding=ROUND_HALF_UP)


class Ledger(Protocol):
    def cap(self) -> Decimal | None:
        """Dollars allowed, or None if that isn't set to a usable number."""

    async def spent(self) -> Decimal:
        """Dollars already counted against the cap."""

    async def record(
        self, *, feature: str, model: str, tokens: Tokens, cost: Decimal,
        request_id: str | None, outcome: str,
    ) -> None: ...


def monthly_cap() -> Decimal | None:
    try:
        cap = Decimal(settings.AI_MONTHLY_BUDGET_USD.strip())
    except InvalidOperation:  # empty, or not a number
        return None
    return cap if cap.is_finite() and cap >= 0 else None


async def month_spend() -> Decimal:
    """This calendar month's spend, in UTC, which is how Anthropic bills."""
    start = datetime.now(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    async with AsyncSessionLocal() as db:
        total = await db.scalar(
            select(func.coalesce(func.sum(AiUsage.cost_usd), 0)).where(
                AiUsage.created_at >= start
            )
        )
    return Decimal(total)


class MonthlyLedger:
    """The app's own: the `ai_usage` table and AI_MONTHLY_BUDGET_USD."""

    def cap(self) -> Decimal | None:
        return monthly_cap()

    async def spent(self) -> Decimal:
        return await month_spend()

    async def record(
        self, *, feature: str, model: str, tokens: Tokens, cost: Decimal,
        request_id: str | None, outcome: str,
    ) -> None:
        # Its own session and commit, so a job that fails or rolls back later
        # can't take the record of its spending with it.
        async with AsyncSessionLocal() as db:
            db.add(
                AiUsage(
                    feature=feature,
                    model=model,
                    input_tokens=tokens.input,
                    output_tokens=tokens.output,
                    cache_write_tokens=tokens.cache_write,
                    cache_read_tokens=tokens.cache_read,
                    cost_usd=cost,
                    request_id=(request_id or None) and request_id[:80],
                    outcome=outcome[:40],
                )
            )
            await db.commit()
