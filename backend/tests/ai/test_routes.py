"""The same jobs through the API, as the pages call them."""

import asyncio
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.config import settings
from app.db.session import get_db
from app.main import app
from app.middleware.auth import require_auth
from app.models.budget import Budget
from app.models.budget_month import BudgetMonth
from app.models.saved_balance import SavedBalance, SavedBalanceEvent
from app.models.transaction import Transaction
from app.routers import import_csv, transactions
from app.services import plaid_service
from tests.ai.conftest import stopped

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
    # Let anything the request started finish before the database goes away.
    await background_tasks()
    app.dependency_overrides = {}


async def background_tasks() -> None:
    """Wait for whatever a request started."""
    others = asyncio.all_tasks() - {asyncio.current_task()}
    await asyncio.gather(*others, return_exceptions=True)


def csv_row(index=0, merchant="Corner Cafe", amount="10.00"):
    return {
        "index": index, "raw_description": f"{merchant.upper()} 0123 TX",
        "merchant_name": merchant, "amount": amount,
    }


def confirm_row(house, merchant="Corner Cafe", **kw):
    return {
        "raw_description": f"{merchant.upper()} 0123 TX", "merchant_name": merchant,
        "amount": "10.00", "transaction_date": "2026-11-05", "import_source": "csv",
        "account_id": str(house.account), "ai_enriched": True, **kw,
    }


# ---------------------------------------------------------------------------
# CSV import
# ---------------------------------------------------------------------------

async def test_csv_enrich_gives_names_and_ids(api, house, claude):
    await house.history()
    claude.names["ZYXW QVBN 0123 TX"] = "Zyxw"
    claude.files = {"Zyxw": "Home > Utilities", "Corner Cafe": "Food > Dining"}
    response = await api.post("/import/enrich", json={"transactions": [
        csv_row(4), csv_row(7, "Zyxw Qvbn"), csv_row(9, "Amazon Mktp"),
    ]})
    assert response.status_code == 200, response.text
    results = {r["index"]: r for r in response.json()["results"]}
    assert results[4]["ai_suggested_subcategory_id"] == str(house.ids["Food > Dining"])
    assert results[7]["merchant_name"] == "Zyxw"
    assert results[7]["ai_suggested_subcategory_id"] == str(house.ids["Home > Utilities"])
    assert results[9] == {
        "index": 9, "merchant_name": "Amazon",
        "ai_suggested_category_id": None, "ai_suggested_subcategory_id": None,
    }
    assert all("AMAZON" not in q.prompt for q in claude.questions)


async def test_venmo_names_are_kept(api, house, claude):
    claude.otherwise = "Food > Dining"
    response = await api.post(
        "/import/enrich", json={"transactions": [csv_row()], "account_type": "venmo"}
    )
    assert response.json()["results"][0]["merchant_name"] == "Corner Cafe"
    assert claude.asked("names") == []


@pytest.mark.parametrize("failure, status", [
    (stopped(), 503), (stopped("Claude rejected the API key (401)", temporary=False), 502),
])
async def test_csv_enrich_says_whether_trying_again_helps(api, house, claude, failure, status):
    """The page waits and retries on a 503, and goes on without on anything else."""
    def stop(q):
        raise failure

    claude.hook = stop
    response = await api.post("/import/enrich", json={"transactions": [csv_row()]})
    assert response.status_code == status
    assert response.json()["detail"] == f"AI suggestions are unavailable: {failure.text}."


async def test_a_confirmed_row_without_a_suggestion_is_not_done(api, house, claude, monkeypatch):
    """The page says "enriched" for every row it sent, also ones that got nothing."""
    started = []

    async def run():
        started.append(len(await house.all(Transaction)))

    monkeypatch.setattr(import_csv, "run_background_enrichment", run)
    food, dining = str(house.ids["Food"]), str(house.ids["Food > Dining"])
    response = await api.post("/import/confirm", json={"transactions": [
        confirm_row(house, "Nothing"),
        confirm_row(house, "Suggested", ai_suggested_category_id=food,
                    ai_suggested_subcategory_id=dining),
        confirm_row(house, "Filed", category_id=food, subcategory_id=dining),
    ]})
    assert response.status_code == 201, response.text
    await background_tasks()
    rows = {t.merchant_name: t.ai_enriched for t in await house.all(Transaction)}
    assert rows == {"Nothing": False, "Suggested": True, "Filed": True}
    # By then the run can see the rows: they are committed.
    assert started == [3]


