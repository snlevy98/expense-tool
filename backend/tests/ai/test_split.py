"""POST /transactions/{id}/split and /unsplit: one charge in parts, to the cent,
on Increment 33's contract (the bank's row is the last part), and its undo.

June is closed where a test is about money, as in test_review.py.
"""

import uuid
from decimal import Decimal

import pytest

from app.models.budget import Budget
from app.models.budget_month import BudgetMonth
from app.models.saved_balance import SavedBalance, SavedBalanceEvent
from app.models.transaction import Transaction
from tests.ai.test_review import api, balances, closed_june, events  # noqa: F401

D = Decimal


async def june_overage_never_drawn(house):
    """June's Dining went $80 over with nothing saved to cover it, so June's
    close drew nothing; July then saved $100. Settling June again would draw
    that old overage (test_review: the exception Levy accepted), so a change
    that leaves June's Dining spending as it was must not settle it at all.
    Returns the $30 charge still waiting, suggested as Dining."""
    from datetime import datetime, timezone

    dining = house.ids["Food > Dining"]
    await house.save(
        Budget(category_id=house.ids["Food"], subcategory_id=dining, month=6, year=2026, amount=100),
        BudgetMonth(month=6, year=2026, settled_at=datetime.now(timezone.utc)),
        SavedBalance(subcategory_id=dining, balance=100),
        SavedBalanceEvent(subcategory_id=dining, delta=100, balance_after=100, month=7, year=2026,
                          reason=SavedBalanceEvent.REASON_SURPLUS),
    )
    await house.add("Other Place", amount="150.00", when="2026-06-03", filed="Food > Dining")
    return await house.add(
        amount="30.00", when="2026-06-10", ai_enriched=True,
        ai_suggested_category_id=house.ids["Food"], ai_suggested_subcategory_id=dining,
        suggestion={"source": "claude", "categories": [
            {"id": str(house.ids["Food"]), "p": 0.8, "subs": [{"id": str(dining), "p": 0.9}]},
        ]},
    )


def part(house, name, amount=None):
    return {
        "category_id": str(house.ids[name.partition(" > ")[0]]),
        "subcategory_id": str(house.ids[name]),
        "amount": amount,
    }


async def split(api, txn_id, parts, amount, status=200, category=None):
    response = await api.post(f"/transactions/{txn_id}/split", json={
        "parts": parts,
        "expected": {"category_id": category, "subcategory_id": None, "amount": amount},
    })
    assert response.status_code == status, response.text
    return response.json()


async def rows_of(house, bank_id) -> list[Transaction]:
    return [
        t for t in await house.all(Transaction)
        if t.id == bank_id or t.split_parent_id == bank_id
    ]


async def unsplit(api, bank_id, result, **overrides):
    body = {
        "parts": [
            {k: p[k] for k in ("id", "amount", "category_id", "subcategory_id",
                               "transaction_date", "budget_excluded")}
            for p in result["parts"]
        ],
        "bank_amount": result["bank_amount"],
        **overrides,
    }
    response = await api.post(f"/transactions/{bank_id}/unsplit", json=body)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# The contract
# ---------------------------------------------------------------------------

async def test_the_bank_row_is_the_last_part_and_keeps_its_reference(api, house):
    txn_id = await house.add("Target", amount="86.12", external_reference="plaid-1",
                             suggestion={"source": "claude", "categories": []})
    result = await split(api, txn_id, [
        part(house, "Home > Utilities", "52.00"), part(house, "Food > Groceries"),
    ], "86.12")

    assert result["status"] == "split"
    assert result["bank_amount"] == "86.12"
    assert [p["bank"] for p in result["parts"]] == [False, True]
    bank = await house.get(txn_id)
    assert bank.external_reference == "plaid-1"
    assert bank.bank_amount == D("86.12") and bank.amount == D("34.12")
    assert bank.subcategory_id == house.ids["Food > Groceries"]
    assert bank.suggestion == {"source": "claude", "categories": []}  # kept for undo
    rows = await rows_of(house, txn_id)
    children = [r for r in rows if r.id != txn_id]
    assert [(c.amount, c.split_parent_id, c.external_reference) for c in children] == [
        (D("52.00"), txn_id, None)
    ]
    assert children[0].subcategory_id == house.ids["Home > Utilities"]
    assert sum(r.amount for r in rows) == D("86.12")


async def test_three_parts_add_up_to_the_cent(api, house):
    txn_id = await house.add(amount="100.00")
    await split(api, txn_id, [
        part(house, "Food > Dining", "33.33"), part(house, "Food > Groceries", "33.33"),
        part(house, "Home > Rent"),
    ], "100.00")
    rows = await rows_of(house, txn_id)
    assert sorted(r.amount for r in rows) == [D("33.33"), D("33.33"), D("33.34")]


