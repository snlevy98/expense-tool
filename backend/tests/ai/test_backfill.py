"""The backfill job against a real database: the dry run leaves no trace, the
real run does exactly what the dry run said or nothing at all."""

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from app.db.base import Base
from app.jobs import backfill_suggestions as backfill
from app.models.ai_usage import AiUsage
from app.models.budget import Budget
from app.models.budget_month import BudgetMonth
from app.models.saved_balance import SavedBalance, SavedBalanceEvent
from app.models.transaction import Transaction

D = Decimal


@pytest_asyncio.fixture
async def stuck(house, claude):
    """September and October are closed, November is open. Dining has a $100 cap
    and nothing spent, so it saved $200 that was really spent.

    Stuck: $130 in September, $90 in October, $20 in November on Dining, and $40
    in October on Utilities, which has no budget.
    """
    claude.files = {"Cafe": "Food > Dining", "Power Co": "Home > Utilities"}
    dining = house.ids["Food > Dining"]
    now = datetime.now(timezone.utc)
    await house.save(
        *(Budget(category_id=house.ids["Food"], subcategory_id=dining, month=m, year=2026, amount=100)
          for m in (9, 10, 11)),
        BudgetMonth(month=9, year=2026, settled_at=now),
        BudgetMonth(month=10, year=2026, settled_at=now),
        BudgetMonth(month=11, year=2026),
        SavedBalance(subcategory_id=dining, balance=200),
        *(SavedBalanceEvent(subcategory_id=dining, delta=100, balance_after=100 * i, month=m,
                            year=2026, reason=SavedBalanceEvent.REASON_SURPLUS)
          for i, m in ((1, 9), (2, 10))),
    )
    ids = {
        "sep": await house.add("Cafe", amount="130.00", when="2026-09-10", ai_enriched=True),
        "oct": await house.add("Cafe", amount="90.00", when="2026-10-10", ai_enriched=True),
        "nov": await house.add("Cafe", amount="20.00", when="2026-11-10", ai_enriched=True),
        "power": await house.add("Power Co", amount="40.00", when="2026-10-11", ai_enriched=True),
        # None of these is stuck:
        "amazon": await house.add("Amazon", amount="5.00", when="2026-09-11", ai_enriched=True),
        "waiting": await house.add("Cafe", amount="6.00", when="2026-09-12"),
        "filed": await house.add("Cafe", amount="0.00", when="2026-09-13", filed="Food > Dining"),
    }
    return ids


@pytest.fixture
def job(house, tmp_path, capsys):
    """Runs the job the way the command line does. Returns (exit code, output)."""
    async def run(*args):
        code = await backfill.main([*args, "--folder", str(tmp_path)], sessions=house.Session)
        return code, capsys.readouterr().out

    run.folder = tmp_path
    return run


async def everything(house) -> dict:
    """Every row of every table."""
    async with house.Session() as db:
        return {
            t: sorted(str(r) for r in await db.execute(text(f'SELECT * FROM "{t}"')))
            for t in Base.metadata.tables
        }


async def balance(house) -> D:
    async with house.Session() as db:
        return await db.scalar(select(SavedBalance.balance))


# ---------------------------------------------------------------------------

async def test_proposing_changes_only_the_cost_log(house, stuck, job):
    before = await everything(house)
    code, out = await job("--propose")
    assert code == 0 and "Saved suggestions for 4 of 4 stuck rows" in out
    after = await everything(house)
    assert before.pop("ai_usage") == [] and after.pop("ai_usage") != []
    assert after == before
    assert {r.feature for r in await house.all(AiUsage)} == {"categories"}  # names are clean already
    saved = (job.folder / "proposal.json").read_text(encoding="utf-8")
    assert {r["id"] for r in json.loads(saved)["rows"]} == {
        str(stuck[k]) for k in ("sep", "oct", "nov", "power")
    }
    assert "Cafe" not in saved and "CAFE" not in saved


async def test_no_flag_is_a_dry_run_and_leaves_no_trace(house, stuck, job):
    await job("--propose")
    before = await everything(house)
    code, out = await job()
    assert code == 0
    assert out.startswith("DRY RUN") and "DRY RUN finished. Nothing was changed." in out
    assert await everything(house) == before


async def test_the_report(house, stuck, job):
    await job("--propose")
    _, out = await job()
    lines = [" ".join(line.split()) for line in out.splitlines()]
    # Rows, by the classifier, by Claude, dollars that reach a budget
    assert "2026-09 1 0 1 130.00" in lines
    assert "2026-10 2 0 2 90.00" in lines   # not the $40 without a budget
    assert "2026-11 1 0 1 20.00" in lines
    # Cap, spent before and after, what the balance couldn't cover. September
    # takes back its $100 and $30 more, leaving $70. October should take back
    # $90, so $20 is missing.
    assert "Food > Dining 2026-09 100 0.00 130.00 0.00" in lines
    assert "Food > Dining 2026-10 100 0.00 90.00 20.00" in lines
    assert "Food > Dining 2026-11 100 0.00 20.00 0.00 (open, no saved balance yet)" in lines
    assert not any(line.startswith("Home > Utilities") for line in lines)
    # Now, after, and had each month been closed in order with this spending:
    # September over with nothing saved yet, then $10 saved in October.
    assert "Food > Dining 200.00 0.00 10.00" in lines
    assert "All of them 200.00 0.00 10.00" in lines
    assert "gives today's balance for 1 of 1." in lines


