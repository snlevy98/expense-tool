"""POST /transactions/review: filing many transactions at once, and putting
them back, with budget months settled again once and by the tracker's own rule.

June is closed in every test here. A closed month that changes is settled again
against today's saved balance (budget_math.recompute_delta), so these tests say
exactly what an undo can and can't put back under that rule.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import httpx

import pytest_asyncio
from sqlalchemy import select

from app.db.session import get_db
from app.main import app
from app.middleware.auth import require_auth
from app.models.budget import Budget
from app.models.budget_month import BudgetMonth
from app.models.category import Category
from app.models.saved_balance import SavedBalance, SavedBalanceEvent
from app.models.subcategory import Subcategory
from app.routers import transactions
from app.services import budget_lifecycle

D = Decimal


@pytest_asyncio.fixture
async def api(Session):
    async def db():
        async with Session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides = {get_db: db, require_auth: lambda: {"sub": "me"}}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api") as client:
        yield client
    app.dependency_overrides = {}


def item(house, txn_id, filed: str | None, expected: str | None = None) -> dict:
    """One item: file `txn_id` as "Food > Dining" (or None to put it back),
    expecting it to hold `expected` now."""

    def ids(name):
        if name is None:
            return {"category_id": None, "subcategory_id": None}
        return {
            "category_id": str(house.ids[name.partition(" > ")[0]]),
            "subcategory_id": str(house.ids[name]),
        }

    return {"transaction_id": str(txn_id), **ids(filed), "expected": ids(expected)}


async def review(api, *items) -> dict:
    response = await api.post("/transactions/review", json={"items": list(items)})
    assert response.status_code == 200, response.text
    return response.json()


async def balances(house) -> dict[str, D]:
    async with house.Session() as db:
        rows = (await db.execute(select(SavedBalance))).scalars()
        return {house.name_of(r.subcategory_id): D(str(r.balance)) for r in rows}


async def events(house) -> int:
    return len(await house.all(SavedBalanceEvent))


async def closed_june(house, *, dining_balance="70", rent_balance="100", july=()):
    """June closed with $100 caps on Dining and Rent. Dining had a $30 charge
    (still a suggestion), so it saved $70; Rent saved all $100. `july` adds
    events from a later month, which change today's balance but not June's."""
    dining, rent = house.ids["Food > Dining"], house.ids["Home > Rent"]
    await house.save(
        Budget(category_id=house.ids["Food"], subcategory_id=dining, month=6, year=2026, amount=100),
        Budget(category_id=house.ids["Home"], subcategory_id=rent, month=6, year=2026, amount=100),
        BudgetMonth(month=6, year=2026, settled_at=datetime.now(timezone.utc)),
        SavedBalance(subcategory_id=dining, balance=D(dining_balance)),
        SavedBalance(subcategory_id=rent, balance=D(rent_balance)),
        SavedBalanceEvent(subcategory_id=dining, delta=70, balance_after=70, month=6, year=2026,
                          reason=SavedBalanceEvent.REASON_SURPLUS),
        SavedBalanceEvent(subcategory_id=rent, delta=100, balance_after=100, month=6, year=2026,
                          reason=SavedBalanceEvent.REASON_SURPLUS),
        *july,
    )
    return await house.add(
        amount="30.00", when="2026-06-10", ai_enriched=True,
        ai_suggested_category_id=house.ids["Food"], ai_suggested_subcategory_id=dining,
        suggestion={"source": "claude", "categories": [
            {"id": str(house.ids["Food"]), "p": 0.8, "subs": [{"id": str(dining), "p": 0.9}]},
        ]},
    )


# ---------------------------------------------------------------------------
# The budget, and what undo puts back
# ---------------------------------------------------------------------------

async def test_confirming_the_top_pick_settles_nothing(api, house):
    txn_id = await closed_june(house)
    before = await events(house)
    result = await review(api, item(house, txn_id, "Food > Dining"))
    assert result["filed"] == 1
    assert (await house.get(txn_id)).subcategory_id == house.ids["Food > Dining"]
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(100)}
    await review(api, item(house, txn_id, None, expected="Food > Dining"))
    assert (await house.get(txn_id)).category_id is None
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(100)}
    assert await events(house) == before


async def test_another_subcategory_moves_both_balances_and_undo_puts_them_back(api, house):
    txn_id = await closed_june(house)
    await review(api, item(house, txn_id, "Home > Rent"))
    # Dining spent nothing in June after all; Rent spent $30.
    assert await balances(house) == {"Food > Dining": D(100), "Home > Rent": D(70)}
    await review(api, item(house, txn_id, None, expected="Home > Rent"))
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(100)}


async def test_undo_is_exact_when_the_filing_met_an_empty_balance(api, house):
    """Rent has nothing saved today (July drew it all). Filing $30 there can't
    take anything, and undoing it owes nothing back."""
    rent = house.ids["Home > Rent"]
    txn_id = await closed_june(house, rent_balance="0", july=[
        SavedBalanceEvent(subcategory_id=rent, delta=-100, balance_after=0, month=7, year=2026,
                          reason=SavedBalanceEvent.REASON_COVERAGE),
    ])
    await review(api, item(house, txn_id, "Home > Rent"))
    assert await balances(house) == {"Food > Dining": D(100), "Home > Rent": D(0)}
    await review(api, item(house, txn_id, None, expected="Home > Rent"))
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(0)}


async def test_undo_cannot_return_an_old_overage_the_refile_drew(api, house):
    """The exception Levy accepted (2026-12-29). June's Dining went $80 over
    with nothing saved to cover it, so June's close drew nothing. July then
    saved $100. Settling June again, for the filing and for its undo alike,
    draws June's overage from today's balance, and the tracker's rule says it
    was owed. So undo leaves Dining at $100 - $80 = $20, not $100."""
    dining = house.ids["Food > Dining"]
    rent = house.ids["Home > Rent"]
    await house.save(
        Budget(category_id=house.ids["Food"], subcategory_id=dining, month=6, year=2026, amount=100),
        Budget(category_id=house.ids["Home"], subcategory_id=rent, month=6, year=2026, amount=100),
        BudgetMonth(month=6, year=2026, settled_at=datetime.now(timezone.utc)),
        SavedBalance(subcategory_id=dining, balance=100),
        SavedBalance(subcategory_id=rent, balance=100),
        SavedBalanceEvent(subcategory_id=dining, delta=100, balance_after=100, month=7, year=2026,
                          reason=SavedBalanceEvent.REASON_SURPLUS),
        SavedBalanceEvent(subcategory_id=rent, delta=100, balance_after=100, month=6, year=2026,
                          reason=SavedBalanceEvent.REASON_SURPLUS),
    )
    await house.add(amount="150.00", when="2026-06-03", filed="Food > Dining")
    txn_id = await house.add(
        amount="30.00", when="2026-06-10", ai_enriched=True,
        ai_suggested_category_id=house.ids["Food"], ai_suggested_subcategory_id=dining,
    )
    await review(api, item(house, txn_id, "Home > Rent"))
    assert await balances(house) == {"Food > Dining": D(50), "Home > Rent": D(70)}
    await review(api, item(house, txn_id, None, expected="Home > Rent"))
    assert await balances(house) == {"Food > Dining": D(20), "Home > Rent": D(100)}


async def test_budget_months_are_settled_again_once_for_the_whole_request(api, house, monkeypatch):
    first = await closed_june(house)
    second = await house.add(
        amount="5.00", when="2026-06-12", ai_enriched=True,
        ai_suggested_category_id=house.ids["Food"], ai_suggested_subcategory_id=house.ids["Food > Dining"],
    )
    top = await house.add(
        amount="7.00", when="2026-06-13", ai_enriched=True,
        ai_suggested_category_id=house.ids["Food"], ai_suggested_subcategory_id=house.ids["Food > Dining"],
    )
    calls = []
    real = budget_lifecycle.reconcile_transaction_change

    async def spy(db, snapshots):
        calls.append(snapshots)
        return await real(db, snapshots)

    monkeypatch.setattr(budget_lifecycle, "reconcile_transaction_change", spy)
    await review(
        api,
        item(house, first, "Home > Rent"),
        item(house, second, "Home > Rent"),
        item(house, top, "Food > Dining"),  # the top pick: its snapshot doesn't move
    )
    assert len(calls) == 1
    assert len(calls[0]) == 4  # before and after, for the two that moved


async def test_nothing_that_moved_no_budget_settles_nothing(api, house, monkeypatch):
    txn_id = await closed_june(house)
    calls = []
    monkeypatch.setattr(budget_lifecycle, "reconcile_transaction_change",
                        lambda db, s: calls.append(s))
    await review(api, item(house, txn_id, "Food > Dining"))
    assert calls == []


# ---------------------------------------------------------------------------
# What it skips and reports
# ---------------------------------------------------------------------------

async def test_a_transaction_changed_since_is_skipped_and_the_others_go_through(api, house):
    changed = await house.add(when="2026-11-02", filed="Travel > Trips")
    waiting = await house.add(when="2026-11-03")
    result = await review(
        api, item(house, changed, "Food > Dining"), item(house, waiting, "Food > Dining"),
    )
    assert (result["filed"], result["changed"]) == (1, 1)
    by_id = {r["transaction_id"]: r for r in result["results"]}
    assert by_id[str(changed)]["status"] == "changed"
    assert by_id[str(changed)]["current"]["subcategory_id"] == str(house.ids["Travel > Trips"])
    assert (await house.get(changed)).subcategory_id == house.ids["Travel > Trips"]
    assert (await house.get(waiting)).subcategory_id == house.ids["Food > Dining"]


async def test_asking_again_is_harmless(api, house):
    txn_id = await house.add(when="2026-11-03")
    await review(api, item(house, txn_id, "Food > Dining"))
    updated = (await house.get(txn_id)).updated_at
    again = await review(api, item(house, txn_id, "Food > Dining"))
    assert (again["filed"], again["already"]) == (0, 1)
    assert (await house.get(txn_id)).updated_at == updated


async def test_an_unknown_transaction_is_reported_missing(api, house):
    txn_id = await house.add(when="2026-11-03")
    result = await review(
        api, item(house, uuid.uuid4(), "Food > Dining"), item(house, txn_id, "Food > Dining"),
    )
    assert (result["missing"], result["filed"]) == (1, 1)


async def test_the_suggestion_is_never_touched(api, house):
    txn_id = await closed_june(house)
    before = await house.get(txn_id)
    await review(api, item(house, txn_id, "Home > Rent"))
    await review(api, item(house, txn_id, None, expected="Home > Rent"))
    after = await house.get(txn_id)
    assert after.suggestion == before.suggestion
    assert (after.ai_suggested_category_id, after.ai_suggested_subcategory_id) == (
        before.ai_suggested_category_id, before.ai_suggested_subcategory_id,
    )
    assert after.category_id is None and after.subcategory_id is None


# ---------------------------------------------------------------------------
# What it refuses outright
# ---------------------------------------------------------------------------

async def _refused(api, house, items) -> None:
    txn_ids = [i["transaction_id"] for i in items]
    response = await api.post("/transactions/review", json={"items": items})
    assert response.status_code == 422, response.text
    for txn_id in set(txn_ids):
        try:
            txn = await house.get(uuid.UUID(txn_id))
        except Exception:
            continue
        assert txn.category_id is None


async def test_a_subcategory_from_another_category_is_refused(api, house):
    txn_id = await house.add(when="2026-11-03")
    other = await house.add(when="2026-11-04")
    bad = item(house, txn_id, "Food > Dining")
    bad["subcategory_id"] = str(house.ids["Home > Rent"])
    await _refused(api, house, [item(house, other, "Food > Dining"), bad])


async def test_a_category_without_a_subcategory_is_refused(api, house):
    txn_id = await house.add(when="2026-11-03")
    bad = item(house, txn_id, "Food > Dining")
    bad["subcategory_id"] = None
    await _refused(api, house, [bad])


async def test_an_inactive_subcategory_is_refused(api, house):
    txn_id = await house.add(when="2026-11-03")
    async with house.Session() as db:
        (await db.get(Subcategory, house.ids["Food > Dining"])).is_active = False
        await db.commit()
    await _refused(api, house, [item(house, txn_id, "Food > Dining")])


async def test_an_inactive_category_is_refused(api, house):
    txn_id = await house.add(when="2026-11-03")
    async with house.Session() as db:
        (await db.get(Category, house.ids["Food"])).is_active = False
        await db.commit()
    await _refused(api, house, [item(house, txn_id, "Food > Dining")])


async def test_the_same_transaction_twice_is_refused(api, house):
    txn_id = await house.add(when="2026-11-03")
    await _refused(api, house, [item(house, txn_id, "Food > Dining")] * 2)


async def test_more_than_two_hundred_is_refused(api, house):
    items = [item(house, uuid.uuid4(), "Food > Dining") for _ in range(201)]
    response = await api.post("/transactions/review", json={"items": items})
    assert response.status_code == 422


async def test_an_empty_request_is_refused(api, house):
    response = await api.post("/transactions/review", json={"items": []})
    assert response.status_code == 422


async def test_review_is_not_read_as_a_transaction_id(api, house):
    """Only POST reaches the review route; the id routes still refuse 'review'."""
    routes = [(r.path, sorted(r.methods)) for r in transactions.router.routes]
    assert ("/transactions/review", ["POST"]) in routes
    response = await api.put("/transactions/review", json={})
    assert response.status_code == 422  # not a uuid