async def test_a_venmo_match_drops_the_scores_of_the_old_suggestion(api, house, claude, monkeypatch):
    async def run():
        pass

    monkeypatch.setattr(import_csv, "run_background_enrichment", run)
    old = {"source": "model", "categories": [{"id": str(house.ids["Home"]), "p": 0.9, "subs": []}]}
    txn_id = await house.add(
        "Venmo", ai_enriched=True, suggestion=old, suggestion_sure=True,
        ai_suggested_category_id=house.ids["Home"],
    )
    await api.post("/import/confirm", json={"transactions": [
        confirm_row(house, "Bob", matched_transaction_id=str(txn_id),
                    ai_suggested_category_id=str(house.ids["Food"])),
    ]})
    txn = await house.get(txn_id)
    assert txn.ai_suggested_category_id == house.ids["Food"]
    assert (txn.suggestion, txn.suggestion_sure, txn.ai_enriched) == (None, False, True)


# ---------------------------------------------------------------------------
# Auto-categorize, and what the page polls
# ---------------------------------------------------------------------------

async def test_auto_categorize_gives_spent_rows_a_new_chance(api, house, claude):
    claude.otherwise = "Food > Dining"
    txn_id = await house.add(enrich_attempts=3, enrich_error="Claude gave no usable answer")
    before = (await api.get("/transactions/enrich-status")).json()
    assert (before["waiting"], before["given_up"]) == (0, 1)
    assert before["last_error"] == "Claude gave no usable answer"

    response = await api.post("/transactions/enrich-pending")
    assert (response.status_code, response.json()["queued"]) == (200, 1)
    await background_tasks()
    after = (await api.get("/transactions/enrich-status")).json()
    assert (await house.get(txn_id)).suggestion["source"] == "claude"
    assert (after["waiting"], after["given_up"], after["last_error"]) == (0, 0, None)
    assert after["settings_problem"] is None and after["monthly_cap_usd"] == 1
    assert after["month_spend_usd"] > 0


