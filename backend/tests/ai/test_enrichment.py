"""
Enrichment runs against a real database, with real commits and a fake Claude.

The bug this replaces: for four months every suggestion failed, and every row
was marked as done anyway. So most of this is about what happens when things go
wrong: rows wait, the reason shows, and attempts are only used up by a row that
was really tried.
"""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.config import settings
from app.models.ai_usage import AiUsage
from app.models.budget import Budget
from app.models.budget_month import BudgetMonth
from app.models.saved_balance import SavedBalance, SavedBalanceEvent
from app.models.transaction import Transaction
from app.services import ai_usage, enrichment_service, suggestions
from app.services.enrichment_service import get_enrichment_status, run_background_enrichment
from tests.ai.conftest import stopped

D = Decimal


async def status(house) -> dict:
    async with house.Session() as db:
        return await get_enrichment_status(db)


def top_pick(txn) -> tuple:
    return txn.ai_suggested_category_id, txn.ai_suggested_subcategory_id


def assert_waiting(txn, *, attempts, error):
    assert txn.ai_enriched is False
    assert txn.suggestion is None and top_pick(txn) == (None, None)
    assert txn.suggestion_sure is False
    assert txn.enrich_attempts == attempts
    assert error in (txn.enrich_error or "")
    assert txn.enrich_error_at is not None


# ---------------------------------------------------------------------------
# When it works
# ---------------------------------------------------------------------------

async def test_as_it_ships_claude_files_even_a_familiar_merchant(house, claude):
    await house.history()
    claude.files["Corner Cafe"] = "Food > Groceries"
    txn_id = await house.add("Corner Cafe")
    await run_background_enrichment()

    txn = await house.get(txn_id)
    assert txn.ai_enriched and txn.suggestion["source"] == "claude"
    assert top_pick(txn) == (house.ids["Food"], house.ids["Food > Groceries"])
    assert txn.suggestion_sure is False


async def test_a_known_merchant_is_settled_by_the_classifier(house, claude, monkeypatch):
    """Had the accuracy test given the classifier the rows it is sure of."""
    monkeypatch.setattr(suggestions, "CLAUDE_HANDLES", "below_threshold")
    await house.history()
    txn_id = await house.add("Corner Cafe", raw="SQ *CORNER CAFE 0123 TX")
    claude.names["SQ *CORNER CAFE 0123 TX"] = "The Corner Cafe"
    await run_background_enrichment()

    txn = await house.get(txn_id)
    assert txn.ai_enriched and txn.suggestion["source"] == "model"
    assert top_pick(txn) == (house.ids["Food"], house.ids["Food > Dining"])
    assert suggestions.top_ids(txn.suggestion) == top_pick(txn)
    assert txn.merchant_name == "The Corner Cafe"
    assert txn.suggestion_sure is False
    assert claude.asked("categories") == []  # it wasn't needed


async def test_an_unfamiliar_merchant_goes_to_claude_with_the_whole_history(house, claude):
    await house.history()
    claude.otherwise = "Home > Utilities"
    txn_id = await house.add("Zyxw Qvbn 77")
    await run_background_enrichment()

    txn = await house.get(txn_id)
    assert txn.ai_enriched and txn.suggestion["source"] == "claude"
    assert suggestions.top_ids(txn.suggestion) == top_pick(txn) == (
        house.ids["Home"], house.ids["Home > Utilities"],
    )
    assert txn.suggestion_sure is False
    (question,) = claude.asked("categories")
    for line in ("Acme Payroll | 3.1 x10", "Big Grocer | 1.2 x5", "Corner Cafe | 1.1 x5"):
        assert line in question.prompt


async def test_without_enough_history_claude_gets_everything(house, claude):
    claude.otherwise = "Food > Dining"
    ids = [await house.add(f"Shop {i}") for i in range(25)]
    await run_background_enrichment()
    assert all([(await house.get(i)).suggestion["source"] == "claude" for i in ids])
    assert [len(q.rows) for q in claude.asked("categories")] == [20, 5]