async def test_a_refund_splits_into_refunds(api, house):
    txn_id = await house.add(amount="-40.00")
    await split(api, txn_id, [part(house, "Food > Dining", "-25.00"), part(house, "Home > Rent")],
                "-40.00")
    rows = await rows_of(house, txn_id)
    assert sorted(r.amount for r in rows) == [D("-25.00"), D("-15.00")]
    assert sum(r.amount for r in rows) == D("-40.00")


async def test_parts_copy_the_budget_exclusion(api, house):
    txn_id = await house.add(amount="20.00", budget_excluded=True, budget_excluded_source="manual")
    await split(api, txn_id, [part(house, "Food > Dining", "5.00"), part(house, "Home > Rent")],
                "20.00")
    rows = await rows_of(house, txn_id)
    assert {(r.budget_excluded, r.budget_excluded_source) for r in rows} == {(True, "manual")}


@pytest.mark.parametrize("amounts, total", [
    (["86.12"], "86.12"),        # nothing left for the last part
    (["90.00"], "86.12"),        # more than the charge
    (["0"], "86.12"),            # a part of nothing
    (["-5.00"], "86.12"),        # wrong sign
    (["5.00"], "-40.00"),        # a refund's part must be a refund
    (["10.001"], "86.12"),       # not whole cents
])
async def test_bad_amounts_are_refused_and_nothing_changes(api, house, amounts, total):
    txn_id = await house.add(amount=total)
    parts = [part(house, "Food > Dining", a) for a in amounts] + [part(house, "Home > Rent")]
    await split(api, txn_id, parts, total, status=422)
    (only,) = await rows_of(house, txn_id)
    assert only.amount == D(total) and only.bank_amount is None and only.category_id is None


async def test_the_last_part_takes_the_rest_so_it_has_no_amount(api, house):
    txn_id = await house.add(amount="10.00")
    await split(api, txn_id, [part(house, "Food > Dining", "5.00"), part(house, "Home > Rent", "5.00")],
                "10.00", status=422)
    await split(api, txn_id, [part(house, "Home > Rent")], "10.00", status=422)


async def test_an_already_split_transaction_and_its_parts_are_refused(api, house):
    txn_id = await house.add(amount="30.00")
    result = await split(api, txn_id, [part(house, "Food > Dining", "10.00"), part(house, "Home > Rent")],
                         "30.00")
    await split(api, txn_id, [part(house, "Food > Dining", "1.00"), part(house, "Home > Rent")],
                "20.00", status=422, category=str(house.ids["Home"]))
    child = result["parts"][0]["id"]
    await split(api, child, [part(house, "Food > Dining", "1.00"), part(house, "Home > Rent")],
                "10.00", status=422, category=str(house.ids["Food"]))
    assert len(await rows_of(house, txn_id)) == 2


async def test_an_itemized_amazon_charge_is_refused(api, house):
    txn_id = await house.add("Amazon", amount="30.00", bank_amount=D("32.00"))
    await split(api, txn_id, [part(house, "Food > Dining", "10.00"), part(house, "Home > Rent")],
                "30.00", status=422)


async def test_a_transaction_changed_since_is_reported_not_split(api, house):
    filed = await house.add(amount="30.00", filed="Food > Dining")
    moved = await house.add(amount="31.00")
    parts = [part(house, "Food > Dining", "10.00"), part(house, "Home > Rent")]
    assert (await split(api, filed, parts, "30.00"))["status"] == "changed"
    result = await split(api, moved, parts, "30.00")
    assert result["status"] == "changed" and result["current"]["amount"] == "31.00"
    assert (await split(api, uuid.uuid4(), parts, "30.00"))["status"] == "missing"
    assert len(await house.all(Transaction)) == 2


# ---------------------------------------------------------------------------
# Money in a closed month
# ---------------------------------------------------------------------------

async def test_a_split_resettles_a_closed_month_and_undo_puts_it_back(api, house):
    txn_id = await closed_june(house)  # $30, suggested Food > Dining
    result = await split(api, txn_id, [part(house, "Home > Rent", "12.00"), part(house, "Food > Dining")],
                         "30.00")
    # Dining spent $18 instead of $30; Rent spent $12.
    assert await balances(house) == {"Food > Dining": D(82), "Home > Rent": D(88)}

    assert (await unsplit(api, txn_id, result))["status"] == "unsplit"
    assert await balances(house) == {"Food > Dining": D(70), "Home > Rent": D(100)}
    (bank,) = await rows_of(house, txn_id)
    assert bank.amount == D("30.00") and bank.bank_amount is None and bank.category_id is None
    assert bank.suggestion["source"] == "claude"


