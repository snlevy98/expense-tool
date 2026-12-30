"""Merchant rules: a rule makes a merchant's waiting charges sure, so Sage shows
them in Ready, and never files one by itself.

June is closed where a test is about money: an unreviewed charge counts under
its suggestion, so giving it a rule's pick moves money between subcategories,
and a closed month is settled again by the tracker's own rule.
"""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.category import Category
from app.models.merchant_rule import MerchantRule
from app.models.saved_balance import SavedBalanceEvent
from app.models.subcategory import Subcategory
from app.models.transaction import Transaction
from app.routers import merchant_rules as rules_router
from app.services import enrichment_service, merchant_rules
from tests.ai.conftest import stopped
from tests.ai.test_review import api, balances, closed_june, events  # noqa: F401
from tests.ai.test_split import june_overage_never_drawn

D = Decimal


@pytest.fixture(autouse=True)
def no_background_runs(monkeypatch):
    async def _noop():
        return None

    monkeypatch.setattr(rules_router, "run_background_enrichment", _noop)


def pair(house, name):
    return {
        "category_id": str(house.ids[name.partition(" > ")[0]]),
        "subcategory_id": str(house.ids[name]),
    }


NONE = {"category_id": None, "subcategory_id": None}


async def make(api, house, merchant, name, file=None, expected=NONE, status=200):
    body = {"merchant_name": merchant, **pair(house, name)}
    if file is not None:
        body["file"] = {"transaction_id": str(file), "expected": expected}
    response = await api.post("/merchant-rules", json=body)
    assert response.status_code == status, response.text
    return response.json()


def claude_said(house, name, p=0.7):
    cat, sub = house.ids[name.partition(" > ")[0]], house.ids[name]
    return {
        "ai_enriched": True,
        "ai_suggested_category_id": cat,
        "ai_suggested_subcategory_id": sub,
        "suggestion": {"source": "claude", "categories": [
            {"id": str(cat), "p": p, "subs": [{"id": str(sub), "p": 0.8}]},
        ]},
    }


# ---------------------------------------------------------------------------
# The key
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["Corner Cafe", "  corner   CAFE ", "CORNER\tCafe"])
def test_the_key_ignores_case_and_spacing(name):
    assert merchant_rules.merchant_key(name) == "corner cafe"


# ---------------------------------------------------------------------------
# Making a rule
# ---------------------------------------------------------------------------

async def test_a_rule_makes_waiting_charges_sure_and_files_none_of_them(api, house):
    picked = await house.add("Corner Cafe", when="2026-11-01", **claude_said(house, "Travel > Trips"))
    others = [
        await house.add("corner  cafe", when="2026-11-02", **claude_said(house, "Travel > Trips")),
        await house.add("Corner Cafe", when="2026-11-03"),  # nothing suggested yet
    ]
    elsewhere = await house.add("Big Grocer", when="2026-11-04", **claude_said(house, "Travel > Trips"))
    filed = await house.add("Corner Cafe", when="2026-11-05", filed="Home > Rent")

    result = await make(api, house, "Corner Cafe", "Food > Dining", file=picked)

    assert result["applied"] == 2
    assert result["file"]["status"] == "filed"
    assert result["replaced"] is None
    assert (await house.get(picked)).subcategory_id == house.ids["Food > Dining"]
    for txn_id in others:
        txn = await house.get(txn_id)
        assert txn.category_id is None and txn.subcategory_id is None  # never filed
        assert txn.suggestion_sure is True
        assert txn.ai_suggested_subcategory_id == house.ids["Food > Dining"]
        assert txn.suggestion["source"] == "rule"
        assert txn.suggestion["categories"][0]["rule"] is True
    assert (await house.get(elsewhere)).suggestion_sure is False
    assert (await house.get(filed)).subcategory_id == house.ids["Home > Rent"]