async def test_each_call_is_logged_with_its_cost(house, claude):
    claude.otherwise = "Food > Dining"
    await house.add()
    await run_background_enrichment()
    rows = await house.all(AiUsage)
    assert sorted(r.feature for r in rows) == ["categories", "merchant_names"]
    assert all(r.cost_usd == D("0.000200") and r.outcome == "ok" for r in rows)
    assert (await status(house))["month_spend_usd"] == pytest.approx(0.0004)


async def test_the_classifier_is_trained_once_until_something_is_filed(house, claude, monkeypatch):
    await house.history()
    trained = []
    train = suggestions.categorize.train_in_memory
    monkeypatch.setattr(
        suggestions.categorize, "train_in_memory", lambda rows: trained.append(len(rows)) or train(rows)
    )
    for _ in range(2):
        await house.add("Corner Cafe")
        await run_background_enrichment()
    assert trained == [40]
    await house.add("Corner Cafe", filed="Food > Dining")
    await house.add("Corner Cafe")
    await run_background_enrichment()
    assert trained == [40, 41]


# ---------------------------------------------------------------------------
# Rows that aren't for this
# ---------------------------------------------------------------------------

async def test_amazon_rows_get_their_name_and_no_suggestion(house, claude):
    charge = await house.add("AMZN Mktp", raw="AMZN MKTP US*2K4 WA")
    piece = await house.add(
        "Amazon", raw="Amazon Basics cable", import_source="amazon_itemization", split_parent_id=charge
    )
    groceries = await house.add(
        "Whole Foods Market", raw="AMAZON GROCE*88", filed="Food > Groceries"
    )
    async with house.Session() as db:
        await db.execute(
            update(Transaction).where(Transaction.id == groceries).values(ai_enriched=False)
        )
        await db.commit()
    await run_background_enrichment()

    row = await house.get(charge)
    assert (row.merchant_name, row.ai_enriched, row.suggestion) == ("Amazon", True, None)
    assert (await house.get(piece)).ai_enriched is False  # its own flow's business
    assert (await house.get(groceries)).merchant_name == "Whole Foods Market"
    assert claude.questions == []


async def test_a_row_filed_while_it_waited_is_done_and_left_alone(house, claude):
    txn_id = await house.add("Bob's", raw="SQ *BOBS 0123")
    async with house.Session() as db:
        txn = await db.get(Transaction, txn_id)
        txn.category_id, txn.subcategory_id = house.ids["Food"], house.ids["Food > Dining"]
        await db.commit()
    before = await house.get(txn_id)
    await run_background_enrichment()
    after = await house.get(txn_id)
    assert after.ai_enriched and after.merchant_name == "Bob's"
    assert after.updated_at == before.updated_at  # nobody changed it
    assert claude.questions == []


# ---------------------------------------------------------------------------
# When Claude can't be asked: rows wait, nothing is used up, the reason shows
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("failure", [
    stopped("Claude rejected the API key (401)", temporary=False),
    stopped("The Claude account is out of credit or over its spend limit (402)", temporary=False),
    stopped("Claude is unavailable (529)"),
    stopped("Claude took too long to answer"),
], ids=["key", "credit", "outage", "timeout"])
async def test_a_stop_keeps_rows_waiting_and_shows_why(house, claude, failure):
    await house.history()
    known = await house.add("Corner Cafe", raw="SQ *CORNER CAFE 9")
    unknown = [await house.add(f"Zyxw {i}") for i in range(30)]

    def stop(q):
        raise failure

    claude.hook = stop
    for _ in range(4):  # more often than there are attempts
        await run_background_enrichment()

    # With Claude on every row, a merchant the classifier knows waits too.
    for txn_id in [known, *unknown]:
        assert_waiting(await house.get(txn_id), attempts=0, error=failure.text)
    assert (await house.get(known)).merchant_name == "Corner Cafe"
    # One failed call a run, not one for every batch.
    assert len(claude.questions) == 4
    now = await status(house)
    assert (now["waiting"], now["given_up"], now["last_error"]) == (31, 0, failure.text)
    assert (datetime.now(timezone.utc) - now["last_error_at"]).total_seconds() < 60

    # And once it works again, they are all picked up and the error is gone.
    claude.hook, claude.otherwise = None, "Food > Dining"
    await run_background_enrichment()
    assert all([(await house.get(i)).ai_enriched for i in [known, *unknown]])
    now = await status(house)
    assert (now["waiting"], now["last_error"], now["last_error_at"]) == (0, None, None)


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "CLAUDE_MODEL", "AI_MONTHLY_BUDGET_USD"])
async def test_a_missing_setting_stops_only_the_part_that_needs_claude(house, claude, monkeypatch, name):
    """With Claude on every row, that part is everything; this shows the
    classifier's part carrying on had it been given rows of its own."""
    monkeypatch.setattr(suggestions, "CLAUDE_HANDLES", "below_threshold")
    monkeypatch.setattr(settings, name, "")
    await house.history()
    known, unknown = await house.add("Corner Cafe"), await house.add("Zyxw Qvbn")
    await run_background_enrichment()
    assert (await house.get(known)).suggestion["source"] == "model"
    assert_waiting(await house.get(unknown), attempts=0, error=f"{name} is not set")
    assert name in (await status(house))["settings_problem"]
    assert claude.questions == []


