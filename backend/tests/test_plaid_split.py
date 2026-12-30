"""
A split (itemized) charge under Plaid sync: the rows must always add up to what
the bank charged, however the bank later changes or removes that charge.
"""

import asyncio
import datetime
import time
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.account import Account
from app.models.plaid_item import PlaidItem
from app.models.saved_balance import SavedBalance
from app.models.transaction import Transaction
from app.routers import amazon
from app.services import budget_lifecycle, plaid_service
from tests.conftest import TEST_DATABASE_URL

DAY = datetime.date(2026, 3, 10)


def _bank(ref, amount, day=DAY, account="plaid-acct-split", pending=False):
    return SimpleNamespace(
        transaction_id=ref,
        account_id=account,
        amount=float(amount),
        date=day,
        name="AMAZON MKTPL",
        merchant_name="Amazon",
        original_description=f"AMAZON.COM*{ref}",
        pending=pending,
    )


@pytest.fixture(autouse=True)
def no_background_tasks(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(plaid_service, "run_background_enrichment", _noop)
    monkeypatch.setattr(plaid_service, "_detect_recurring_by_ids", _noop)
    monkeypatch.setattr(plaid_service.settings, "PLAID_SYNC_START_DATE", "")


@pytest.fixture
async def linked(db_session):
    # The app's sessions do not autoflush; a test that did would hide a
    # missing flush in the code under test.
    db_session.sync_session.autoflush = False
    item = PlaidItem(
        id=uuid.uuid4(), item_id=f"split-{uuid.uuid4().hex[:8]}",
        access_token="tok", institution_name="Split Bank",
    )
    db_session.add(item)
    await db_session.flush()
    account = Account(
        id=uuid.uuid4(), name="Split Card", type="credit card",
        institution="Split Bank", plaid_item_id=item.id,
        plaid_account_id="plaid-acct-split",
    )
    db_session.add(account)
    await db_session.flush()
    return item, account


async def _sync(db, item, added=(), modified=(), removed=()):
    return await plaid_service._apply_sync_updates(
        db, item, list(added), list(modified),
        [SimpleNamespace(transaction_id=r) for r in removed],
        final_cursor="c",
    )


async def _rows(db, account):
    result = await db.execute(
        select(Transaction)
        .where(Transaction.account_id == account.id)
        .order_by(Transaction.amount)
        .execution_options(populate_existing=True)
    )
    return result.scalars().all()


async def _itemize(db, parent, prices, category=None, sub=None):
    await amazon.itemize_orders(
        amazon.ItemizeRequest(orders=[
            amazon.ItemizeOrderIn(
                parent_transaction_id=parent.id,
                order_id="111-222",
                items=[
                    amazon.ItemizeItemIn(
                        description=f"Item {p}",
                        price=Decimal(p),
                        category_id=category.id if category else None,
                        subcategory_id=sub.id if sub else None,
                    )
                    for p in prices
                ],
            )
        ]),
        db=db,
        auth={},
    )


async def _split_charge(db, linked, charge="32.00", prices=("10.00", "20.00"), **kw):
    """A synced $32 charge split into $10 + $20 of items and $2 of tax."""
    item, account = linked
    await _sync(db, item, added=[_bank("charge", charge)])
    (parent,) = await _rows(db, account)
    await _itemize(db, parent, prices, **kw)
    return item, account, parent


def _total(rows):
    return sum((r.amount for r in rows), Decimal("0"))


async def test_itemize_records_the_charge_and_links_the_items(db_session, linked):
    _, account, parent = await _split_charge(db_session, linked)

    rows = await _rows(db_session, account)
    assert parent.bank_amount == Decimal("32.00")
    assert parent.amount == Decimal("2.00")
    children = [r for r in rows if r.id != parent.id]
    assert {c.split_parent_id for c in children} == {parent.id}
    assert all(c.bank_amount is None for c in children)
    assert _total(rows) == Decimal("32.00")


async def test_splitting_an_item_again_stays_tied_to_the_charge(db_session, linked):
    _, account, parent = await _split_charge(db_session, linked)
    twenty = next(r for r in await _rows(db_session, account) if r.amount == Decimal("20.00"))

    await _itemize(db_session, twenty, ["5.00"])

    rows = await _rows(db_session, account)
    assert {r.split_parent_id for r in rows if r.id != parent.id} == {parent.id}
    assert [r.bank_amount for r in rows if r.id != parent.id] == [None, None, None]
    assert _total(rows) == Decimal("32.00")


async def test_modified_with_the_same_amount_changes_nothing(db_session, linked):
    item, account, parent = await _split_charge(db_session, linked)

    result = await _sync(db_session, item, modified=[_bank("charge", "32.00")])

    rows = await _rows(db_session, account)
    assert result["modified"] == 1
    assert _total(rows) == Decimal("32.00")
    assert parent.amount == Decimal("2.00")
    assert parent.raw_description == "Amazon Order Taxes/Fees - 111-222"


@pytest.mark.parametrize(
    "new_amount, remainder", [("35.50", "5.50"), ("30.00", "0.00"), ("25.00", "-5.00")]
)
async def test_modified_amount_lands_on_the_remainder(
    db_session, linked, new_amount, remainder
):
    item, account, parent = await _split_charge(db_session, linked)

    await _sync(db_session, item, modified=[_bank("charge", new_amount)])
    # The same news twice must not count twice.
    await _sync(db_session, item, modified=[_bank("charge", new_amount)])

    rows = await _rows(db_session, account)
    assert _total(rows) == Decimal(new_amount)
    assert parent.amount == Decimal(remainder)
    assert parent.bank_amount == Decimal(new_amount)


async def test_modified_date_moves_the_split_but_not_a_hand_dated_item(
    db_session, linked
):
    item, account, parent = await _split_charge(db_session, linked)
    ten = next(r for r in await _rows(db_session, account) if r.amount == Decimal("10.00"))
    ten.transaction_date = datetime.date(2026, 3, 1)
    await db_session.flush()

    await _sync(
        db_session, item,
        modified=[_bank("charge", "32.00", day=datetime.date(2026, 3, 11))],
    )

    dates = {r.amount: r.transaction_date for r in await _rows(db_session, account)}
    assert dates[Decimal("2.00")] == datetime.date(2026, 3, 11)
    assert dates[Decimal("20.00")] == datetime.date(2026, 3, 11)
    assert dates[Decimal("10.00")] == datetime.date(2026, 3, 1)


async def test_removed_takes_the_items_with_it(db_session, linked):
    item, account, _ = await _split_charge(db_session, linked)

    result = await _sync(db_session, item, removed=["charge"])

    assert result["removed"] == 1
    assert await _rows(db_session, account) == []


async def test_reissued_charge_keeps_its_split(db_session, linked):
    item, account, parent = await _split_charge(db_session, linked)

    result = await _sync(
        db_session, item,
        added=[_bank("charge-2", "32.00", day=datetime.date(2026, 3, 12))],
        removed=["charge"],
    )

    rows = await _rows(db_session, account)
    assert (result["added"], result["removed"], result["modified"]) == (0, 0, 1)
    assert len(rows) == 3
    assert _total(rows) == Decimal("32.00")
    assert parent.external_reference == "charge-2"
    assert {r.transaction_date for r in rows} == {datetime.date(2026, 3, 12)}

    # and the new id is the one later changes arrive under
    await _sync(db_session, item, modified=[_bank("charge-2", "33.00")])
    assert _total(await _rows(db_session, account)) == Decimal("33.00")


@pytest.mark.parametrize(
    "replacement",
    [
        _bank("other", "31.99"),
        _bank("other", "32.00", day=datetime.date(2026, 3, 16)),
    ],
    ids=["another amount", "outside the window"],
)
async def test_removed_with_an_unrelated_add_does_not_keep_the_split(
    db_session, linked, replacement
):
    item, account, _ = await _split_charge(db_session, linked)

    result = await _sync(db_session, item, added=[replacement], removed=["charge"])

    rows = await _rows(db_session, account)
    assert (result["added"], result["removed"]) == (1, 1)
    assert [r.external_reference for r in rows] == ["other"]
    assert _total(rows) == Decimal(str(replacement.amount)).quantize(Decimal("0.01"))


async def test_one_new_charge_replaces_only_one_removed_split(db_session, linked):
    item, account = linked
    await _sync(db_session, item, added=[_bank("a", "32.00"), _bank("b", "32.00")])
    for parent in await _rows(db_session, account):
        await _itemize(db_session, parent, ["30.00"])

    await _sync(db_session, item, added=[_bank("c", "32.00")], removed=["a", "b"])

    rows = await _rows(db_session, account)
    assert _total(rows) == Decimal("32.00")
    assert len(rows) == 2


async def test_unsplit_rows_behave_as_before(db_session, linked):
    item, account = linked
    await _sync(db_session, item, added=[_bank("plain", "12.00"), _bank("gone", "7.00")])

    result = await _sync(
        db_session, item,
        added=[_bank("new", "7.00")],
        modified=[_bank("plain", "14.00")],
        removed=["gone"],
    )

    rows = {r.external_reference: r for r in await _rows(db_session, account)}
    assert (result["added"], result["modified"], result["removed"]) == (1, 1, 1)
    assert set(rows) == {"plain", "new"}
    assert rows["plain"].amount == Decimal("14.00")
    assert rows["plain"].raw_description == "AMAZON.COM*plain"


async def test_removing_a_split_resettles_a_closed_month(
    db_session, linked, make_category, make_subcategory, make_budget, make_budget_month
):
    category = await make_category()
    sub = await make_subcategory(category)
    await make_budget_month(3, 2026)
    await make_budget(category, sub, 3, 2026, Decimal("100.00"))
    item, _, _ = await _split_charge(db_session, linked, category=category, sub=sub)
    await budget_lifecycle.settle_month(db_session, 3, 2026)

    async def saved():
        result = await db_session.execute(
            select(SavedBalance.balance).where(SavedBalance.subcategory_id == sub.id)
        )
        return result.scalar_one()

    assert await saved() == Decimal("70.00")  # 100 less the $30 of items

    await _sync(db_session, item, removed=["charge"])

    assert await saved() == Decimal("100.00")


async def test_deleting_the_remainder_by_hand_leaves_the_items(db_session, linked):
    _, account, parent = await _split_charge(db_session, linked)

    await db_session.delete(parent)
    await db_session.flush()

    rows = await _rows(db_session, account)
    assert len(rows) == 2
    assert {r.split_parent_id for r in rows} == {None}


async def test_two_syncs_at_once_add_each_transaction_once(monkeypatch, _migrate_test_db):
    """Real commits on two connections: without the row lock both read the same
    cursor and both insert."""

    class SlowPlaid:
        def transactions_sync(self, request):
            time.sleep(0.3)
            fresh = not request.to_dict().get("cursor")
            return SimpleNamespace(
                added=[_bank("once", "9.00", account="plaid-acct-race")] if fresh else [],
                modified=[], removed=[], next_cursor="after", has_more=False,
            )

    monkeypatch.setattr(plaid_service, "get_client", lambda: SlowPlaid())
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    item_id, account_id = uuid.uuid4(), uuid.uuid4()
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            db.add(PlaidItem(
                id=item_id, item_id=f"race-{item_id.hex[:8]}",
                access_token="tok", institution_name="Race Bank",
            ))
            await db.flush()
            db.add(Account(
                id=account_id, name="Race Card", type="credit card",
                institution="Race Bank", plaid_item_id=item_id,
                plaid_account_id="plaid-acct-race",
            ))
            await db.commit()

        async def run():
            async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as db:
                item = await db.get(PlaidItem, item_id)
                return await plaid_service.sync_item(db, item)

        results = await asyncio.gather(run(), run())

        assert sorted(r["added"] for r in results) == [0, 1]
    finally:
        async with AsyncSession(engine) as db:
            await db.execute(delete(Transaction).where(Transaction.account_id == account_id))
            await db.execute(delete(Account).where(Account.id == account_id))
            await db.execute(delete(PlaidItem).where(PlaidItem.id == item_id))
            await db.commit()
        await engine.dispose()


# ---------------------------------------------------------------------------
# A charge split by hand in Sage (POST /transactions/{id}/split, Increment 34c)
# follows the same contract, so the bank's later news keeps it adding up.
# ---------------------------------------------------------------------------

async def _hand_split(db, linked, make_category, make_subcategory, charge="86.12"):
    """A synced $86.12 charge split by hand: $52 Home, the rest Food."""
    from app.schemas.transaction import SplitExpected, SplitPart
    from app.services import split_service

    item, account = linked
    await _sync(db, item, added=[_bank("store", charge)])
    (parent,) = await _rows(db, account)
    food, home = await make_category("Food"), await make_category("Home")
    groceries = await make_subcategory(food, "Groceries")
    supplies = await make_subcategory(home, "Supplies")
    result = await split_service.split_transaction(
        db, parent.id,
        [
            SplitPart(category_id=home.id, subcategory_id=supplies.id, amount=Decimal("52.00")),
            SplitPart(category_id=food.id, subcategory_id=groceries.id),
        ],
        SplitExpected(amount=Decimal(charge)),
    )
    assert result["status"] == "split"
    return item, account, parent


async def test_a_hand_split_is_on_the_itemize_contract(
    db_session, linked, make_category, make_subcategory
):
    _, account, parent = await _hand_split(db_session, linked, make_category, make_subcategory)
    rows = await _rows(db_session, account)
    assert parent.bank_amount == Decimal("86.12") and parent.amount == Decimal("34.12")
    assert parent.external_reference == "store"
    assert {r.split_parent_id for r in rows if r.id != parent.id} == {parent.id}
    assert _total(rows) == Decimal("86.12")


async def test_a_hand_split_takes_a_changed_amount_on_its_last_part(
    db_session, linked, make_category, make_subcategory
):
    item, account, parent = await _hand_split(db_session, linked, make_category, make_subcategory)
    await _sync(db_session, item, modified=[_bank("store", "90.12")])
    rows = await _rows(db_session, account)
    assert _total(rows) == Decimal("90.12")
    assert parent.amount == Decimal("38.12")
    assert sorted(r.amount for r in rows) == [Decimal("38.12"), Decimal("52.00")]


async def test_a_hand_split_goes_when_the_charge_is_removed(
    db_session, linked, make_category, make_subcategory
):
    item, account, _ = await _hand_split(db_session, linked, make_category, make_subcategory)
    await _sync(db_session, item, removed=["store"])
    assert await _rows(db_session, account) == []


async def test_a_reissued_charge_keeps_a_hand_split(
    db_session, linked, make_category, make_subcategory
):
    item, account, parent = await _hand_split(db_session, linked, make_category, make_subcategory)
    await _sync(
        db_session, item,
        added=[_bank("store-2", "86.12", day=datetime.date(2026, 3, 11))],
        removed=["store"],
    )
    rows = await _rows(db_session, account)
    assert len(rows) == 2 and _total(rows) == Decimal("86.12")
    assert parent.external_reference == "store-2"