async def test_without_a_file_nothing_at_all_is_filed(api, house):
    ids = [await house.add("Corner Cafe", when=f"2026-11-0{d}") for d in (1, 2, 3)]
    result = await make(api, house, "Corner Cafe", "Food > Dining")
    assert result["file"] is None and result["applied"] == 3
    for txn_id in ids:
        assert (await house.get(txn_id)).category_id is None


async def test_the_earlier_suggestion_is_kept_underneath(api, house):
    txn_id = await house.add("Corner Cafe", when="2026-11-02", **claude_said(house, "Travel > Trips"))
    before = await house.get(txn_id)
    await make(api, house, "Corner Cafe", "Food > Dining")
    stored = (await house.get(txn_id)).suggestion
    assert stored["under"] == before.suggestion
    assert stored["under_ids"] == {
        "category_id": str(house.ids["Travel"]), "subcategory_id": str(house.ids["Travel > Trips"]),
    }
    # Claude's choice is still offered, after the rule's.
    assert [c["id"] for c in stored["categories"]] == [
        str(house.ids["Food"]), str(house.ids["Travel"]),
    ]


async def test_a_new_pick_replaces_the_rule_and_reapplies_it(api, house):
    txn_id = await house.add("Corner Cafe", when="2026-11-02", **claude_said(house, "Travel > Trips"))
    first = await make(api, house, "Corner Cafe", "Food > Dining")
    second = await make(api, house, "corner cafe", "Food > Groceries")
    assert second["rule"]["id"] == first["rule"]["id"]
    assert second["replaced"] == pair(house, "Food > Dining")
    txn = await house.get(txn_id)
    assert txn.ai_suggested_subcategory_id == house.ids["Food > Groceries"]
    # What was underneath is still Claude's, not the first rule's.
    assert txn.suggestion["under"]["source"] == "claude"
    assert len(await house.all(MerchantRule)) == 1


async def test_a_renamed_transaction_refuses_the_whole_request(api, house):
    txn_id = await house.add("Corner Cafe Downtown", when="2026-11-02")
    other = await house.add("Corner Cafe", when="2026-11-03")
    await make(api, house, "Corner Cafe", "Food > Dining", file=txn_id, status=409)
    assert (await house.get(txn_id)).category_id is None
    assert (await house.get(other)).suggestion_sure is False
    assert await house.all(MerchantRule) == []


@pytest.mark.parametrize("merchant", ["Amazon", "   ", "amazon "])
async def test_amazon_and_blank_names_are_refused(api, house, merchant):
    response = await api.post(
        "/merchant-rules", json={"merchant_name": merchant, **pair(house, "Food > Dining")}
    )
    assert response.status_code == 422


async def test_a_subcategory_of_another_category_is_refused(api, house):
    body = {"merchant_name": "Corner Cafe", **pair(house, "Food > Dining")}
    body["subcategory_id"] = str(house.ids["Home > Rent"])
    assert (await api.post("/merchant-rules", json=body)).status_code == 422


async def test_an_already_filed_pick_is_reported_and_the_rule_still_made(api, house):
    txn_id = await house.add("Corner Cafe", when="2026-11-02", filed="Home > Rent")
    result = await make(api, house, "Corner Cafe", "Food > Dining", file=txn_id)
    assert result["file"]["status"] == "changed"
    assert (await house.get(txn_id)).subcategory_id == house.ids["Home > Rent"]
    assert len(await house.all(MerchantRule)) == 1


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------

async def test_a_rule_that_agrees_with_the_suggestion_settles_nothing(api, house):
    await closed_june(house)  # a $30 charge suggested as Food > Dining
    before = await events(house)
    await make(api, house, "Corner Cafe", "Food > Dining")
    assert await events(house) == before
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(100)}