async def test_the_cap_can_run_out_in_the_middle_of_a_run(house, claude):
    claude.otherwise = "Food > Dining"
    ids = [await house.add(f"Shop {i:02d}") for i in range(45)]
    claude.tokens.output_tokens = 600_000  # $0.30 a call: the fourth crosses $1
    await run_background_enrichment()
    rows = [await house.get(i) for i in ids]
    assert sum(r.ai_enriched for r in rows) == 40
    left = [r for r in rows if not r.ai_enriched]
    for row in left:
        assert_waiting(row, attempts=0, error="spending cap is reached ($1.20 of $1.00)")
    assert len(claude.questions) == 4
    assert (await status(house))["month_spend_usd"] > 1


async def test_last_months_spending_does_not_count(house, claude):
    await house.save(AiUsage(
        feature="categories", model="x", cost_usd=D("5"), outcome="ok",
        created_at=datetime(2020, 1, 31, 23, 59, tzinfo=timezone.utc),
    ))
    assert await ai_usage.month_spend() == 0


# ---------------------------------------------------------------------------
# When Claude answers but not for a row: that uses an attempt
# ---------------------------------------------------------------------------

async def test_a_row_claude_leaves_out_is_tried_three_times(house, claude):
    claude.files["Good Shop"] = "Food > Dining"  # and nothing for the other one
    good, bad = await house.add("Good Shop"), await house.add("Odd Shop")
    for attempt in (1, 2, 3):
        await run_background_enrichment()
        assert_waiting(await house.get(bad), attempts=attempt, error=enrichment_service.NO_ANSWER)
    assert (await house.get(good)).enrich_attempts == 0
    assert (await status(house))["given_up"] == 1 and (await status(house))["waiting"] == 0

    asked = len(claude.questions)
    await run_background_enrichment()
    assert len(claude.questions) == asked  # not for ever


async def test_after_three_tries_the_classifiers_low_score_is_used(house, claude):
    await house.history()
    txn_id = await house.add("Zyxw Qvbn")
    for _ in range(3):
        assert (await house.get(txn_id)).suggestion is None
        await run_background_enrichment()
    txn = await house.get(txn_id)
    assert txn.ai_enriched and txn.suggestion["source"] == "model"
    assert txn.suggestion["categories"][0]["p"] < 0.40
    assert txn.suggestion_sure is False and txn.enrich_error is None


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
async def test_a_refusal_uses_an_attempt_of_the_row_that_caused_it(house, claude, stop_reason):
    claude.otherwise = "Food > Dining"
    claude.hook = lambda q: (
        claude.reply("", stop_reason)
        if any("TROUBLE" in " ".join(r).upper() for r in q.rows.values()) else None
    )
    fine = [await house.add(f"Shop {i}") for i in range(9)]
    trouble = await house.add("Trouble")
    await run_background_enrichment()
    assert all([(await house.get(i)).ai_enriched for i in fine])
    assert_waiting(await house.get(trouble), attempts=1, error=enrichment_service.NO_ANSWER)
    # What the refusals cost is on the books too.
    assert stop_reason in {r.outcome for r in await house.all(AiUsage)}