async def test_auto_categorize_shows_a_missing_setting(api, house, claude, monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    await house.add()
    response = await api.post("/transactions/enrich-pending")
    assert response.status_code == 502
    assert response.json()["detail"] == "AI suggestions are stopped: ANTHROPIC_API_KEY is not set."
    status = (await api.get("/transactions/enrich-status")).json()
    assert status["settings_problem"] == "ANTHROPIC_API_KEY is not set"


async def test_auto_categorize_with_nothing_to_do(api, house, claude, monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    response = await api.post("/transactions/enrich-pending")
    assert (response.status_code, response.json()["queued"]) == (200, 0)


async def test_a_sync_with_nothing_new_still_starts_a_run(house, monkeypatch):
    """Rows an earlier run left waiting would otherwise wait for a new charge."""
    from app.models.plaid_item import PlaidItem

    started = []

    async def run():
        started.append(1)

    monkeypatch.setattr(plaid_service, "run_background_enrichment", run)
    async with house.Session() as db:
        item = PlaidItem(id=uuid.uuid4(), item_id="i", access_token="t", institution_name="Bank")
        db.add(item)
        await db.flush()
        await plaid_service._apply_sync_updates(db, item, [], [], [], final_cursor="c")
    await background_tasks()
    assert started == [1]


# ---------------------------------------------------------------------------
# Amazon
# ---------------------------------------------------------------------------

ORDERS = "order id,date,to,payments\nA1,2026-11-05,Me,Visa ending in 1: 2026-11-05: $30.00;\n"
ITEMS = (
    "order id,description,price,quantity,asin\n"
    "A1,Dish soap,$10.00,1,X1\nA1,Mystery thing,$20.00,1,X2\n"
)


async def _analyze(api):
    return await api.post("/amazon/analyze", files={
        "orders_file": ("o.csv", ORDERS), "items_file": ("i.csv", ITEMS),
    })


async def test_amazon_items_get_claudes_pick(api, house, claude):
    await house.add("Amazon", raw="AMZN MKTP", amount="30.00", ai_enriched=True)
    claude.files["Dish soap"] = "Home > Utilities"
    response = await _analyze(api)
    assert response.status_code == 200, response.text
    items = {i["description"]: i for i in response.json()["regular_orders"][0]["items"]}
    assert items["Dish soap"]["suggested_subcategory_id"] == str(house.ids["Home > Utilities"])
    assert items["Mystery thing"]["suggested_category_id"] is None


async def test_amazon_analysis_goes_on_without_claude(api, house, claude, monkeypatch):
    monkeypatch.setattr(settings, "CLAUDE_MODEL", "")
    await house.add("Amazon", raw="AMZN MKTP", amount="30.00", ai_enriched=True)
    response = await _analyze(api)
    assert response.status_code == 200
    (order,) = response.json()["regular_orders"]
    assert [i["suggested_category_id"] for i in order["items"]] == [None, None]


# ---------------------------------------------------------------------------
# Confirming a suggestion as it stands
# ---------------------------------------------------------------------------

async def _overspent_closed_month(house) -> uuid.UUID:
    """June closed $150 over, with nothing saved yet to cover it. July then put
    $100 aside. The $250 charge still carries only a suggestion."""
    dining = house.ids["Food > Dining"]
    now = datetime.now(timezone.utc)
    await house.save(
        *(Budget(category_id=house.ids["Food"], subcategory_id=dining, month=m, year=2026, amount=100)
          for m in (6, 7)),
        *(BudgetMonth(month=m, year=2026, settled_at=now) for m in (6, 7)),
        SavedBalance(subcategory_id=dining, balance=100),
        SavedBalanceEvent(
            subcategory_id=dining, delta=100, balance_after=100, month=7, year=2026,
            reason=SavedBalanceEvent.REASON_SURPLUS,
        ),
    )
    return await house.add(
        amount="250.00", when="2026-06-10", ai_enriched=True,
        ai_suggested_category_id=house.ids["Food"], ai_suggested_subcategory_id=dining,
    )


async def _balance(house) -> D:
    async with house.Session() as db:
        return await db.scalar(select(SavedBalance.balance))


async def test_confirming_a_suggestion_unchanged_leaves_the_saved_balance(api, house):
    txn_id = await _overspent_closed_month(house)
    response = await api.put(f"/transactions/{txn_id}", json={
        "category_id": str(house.ids["Food"]), "subcategory_id": str(house.ids["Food > Dining"]),
    })
    assert response.status_code == 200, response.text
    assert (await house.get(txn_id)).category_id == house.ids["Food"]
    assert await _balance(house) == D("100.00")


async def test_changing_it_still_settles_the_month_again(api, house):
    txn_id = await _overspent_closed_month(house)
    await api.put(f"/transactions/{txn_id}", json={
        "category_id": str(house.ids["Home"]), "subcategory_id": str(house.ids["Home > Rent"]),
    })
    # June is no longer over: its $100 cap is saved after all.
    assert await _balance(house) == D("200.00")



# ---------------------------------------------------------------------------
# Leaving a charge out of the budget
# ---------------------------------------------------------------------------

async def _closed_june(house, amount="30.47") -> uuid.UUID:
    """June closed with a $100 cap and one charge. Under the cap, it saved the
    rest. Over it, there was nothing saved yet to cover it, and $40 was saved
    later."""
    dining = house.ids["Food > Dining"]
    left = D(100) - D(amount)
    await house.save(
        Budget(category_id=house.ids["Food"], subcategory_id=dining, month=6, year=2026, amount=100),
        BudgetMonth(month=6, year=2026, settled_at=datetime.now(timezone.utc)),
        *(
            [
                SavedBalance(subcategory_id=dining, balance=left),
                SavedBalanceEvent(
                    subcategory_id=dining, delta=left, balance_after=left, month=6, year=2026,
                    reason=SavedBalanceEvent.REASON_SURPLUS,
                ),
            ]
            if left > 0 else [SavedBalance(subcategory_id=dining, balance=40)]
        ),
    )
    return await house.add(amount=amount, when="2026-06-10", filed="Food > Dining")


async def _events(house) -> int:
    return len(await house.all(SavedBalanceEvent))


async def test_excluding_a_charge_is_saved_and_shown(api, house):
    txn_id = await _closed_june(house)
    response = await api.patch(
        f"/transactions/{txn_id}/budget-exclusion", json={"budget_excluded": True}
    )
    assert response.status_code == 200, response.text
    shown = response.json()
    assert (shown["id"], shown["budget_excluded"], shown["budget_excluded_source"]) == (
        str(txn_id), True, "manual",
    )
    assert shown["category_name"] == "Food" and shown["subcategory_name"] == "Dining"
    assert shown["merchant_name"] == "Corner Cafe"  # what Sage reads from the answer
    txn = await house.get(txn_id)
    assert (txn.budget_excluded, txn.budget_excluded_source) == (True, "manual")
    assert datetime.fromisoformat(shown["updated_at"]) == txn.updated_at


async def test_excluding_and_including_again_puts_the_balance_back(api, house):
    txn_id = await _closed_june(house)
    assert await _balance(house) == D("69.53")
    await api.patch(f"/transactions/{txn_id}/budget-exclusion", json={"budget_excluded": True})
    assert await _balance(house) == D("100.00")  # June spent nothing after all
    response = await api.patch(
        f"/transactions/{txn_id}/budget-exclusion", json={"budget_excluded": False}
    )
    assert response.json()["budget_excluded"] is False
    assert await _balance(house) == D("69.53")


@pytest.mark.parametrize("excluded", [True, False])
async def test_asking_for_the_state_it_already_has_changes_nothing(api, house, excluded):
    """June's saved balance doesn't match what settling it again would give
    now: an overage nothing covered (not excluded), or a balance from before the
    exclusion (excluded). A request that changes nothing must leave it alone."""
    txn_id = await _closed_june(house, amount="150.00")
    async with house.Session() as db:
        (await db.get(Transaction, txn_id)).budget_excluded = excluded
        (await db.get(Transaction, txn_id)).budget_excluded_source = "manual"
        await db.commit()
    before, events = await house.get(txn_id), await _events(house)
    response = await api.patch(
        f"/transactions/{txn_id}/budget-exclusion", json={"budget_excluded": excluded}
    )
    assert response.status_code == 200, response.text
    assert response.json()["budget_excluded"] is excluded
    after = await house.get(txn_id)
    assert after.updated_at == before.updated_at
    assert await _balance(house) == D("40.00") and await _events(house) == events


async def test_a_manual_choice_overrides_a_rule(api, house):
    """A rule left it out; saying so by hand pins it, so the rules can't put it
    back, and the budget doesn't move."""
    txn_id = await _closed_june(house)
    async with house.Session() as db:
        txn = await db.get(Transaction, txn_id)
        txn.budget_excluded, txn.budget_excluded_source = True, "rule"
        await db.commit()
    balance, events = await _balance(house), await _events(house)
    response = await api.patch(
        f"/transactions/{txn_id}/budget-exclusion", json={"budget_excluded": True}
    )
    assert response.json()["budget_excluded_source"] == "manual"
    assert (await house.get(txn_id)).budget_excluded_source == "manual"
    assert await _balance(house) == balance and await _events(house) == events


async def test_excluding_an_unknown_transaction(api, house):
    response = await api.patch(
        f"/transactions/{uuid.uuid4()}/budget-exclusion", json={"budget_excluded": True}
    )
    assert response.status_code == 404


def test_the_status_route_is_not_taken_for_a_transaction_id():
    paths = [r.path for r in transactions.router.routes]
    assert paths.index("/transactions/enrich-status") < paths.index("/transactions/{transaction_id}")