async def test_a_rule_that_agrees_leaves_an_old_overage_alone(api, house):
    txn_id = await june_overage_never_drawn(house)
    made = await make(api, house, "Corner Cafe", "Food > Dining")
    assert (await house.get(txn_id)).suggestion_sure is True
    assert await balances(house) == {"Food > Dining": D(100)}
    await api.delete(f"/merchant-rules/{made['rule']['id']}")
    assert await balances(house) == {"Food > Dining": D(100)}


async def test_a_rule_that_disagrees_moves_closed_month_money_and_undo_puts_it_back(api, house):
    txn_id = await closed_june(house)
    made = await make(api, house, "Corner Cafe", "Home > Rent")
    assert (await house.get(txn_id)).category_id is None
    assert await balances(house) == {"Food > Dining": D(100), "Home > Rent": D(70)}

    response = await api.post(
        f"/merchant-rules/{made['rule']['id']}/undo",
        json={"expected": pair(house, "Home > Rent")},
    )
    assert response.json()["rule"] == "deleted"
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(100)}


async def test_deleting_a_rule_puts_money_back_too(api, house):
    txn_id = await closed_june(house)
    made = await make(api, house, "Corner Cafe", "Home > Rent")
    response = await api.delete(f"/merchant-rules/{made['rule']['id']}")
    assert response.status_code == 200
    assert response.json()["reverted"] == 1
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(100)}
    txn = await house.get(txn_id)
    assert txn.suggestion["source"] == "claude" and txn.suggestion_sure is False


# ---------------------------------------------------------------------------
# Deleting a rule
# ---------------------------------------------------------------------------

async def test_deleting_gives_back_exactly_what_was_there(api, house):
    suggested = await house.add("Corner Cafe", when="2026-11-02", **claude_said(house, "Travel > Trips"))
    legacy = await house.add(
        "Corner Cafe", when="2026-11-03", ai_enriched=True,
        ai_suggested_category_id=house.ids["Travel"],
        ai_suggested_subcategory_id=house.ids["Travel > Other"],
    )
    nothing = await house.add("Corner Cafe", when="2026-11-04", ai_enriched=True)
    confirmed_later = await house.add("Corner Cafe", when="2026-11-05")
    before = {t: await house.get(t) for t in (suggested, legacy)}

    made = await make(api, house, "Corner Cafe", "Food > Dining")
    # One of them is confirmed in Ready meanwhile: deleting the rule leaves it filed.
    async with house.Session() as db:
        txn = await db.get(Transaction, confirmed_later)
        txn.category_id, txn.subcategory_id = house.ids["Food"], house.ids["Food > Dining"]
        await db.commit()

    result = (await api.delete(f"/merchant-rules/{made['rule']['id']}")).json()

    assert (result["reverted"], result["requeued"]) == (3, 1)
    for txn_id, was in before.items():
        now = await house.get(txn_id)
        assert now.suggestion == was.suggestion
        assert now.ai_suggested_subcategory_id == was.ai_suggested_subcategory_id
        assert now.suggestion_sure is False
    gone = await house.get(nothing)
    assert gone.suggestion is None and gone.ai_enriched is False  # asked about again
    assert (await house.get(confirmed_later)).subcategory_id == house.ids["Food > Dining"]
    assert await house.all(MerchantRule) == []


async def test_deleting_an_unknown_rule_is_404(api, house):
    assert (await api.delete(f"/merchant-rules/{uuid.uuid4()}")).status_code == 404


# ---------------------------------------------------------------------------
# Undoing a create
# ---------------------------------------------------------------------------