async def test_an_unexpected_failure_is_not_silent_and_spares_the_other_batches(
    house, claude, monkeypatch
):
    claude.otherwise = "Food > Dining"
    ids = [await house.add(f"Shop {i:02d}", when="2026-11-05") for i in range(25)]
    real, calls = enrichment_service._save, []

    async def save(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("disk on fire at MERCHANT NAME")
        return await real(*args)

    monkeypatch.setattr(enrichment_service, "_save", save)
    await run_background_enrichment()
    rows = [await house.get(i) for i in ids]
    assert sum(r.ai_enriched for r in rows) == 5
    for row in rows:
        if not row.ai_enriched:
            assert_waiting(row, attempts=0, error="Enrichment failed (RuntimeError)")
            assert "MERCHANT" not in row.enrich_error


# ---------------------------------------------------------------------------
# Two things at once
# ---------------------------------------------------------------------------

async def test_a_second_bank_arriving_mid_run_is_not_skipped(house, claude):
    claude.otherwise = "Food > Dining"
    first = await house.add("First Bank Shop")
    second = []

    async def second_sync(q):
        if not second:
            second.append(None)
            second[0] = await house.add("Second Bank Shop")
            await run_background_enrichment()  # returns at once: one is running

    claude.hook = second_sync
    await run_background_enrichment()
    assert (await house.get(first)).ai_enriched
    assert (await house.get(second[0])).ai_enriched
    assert not enrichment_service.is_enrichment_running()


async def test_filing_a_row_during_a_run_wins(house, claude):
    claude.otherwise = "Food > Dining"
    filed, renamed, deleted = (
        await house.add("Filed Meanwhile"), await house.add("Renamed Meanwhile"), await house.add("Gone"),
    )
    claude.names = {f"{n.upper()} 0123 TX": f"Claude's {n}" for n in ("Filed Meanwhile", "Renamed Meanwhile")}

    async def someone_is_quicker(q):
        if q.about == "categories":
            async with house.Session() as db:
                txn = await db.get(Transaction, filed)
                txn.category_id, txn.subcategory_id = house.ids["Home"], house.ids["Home > Rent"]
                txn.merchant_name = "My Landlord"
                (await db.get(Transaction, renamed)).merchant_name = "My Name For It"
                await db.delete(await db.get(Transaction, deleted))
                await db.commit()

    claude.hook = someone_is_quicker
    await run_background_enrichment()
    row = await house.get(filed)
    assert (row.category_id, row.subcategory_id) == (house.ids["Home"], house.ids["Home > Rent"])
    assert row.merchant_name == "My Landlord"
    assert row.ai_enriched and row.suggestion is None and top_pick(row) == (None, None)
    row = await house.get(renamed)
    assert row.merchant_name == "My Name For It" and row.ai_enriched and row.suggestion


async def test_saving_waits_for_someone_who_is_changing_the_row(house, claude):
    """Read again under a lock, or the run would save over what it just missed."""
    claude.otherwise = "Food > Dining"
    txn_id = await house.add("Shop")
    async with house.Session() as db:
        txn = await db.get(Transaction, txn_id)
        txn.category_id = house.ids["Home"]
        await db.flush()  # filed, not committed yet
        run = asyncio.create_task(run_background_enrichment())
        await asyncio.sleep(0.5)
        assert claude.asked("categories") and not run.done()
        await db.commit()
        await run
    row = await house.get(txn_id)
    assert row.category_id == house.ids["Home"] and row.suggestion is None


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------

async def test_a_late_suggestion_settles_a_closed_month_again(house, claude):
    """The charge lands in a month that already closed with a surplus."""
    claude.otherwise = "Food > Dining"
    dining = house.ids["Food > Dining"]
    await house.save(
        Budget(category_id=house.ids["Food"], subcategory_id=dining, month=9, year=2026, amount=100),
        BudgetMonth(month=9, year=2026, settled_at=datetime.now(timezone.utc)),
        SavedBalance(subcategory_id=dining, balance=100),
        SavedBalanceEvent(
            subcategory_id=dining, delta=100, balance_after=100, month=9, year=2026,
            reason=SavedBalanceEvent.REASON_SURPLUS,
        ),
    )
    await house.add("Shop", amount="30.00", when="2026-09-12")
    await run_background_enrichment()
    async with house.Session() as db:
        assert await db.scalar(select(SavedBalance.balance)) == D("70.00")