async def test_parts_that_stay_in_one_subcategory_settle_nothing(api, house):
    txn_id = await closed_june(house)
    before = await events(house)
    result = await split(api, txn_id, [part(house, "Food > Dining", "10.00"), part(house, "Food > Dining")],
                         "30.00")
    assert await events(house) == before
    await unsplit(api, txn_id, result)
    assert await events(house) == before


async def test_a_split_that_moves_nothing_leaves_an_old_overage_alone(api, house):
    txn_id = await june_overage_never_drawn(house)
    result = await split(api, txn_id, [part(house, "Food > Dining", "10.00"), part(house, "Food > Dining")],
                         "30.00")
    assert await balances(house) == {"Food > Dining": D(100)}
    await unsplit(api, txn_id, result)
    assert await balances(house) == {"Food > Dining": D(100)}


# ---------------------------------------------------------------------------
# Undo refuses when anything changed
# ---------------------------------------------------------------------------

async def _change(house, txn_id, **fields):
    async with house.Session() as db:
        row = await db.get(Transaction, uuid.UUID(str(txn_id)))
        for key, value in fields.items():
            setattr(row, key, value)
        await db.commit()


@pytest.mark.parametrize("which, fields", [
    ("part", {"subcategory_id": "Food > Groceries"}),
    ("part", {"amount": D("11.00")}),
    ("bank", {"amount": D("21.00")}),
    ("bank", {"bank_amount": D("33.00")}),
    ("bank", {"budget_excluded": True}),
])
async def test_undo_refuses_after_any_change(api, house, which, fields):
    txn_id = await house.add(amount="30.00")
    result = await split(api, txn_id, [part(house, "Food > Dining", "10.00"), part(house, "Home > Rent")],
                         "30.00")
    target = txn_id if which == "bank" else result["parts"][0]["id"]
    if "subcategory_id" in fields:
        fields = {"subcategory_id": house.ids[fields["subcategory_id"]]}
    await _change(house, target, **fields)

    answer = await unsplit(api, txn_id, result)
    assert answer["status"] == "changed" and answer["changed"] == [str(target)]
    assert len(await rows_of(house, txn_id)) == 2


async def test_undo_refuses_when_a_part_is_missing_or_extra(api, house):
    txn_id = await house.add(amount="30.00")
    result = await split(api, txn_id, [part(house, "Food > Dining", "10.00"), part(house, "Home > Rent")],
                         "30.00")
    async with house.Session() as db:
        await db.delete(await db.get(Transaction, uuid.UUID(result["parts"][0]["id"])))
        await db.commit()
    assert (await unsplit(api, txn_id, result))["status"] == "changed"


async def test_undo_of_a_gone_charge_is_missing(api, house):
    txn_id = await house.add(amount="30.00")
    result = await split(api, txn_id, [part(house, "Food > Dining", "10.00"), part(house, "Home > Rent")],
                         "30.00")
    async with house.Session() as db:
        for row in await rows_of(house, txn_id):
            await db.delete(await db.get(Transaction, row.id))
        await db.commit()
    assert (await unsplit(api, txn_id, result))["status"] == "missing"


# ---------------------------------------------------------------------------
# Rename and note, through the existing PUT
# ---------------------------------------------------------------------------

async def test_put_sets_and_clears_a_note_and_renames(api, house):
    txn_id = await house.add("TGT 0001", amount="5.00")
    response = await api.put(f"/transactions/{txn_id}", json={"merchant_name": "  Target  Home ",
                                                              "note": "paper towels"})
    assert response.status_code == 200, response.text
    assert response.json()["note"] == "paper towels"
    txn = await house.get(txn_id)
    assert (txn.merchant_name, txn.note) == ("Target Home", "paper towels")
    await api.put(f"/transactions/{txn_id}", json={"note": "   "})
    assert (await house.get(txn_id)).note is None


@pytest.mark.parametrize("body", [
    {"merchant_name": "x" * 201},
    {"merchant_name": "   "},
    {"note": "x" * 501},
])
async def test_put_refuses_names_and_notes_that_dont_fit(api, house, body):
    txn_id = await house.add("Target", amount="5.00")
    response = await api.put(f"/transactions/{txn_id}", json=body)
    assert response.status_code == 422
    txn = await house.get(txn_id)
    assert (txn.merchant_name, txn.note) == ("Target", None)