async def test_undo_unfiles_the_pick_and_restores_a_replaced_rule(api, house):
    waiting = await house.add("Corner Cafe", when="2026-11-02")
    await make(api, house, "Corner Cafe", "Food > Dining")
    picked = await house.add("Corner Cafe", when="2026-11-03")
    made = await make(api, house, "Corner Cafe", "Food > Groceries", file=picked)

    response = await api.post(f"/merchant-rules/{made['rule']['id']}/undo", json={
        "expected": pair(house, "Food > Groceries"),
        "restore": made["replaced"],
        "unfile": {"transaction_id": str(picked), "expected": pair(house, "Food > Groceries")},
    })
    result = response.json()
    assert result["rule"] == "restored" and result["unfile"]["status"] == "filed"
    (rule,) = await house.all(MerchantRule)
    assert rule.subcategory_id == house.ids["Food > Dining"]
    assert (await house.get(waiting)).ai_suggested_subcategory_id == house.ids["Food > Dining"]
    assert (await house.get(picked)).category_id is None


async def test_undo_leaves_a_rule_that_was_changed_since(api, house):
    picked = await house.add("Corner Cafe", when="2026-11-03")
    made = await make(api, house, "Corner Cafe", "Food > Dining", file=picked)
    await make(api, house, "Corner Cafe", "Food > Groceries")
    result = (await api.post(f"/merchant-rules/{made['rule']['id']}/undo", json={
        "expected": pair(house, "Food > Dining"),
        "unfile": {"transaction_id": str(picked), "expected": pair(house, "Food > Dining")},
    })).json()
    assert result["rule"] == "changed"
    assert result["unfile"]["status"] == "filed"
    (rule,) = await house.all(MerchantRule)
    assert rule.subcategory_id == house.ids["Food > Groceries"]


async def test_undo_leaves_a_refiled_pick(api, house):
    picked = await house.add("Corner Cafe", when="2026-11-03")
    made = await make(api, house, "Corner Cafe", "Food > Dining", file=picked)
    async with house.Session() as db:
        row = await db.get(Transaction, picked)
        row.category_id, row.subcategory_id = house.ids["Home"], house.ids["Home > Rent"]
        await db.commit()
    result = (await api.post(f"/merchant-rules/{made['rule']['id']}/undo", json={
        "expected": pair(house, "Food > Dining"),
        "unfile": {"transaction_id": str(picked), "expected": pair(house, "Food > Dining")},
    })).json()
    assert result["rule"] == "deleted" and result["unfile"]["status"] == "changed"
    assert (await house.get(picked)).subcategory_id == house.ids["Home > Rent"]


# ---------------------------------------------------------------------------
# Switched off
# ---------------------------------------------------------------------------

async def test_a_switched_off_rule_is_listed_as_inactive_and_not_applied(api, house):
    await make(api, house, "Corner Cafe", "Food > Dining")
    async with house.Session() as db:
        (await db.get(Subcategory, house.ids["Food > Dining"])).is_active = False
        await db.commit()
    listed = (await api.get("/merchant-rules")).json()
    assert [r["active"] for r in listed] == [False]
    async with house.Session() as db:
        assert await merchant_rules.active_rules_by_key(db) == {}


async def test_deleting_the_category_takes_the_rule_with_it(api, house):
    await make(api, house, "Corner Cafe", "Food > Dining")
    assert (await api.delete(f"/categories/{house.ids['Food']}")).status_code == 204
    assert await house.all(MerchantRule) == []


# ---------------------------------------------------------------------------
# Enrichment
# ---------------------------------------------------------------------------

async def _rule(house, merchant, name):
    async with house.Session() as db:
        db.add(MerchantRule(
            merchant_key=merchant_rules.merchant_key(merchant), merchant_name=merchant,
            category_id=house.ids[name.partition(" > ")[0]], subcategory_id=house.ids[name],
        ))
        await db.commit()