async def test_the_comparison_column_says_when_it_cannot_be_trusted(house, stuck, job):
    """Someone set the balance by hand after September closed."""
    await house.save(SavedBalanceEvent(
        subcategory_id=house.ids["Food > Dining"], delta=-60, balance_after=40,
        reason=SavedBalanceEvent.REASON_MANUAL_ADJUST,
    ))
    async with house.Session() as db:
        # A charge confirmed in September whose overage was never drawn
        (await db.get(Transaction, stuck["filed"])).amount = D("50.00")
        await db.commit()
    await job("--propose")
    _, out = await job()
    assert "gives today's balance for 0 of 1. Not for: Food > Dining." in out


async def test_the_real_run_does_what_the_dry_run_said(house, stuck, job):
    await job("--propose")
    _, dry = await job()
    before = await house.get(stuck["sep"])
    code, real = await job("--apply")
    assert code == 0
    # The same report, line for line
    assert dry.splitlines()[1:-2] == real.splitlines()[:-2]
    assert await balance(house) == D("0.00")

    for key, filed in {"sep": "Food > Dining", "nov": "Food > Dining", "power": "Home > Utilities"}.items():
        txn = await house.get(stuck[key])
        assert house.name_of(txn.ai_suggested_subcategory_id) == filed
        assert txn.suggestion["source"] == "claude" and txn.suggestion_sure is False
        assert txn.category_id is None
    for key in ("amazon", "waiting", "filed"):
        assert (await house.get(stuck[key])).suggestion is None

    copy = json.loads(next(job.folder.glob("before-*.json")).read_text(encoding="utf-8"))
    assert len(copy["transactions"]) == 4
    assert {str(before.updated_at)} <= {t["updated_at"] for t in copy["transactions"]}
    assert [b["balance"] for b in copy["saved_balances"]] == ["200.00"]
    assert len(copy["saved_balance_events"]) == 2


async def test_a_second_real_run_does_nothing(house, stuck, job):
    await job("--propose")
    await job()
    await job("--apply")
    before = await everything(house)
    code, out = await job("--apply")
    assert code == 0 and "Nothing to do" in out
    assert await everything(house) == before
    assert len(list(job.folder.glob("before-*.json"))) == 1


async def test_the_real_run_needs_a_dry_run_of_this_proposal(house, stuck, job):
    with pytest.raises(SystemExit, match="no proposal yet"):
        await job()
    await job("--propose")
    with pytest.raises(SystemExit, match="no dry run of this proposal"):
        await job("--apply")
    await job()
    await job("--propose")  # a new proposal makes the old dry run worthless
    with pytest.raises(SystemExit, match="no dry run of this proposal"):
        await job("--apply")


@pytest.mark.parametrize("what, says", [
    ("cap", "1 budget caps changed"),
    ("balance", "1 saved balances changed"),
    ("amount", "1 transactions changed, were filed or are gone"),
    ("filed", "1 transactions changed, were filed or are gone"),
    ("deleted", "1 transactions changed, were filed or are gone"),
    ("other spending", "1 saved balances would come out differently"),
])
async def test_the_real_run_refuses_if_anything_moved(house, stuck, job, what, says):
    await job("--propose")
    await job()
    async with house.Session() as db:
        sep = await db.get(Transaction, stuck["sep"])
        if what == "cap":
            await db.execute(update(Budget).where(Budget.month == 9).values(amount=101))
        elif what == "balance":
            await db.execute(update(SavedBalance).values(balance=D("200.01")))
        elif what == "amount":
            sep.amount = D("130.01")
        elif what == "filed":
            sep.category_id = house.ids["Home"]
        elif what == "deleted":
            await db.delete(sep)
        else:
            (await db.get(Transaction, stuck["filed"])).amount = D("-37.00")
        await db.commit()
    before = await everything(house)
    code, out = await job("--apply")
    assert code == 1
    assert "REFUSED, and nothing was changed" in out and says in out
    assert await everything(house) == before
    assert not list(job.folder.glob("before-*.json"))


async def test_new_charges_do_not_get_in_the_way(house, stuck, job):
    await job("--propose")
    await job()
    late = await house.add("Cafe", amount="11.00", when="2026-11-20", ai_enriched=True)
    await house.add("Cafe", amount="12.00", when="2026-11-21")
    code, out = await job("--apply")
    assert code == 0
    assert "Stuck but not in the file, for another round: 2026-11: 1" in out
    assert (await house.get(late)).suggestion is None


async def test_a_failure_half_way_changes_nothing(house, stuck, job, monkeypatch):
    await job("--propose")
    await job()
    before = await everything(house)

    def no_room(*args):
        raise OSError("disk full")

    monkeypatch.setattr(backfill, "_save", no_room)
    with pytest.raises(OSError):
        await job("--apply")
    assert await everything(house) == before


async def test_a_stop_while_proposing_saves_nothing(house, stuck, job, monkeypatch):
    monkeypatch.setattr(backfill.suggestions.ai_service, "BATCH", 2)
    monkeypatch.setattr("app.config.settings.ANTHROPIC_API_KEY", "")
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY is not set. Nothing was saved"):
        await job("--propose")
    assert not list(job.folder.iterdir())


async def test_it_will_not_write_into_the_repository(house):
    with pytest.raises(SystemExit, match="outside the repository"):
        await backfill.main(["--folder", str(backfill.REPO / "backend" / "x")], sessions=house.Session)