async def test_enrichment_applies_a_rule_to_the_cleaned_name(claude, house):
    await house.history()
    await _rule(house, "Corner Cafe", "Food > Groceries")
    claude.names["CORNER CAFE #12 AUSTIN"] = "Corner Cafe"
    claude.files["Corner Cafe"] = "Travel > Trips"
    txn_id = await house.add("CORNER CAFE #12", raw="CORNER CAFE #12 AUSTIN")

    await enrichment_service.run_background_enrichment()

    txn = await house.get(txn_id)
    assert txn.merchant_name == "Corner Cafe"
    assert txn.category_id is None  # never filed
    assert txn.suggestion_sure is True
    assert txn.ai_suggested_subcategory_id == house.ids["Food > Groceries"]
    # Claude was still asked, and its answer is kept underneath.
    assert txn.suggestion["under"]["source"] == "claude"
    assert txn.suggestion["under_ids"]["subcategory_id"] == str(house.ids["Travel > Trips"])


async def test_with_claude_stopped_a_rule_row_still_settles(claude, house, monkeypatch):
    await house.history()
    await _rule(house, "Corner Cafe", "Food > Dining")

    def refuse(question):
        raise stopped()

    claude.hook = refuse
    ruled = await house.add("Corner Cafe")
    other = await house.add("Somewhere New")

    await enrichment_service.run_background_enrichment()

    txn = await house.get(ruled)
    assert txn.suggestion_sure is True and txn.category_id is None and txn.ai_enriched is True
    assert txn.suggestion["under"] is None and txn.enrich_attempts == 0
    assert (await house.get(other)).ai_enriched is False


async def test_enrichment_ignores_a_switched_off_rule(claude, house):
    await house.history()
    await _rule(house, "Corner Cafe", "Food > Groceries")
    async with house.Session() as db:
        (await db.get(Category, house.ids["Food"])).is_active = False
        await db.commit()
    claude.files["Corner Cafe"] = "Travel > Trips"
    txn_id = await house.add("Corner Cafe")
    await enrichment_service.run_background_enrichment()
    txn = await house.get(txn_id)
    assert txn.suggestion["source"] == "claude" and txn.suggestion_sure is False


async def test_a_rule_made_while_a_row_waits_survives_enrichment(api, claude, house):
    await house.history()
    claude.files["Corner Cafe"] = "Travel > Trips"
    txn_id = await house.add("Corner Cafe")  # waiting for enrichment
    await make(api, house, "Corner Cafe", "Food > Groceries")
    assert (await house.get(txn_id)).ai_enriched is False  # its name still gets cleaned

    await enrichment_service.run_background_enrichment()

    txn = await house.get(txn_id)
    assert txn.ai_suggested_subcategory_id == house.ids["Food > Groceries"]
    assert txn.suggestion_sure is True and txn.category_id is None
    assert txn.suggestion["under"]["source"] == "claude"


async def test_no_rule_files_anything_in_a_whole_run(api, claude, house):
    """The promise, end to end: rules made, enrichment run, and still only the
    one transaction the person picked has a category."""
    await house.history()
    filed_before = {t.id for t in await house.all(Transaction) if t.category_id is not None}
    picked = await house.add("Corner Cafe", when="2026-11-01")
    for day in range(2, 6):
        await house.add("Corner Cafe", when=f"2026-11-0{day}")
    await house.add("Big Grocer", when="2026-11-06")
    await make(api, house, "Corner Cafe", "Food > Dining", file=picked)
    await make(api, house, "Big Grocer", "Food > Groceries")
    await enrichment_service.run_background_enrichment()

    filed_now = {t.id for t in await house.all(Transaction) if t.category_id is not None}
    assert filed_now - filed_before == {picked}
    sure = [t for t in await house.all(Transaction) if t.suggestion_sure]
    assert len(sure) == 5


async def test_saved_balance_events_only_for_pairs_that_moved(api, house):
    await closed_june(house)
    await make(api, house, "Corner Cafe", "Home > Rent")
    async with house.Session() as db:
        rows = (await db.execute(select(SavedBalanceEvent.subcategory_id, SavedBalanceEvent.reason)
                                 .where(SavedBalanceEvent.reason == SavedBalanceEvent.REASON_RECOMPUTE))).all()
    assert {house.name_of(r[0]) for r in rows} == {"Food > Dining", "Home > Rent"}
