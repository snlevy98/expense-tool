"""
Merchant rules: "always suggest this for that merchant".

**A rule makes a transaction sure. It never files one.** Applying a rule sets
the suggestion (and so the budget attribution of an unreviewed charge, which
counts under its suggestion) and `suggestion_sure`; `category_id` is left alone,
so the charge waits in Sage's Ready list until a person confirms it. The one
transaction a rule request files is the one the person picked it on, named in
the request, with the same `expected` check as POST /transactions/review.

When it is applied:
  - during enrichment, after the merchant name is cleaned (enrichment_service._save);
  - to everything waiting for that merchant when the rule is made or changed.

A rule whose category or subcategory is switched off does nothing until it is
switched back on. Deleting a rule gives every waiting transaction that carries
it back the suggestion it had before.

What a rule stores on a transaction (transactions.suggestion):

    {"source": "rule", "rule_id": "<uuid>",
     "categories": [{"id": <rule's category>, "p": null, "rule": true,
                     "subs": [{"id": <rule's subcategory>, "p": null, "rule": true},
                              ...the earlier suggestion's other subcategories there]},
                    ...the earlier suggestion's other categories],
     "under": <the earlier suggestion, or null>,
     "under_sure": false,
     "under_ids": {"category_id": ..., "subcategory_id": ...}}

`under` and `under_ids` are what deleting the rule puts back, so nothing is lost.

Every change here settles budget months once, for the (month, subcategory)
pairs whose spending really moved (budget_lifecycle.changed_pairs).
"""

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.merchant_rule import MerchantRule
from app.models.subcategory import Subcategory
from app.models.transaction import Transaction
from app.services import budget_lifecycle

logger = logging.getLogger(__name__)

SOURCE = "rule"
# Charges named "Amazon" go through their own flow and are never in the queue.
AMAZON = "Amazon"


class RuleRefused(ValueError):
    """Nothing was written. The text is for the caller."""


class RuleConflict(RuleRefused):
    """The transaction to file no longer has this merchant's name."""


def merchant_key(name: str | None) -> str:
    """The merchant name trimmed, runs of spaces made one, and lowercased."""
    return " ".join((name or "").split()).lower()


# ---------------------------------------------------------------------------
# What a rule writes on a transaction, and what deleting it puts back
# ---------------------------------------------------------------------------

def _ids(cat, sub) -> dict:
    return {
        "category_id": None if cat is None else str(cat),
        "subcategory_id": None if sub is None else str(sub),
    }


def carries(txn: Transaction, rule_id: uuid.UUID | str) -> bool:
    stored = txn.suggestion
    return (
        isinstance(stored, dict)
        and stored.get("source") == SOURCE
        and stored.get("rule_id") == str(rule_id)
    )


def wrap(rule: MerchantRule, under: dict | None, under_sure: bool, under_ids: dict) -> dict:
    """The rule's pick first, then whatever was suggested before."""
    cat, sub = str(rule.category_id), str(rule.subcategory_id)
    earlier = under.get("categories") if isinstance(under, dict) else None
    earlier = earlier if isinstance(earlier, list) else []
    same = next((c for c in earlier if isinstance(c, dict) and c.get("id") == cat), None)
    subs = [{"id": sub, "p": None, "rule": True}]
    if same:
        subs += [s for s in same.get("subs") or [] if isinstance(s, dict) and s.get("id") != sub]
    others = [c for c in earlier if isinstance(c, dict) and c.get("id") != cat]
    return {
        "source": SOURCE,
        "rule_id": str(rule.id),
        "categories": [{"id": cat, "p": None, "rule": True, "subs": subs}, *others],
        "under": under,
        "under_sure": bool(under_sure),
        "under_ids": under_ids,
    }


def put_rule(
    txn: Transaction,
    rule: MerchantRule,
    *,
    under: dict | None = None,
    under_sure: bool = False,
    under_ids: dict | None = None,
) -> None:
    """Make `txn` carry `rule`. With no `under` given, what it carries now is
    kept underneath (or, if that is already a rule, what that rule kept)."""
    if under is None and under_ids is None:
        stored = txn.suggestion
        if isinstance(stored, dict) and stored.get("source") == SOURCE:
            under = stored.get("under")
            under_sure = bool(stored.get("under_sure"))
            under_ids = stored.get("under_ids") or _ids(None, None)
        else:
            under = stored
            under_sure = txn.suggestion_sure
            under_ids = _ids(txn.ai_suggested_category_id, txn.ai_suggested_subcategory_id)
    txn.suggestion = wrap(rule, under, under_sure, under_ids or _ids(None, None))
    txn.ai_suggested_category_id = rule.category_id
    txn.ai_suggested_subcategory_id = rule.subcategory_id
    txn.suggestion_sure = True


def take_rule_off(txn: Transaction) -> bool:
    """Give `txn` back what it had before its rule. Returns True when that was
    nothing at all, so enrichment has to ask about it again."""
    stored = txn.suggestion if isinstance(txn.suggestion, dict) else {}
    under = stored.get("under")
    ids = stored.get("under_ids") or {}
    cat, sub = ids.get("category_id"), ids.get("subcategory_id")
    txn.suggestion = under if isinstance(under, dict) else None
    txn.ai_suggested_category_id = uuid.UUID(cat) if cat else None
    txn.ai_suggested_subcategory_id = uuid.UUID(sub) if sub else None
    txn.suggestion_sure = bool(stored.get("under_sure")) if txn.suggestion else False
    if txn.suggestion is None and txn.ai_suggested_category_id is None:
        txn.ai_enriched = False
        txn.enrich_attempts = 0
        txn.enrich_error = None
        txn.enrich_error_at = None
        return True
    return False


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

async def active_rules_by_key(db: AsyncSession) -> dict[str, MerchantRule]:
    """Rules whose category and subcategory are both switched on."""
    rows = await db.execute(
        select(MerchantRule)
        .join(Category, Category.id == MerchantRule.category_id)
        .join(Subcategory, Subcategory.id == MerchantRule.subcategory_id)
        .where(Category.is_active.is_(True), Subcategory.is_active.is_(True))
    )
    return {rule.merchant_key: rule for rule in rows.scalars()}


async def list_rules(db: AsyncSession) -> list[dict]:
    rows = await db.execute(
        select(MerchantRule, Category.is_active, Subcategory.is_active)
        .join(Category, Category.id == MerchantRule.category_id)
        .join(Subcategory, Subcategory.id == MerchantRule.subcategory_id)
        .order_by(MerchantRule.merchant_key)
    )
    return [{**rule_out(rule), "active": bool(c and s)} for rule, c, s in rows.all()]


def rule_out(rule: MerchantRule) -> dict:
    return {
        "id": rule.id,
        "merchant_key": rule.merchant_key,
        "merchant_name": rule.merchant_name,
        "category_id": rule.category_id,
        "subcategory_id": rule.subcategory_id,
        "created_at": rule.created_at,
        "updated_at": rule.updated_at,
    }


# ---------------------------------------------------------------------------
# Locking what a change touches
# ---------------------------------------------------------------------------

_WAITING = and_(Transaction.category_id.is_(None), Transaction.merchant_name != AMAZON)


async def _waiting_ids_for(db: AsyncSession, key: str) -> list[uuid.UUID]:
    """Waiting transactions whose merchant has this key. The key is worked out
    here in Python, the same function every caller uses, so SQL and Python
    can't disagree about what matches. About 650 rows."""
    rows = await db.execute(select(Transaction.id, Transaction.merchant_name).where(_WAITING))
    return [row.id for row in rows if merchant_key(row.merchant_name) == key]


async def _waiting_ids_carrying(db: AsyncSession, rule_id: uuid.UUID) -> list[uuid.UUID]:
    rows = await db.execute(
        select(Transaction.id).where(
            _WAITING, Transaction.suggestion["rule_id"].astext == str(rule_id)
        )
    )
    return [row.id for row in rows]


async def _lock(db: AsyncSession, ids) -> dict[uuid.UUID, Transaction]:
    """Lock rows in id order, the order enrichment's save and the review
    endpoint use, so none of them can deadlock with another."""
    ids = sorted(set(ids), key=str)
    if not ids:
        return {}
    rows = await db.execute(
        select(Transaction)
        .where(Transaction.id.in_(ids))
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {txn.id: txn for txn in rows.scalars()}


async def _check_pair(db: AsyncSession, category_id: uuid.UUID, subcategory_id: uuid.UUID) -> None:
    row = (
        await db.execute(
            select(Subcategory.category_id, Subcategory.is_active, Category.is_active)
            .join(Category, Category.id == Subcategory.category_id)
            .where(Subcategory.id == subcategory_id)
        )
    ).first()
    if row is None or not (row[1] and row[2]):
        raise RuleRefused(f"subcategory {subcategory_id} is unknown or inactive")
    if row[0] != category_id:
        raise RuleRefused(
            f"subcategory {subcategory_id} does not belong to category {category_id}"
        )


@dataclass
class _Budget:
    """Before and after snapshots of every row a change touches."""

    befores: list
    afters: list

    def before(self, txn):
        self.befores.append(budget_lifecycle.budget_snapshot(txn))

    def after(self, txn):
        self.afters.append(budget_lifecycle.budget_snapshot(txn))


def _budget() -> _Budget:
    return _Budget([], [])


def _file(txn: Transaction | None, txn_id, target: dict, expected: dict, budget: _Budget) -> dict:
    """POST /transactions/review's rule for one item."""
    if txn is None:
        return {"transaction_id": txn_id, "status": "missing", "current": None}
    now = {"category_id": txn.category_id, "subcategory_id": txn.subcategory_id}
    if now == target:
        status = "already"
    elif now != expected:
        status = "changed"
    else:
        budget.before(txn)
        txn.category_id = target["category_id"]
        txn.subcategory_id = target["subcategory_id"]
        status = "filed"
    return {"transaction_id": txn.id, "status": status, "current": now}


# ---------------------------------------------------------------------------
# Making, changing, deleting and undoing
# ---------------------------------------------------------------------------

async def create_rule(
    db: AsyncSession,
    merchant_name: str,
    category_id: uuid.UUID,
    subcategory_id: uuid.UUID,
    file: dict | None = None,
) -> dict:
    """Make the rule for this merchant, or change the one it has.

    `file` is {"transaction_id", "expected": {"category_id", "subcategory_id"}}:
    the one transaction to file, as the person picked it. Everything else of
    this merchant's that is waiting gets the rule and becomes sure. Nothing
    else is filed.
    """
    name = " ".join((merchant_name or "").split())[:200]
    key = merchant_key(name)
    if not key:
        raise RuleRefused("merchant_name is blank")
    if key == merchant_key(AMAZON):
        raise RuleRefused("Amazon charges have their own flow; a rule would never apply")
    await _check_pair(db, category_id, subcategory_id)

    file_id = uuid.UUID(str(file["transaction_id"])) if file else None
    ids = await _waiting_ids_for(db, key)
    rows = await _lock(db, [*ids, *([file_id] if file_id else [])])
    file_txn = rows.get(file_id) if file_id else None
    if file_txn is not None and merchant_key(file_txn.merchant_name) != key:
        raise RuleConflict("that transaction has been renamed since, so nothing was saved")

    await db.execute(
        insert(MerchantRule)
        .values(
            id=uuid.uuid4(), merchant_key=key, merchant_name=name,
            category_id=category_id, subcategory_id=subcategory_id,
        )
        .on_conflict_do_nothing(index_elements=[MerchantRule.merchant_key])
    )
    rule = (
        await db.execute(
            select(MerchantRule)
            .where(MerchantRule.merchant_key == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    replaced = None
    if (rule.category_id, rule.subcategory_id) != (category_id, subcategory_id):
        replaced = {"category_id": rule.category_id, "subcategory_id": rule.subcategory_id}
    rule.category_id, rule.subcategory_id, rule.merchant_name = category_id, subcategory_id, name

    budget = _budget()
    touched: list[Transaction] = []
    applied = 0
    for txn in rows.values():
        if txn.id == file_id or txn.category_id is not None:
            continue
        if merchant_key(txn.merchant_name) != key:
            continue
        budget.before(txn)
        put_rule(txn, rule)
        touched.append(txn)
        applied += 1

    filed = None
    if file:
        filed = _file(
            file_txn, file_id,
            {"category_id": category_id, "subcategory_id": subcategory_id},
            _ids_uuid(file["expected"]),
            budget,
        )
        if filed["status"] == "filed":
            touched.append(file_txn)

    await _finish(db, budget, touched)
    await db.refresh(rule)
    if filed and filed["status"] == "filed":
        filed["current"] = {"category_id": file_txn.category_id, "subcategory_id": file_txn.subcategory_id}
    return {"rule": rule_out(rule), "replaced": replaced, "applied": applied, "file": filed}


def _ids_uuid(pair: dict | None) -> dict:
    pair = pair or {}
    cat, sub = pair.get("category_id"), pair.get("subcategory_id")
    return {
        "category_id": None if cat is None else uuid.UUID(str(cat)),
        "subcategory_id": None if sub is None else uuid.UUID(str(sub)),
    }


async def _take_off_waiting(
    db: AsyncSession, rule_id: uuid.UUID, rows: dict[uuid.UUID, Transaction], budget: _Budget
) -> tuple[list[Transaction], int]:
    touched, again = [], 0
    for txn in rows.values():
        if txn.category_id is not None or not carries(txn, rule_id):
            continue
        budget.before(txn)
        if take_rule_off(txn):
            again += 1
        touched.append(txn)
    return touched, again


async def delete_rule(db: AsyncSession, rule_id: uuid.UUID) -> dict | None:
    """Delete a rule. Waiting transactions that carry it get back what they had
    before. `requeued` counts those that had nothing before, which enrichment
    now asks about again (the caller starts it after committing)."""
    rule = await db.get(MerchantRule, rule_id)
    if rule is None:
        return None
    rows = await _lock(db, await _waiting_ids_carrying(db, rule_id))
    rule = (
        await db.execute(
            select(MerchantRule).where(MerchantRule.id == rule_id).with_for_update()
        )
    ).scalar_one_or_none()
    if rule is None:
        return None
    out = rule_out(rule)
    budget = _budget()
    touched, again = await _take_off_waiting(db, rule_id, rows, budget)
    await db.delete(rule)
    await _finish(db, budget, touched)
    return {"deleted": out, "reverted": len(touched), "requeued": again}


async def undo_create(
    db: AsyncSession,
    rule_id: uuid.UUID,
    expected: dict,
    restore: dict | None,
    unfile: dict | None,
) -> dict:
    """Undo a create: delete the rule, or give back the one it replaced, and
    put the filed transaction back in the queue if it still holds the filing.

    A rule changed since (someone picked again) is left alone. A transaction
    someone confirmed in Ready stays filed: that was its own tap.
    """
    unfile_id = uuid.UUID(str(unfile["transaction_id"])) if unfile else None
    rows = await _lock(
        db, [*await _waiting_ids_carrying(db, rule_id), *([unfile_id] if unfile_id else [])]
    )
    rule = (
        await db.execute(
            select(MerchantRule)
            .where(MerchantRule.id == rule_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    budget = _budget()
    touched: list[Transaction] = []
    again = 0
    want = _ids_uuid(expected)
    if rule is None:
        rule_status = "missing"
    elif {"category_id": rule.category_id, "subcategory_id": rule.subcategory_id} != want:
        rule_status = "changed"
    elif restore is None:
        touched, again = await _take_off_waiting(db, rule_id, rows, budget)
        await db.delete(rule)
        rule_status = "deleted"
    else:
        old = _ids_uuid(restore)
        await _check_pair(db, old["category_id"], old["subcategory_id"])
        rule.category_id, rule.subcategory_id = old["category_id"], old["subcategory_id"]
        for txn in rows.values():
            if txn.category_id is None and carries(txn, rule_id):
                budget.before(txn)
                put_rule(txn, rule)
                touched.append(txn)
        rule_status = "restored"

    unfiled = None
    if unfile:
        unfiled = _file(
            rows.get(unfile_id), unfile_id,
            {"category_id": None, "subcategory_id": None},
            _ids_uuid(unfile["expected"]),
            budget,
        )
        if unfiled["status"] == "filed":
            touched.append(rows[unfile_id])
    await _finish(db, budget, touched)
    return {"rule": rule_status, "reverted": len(touched), "requeued": again, "unfile": unfiled}


async def _finish(db: AsyncSession, budget: _Budget, touched: list[Transaction]) -> None:
    await db.flush()
    for txn in touched:
        if txn in db:
            await db.refresh(txn)
        budget.after(txn)
    pairs = budget_lifecycle.changed_pairs(budget.befores, budget.afters)
    if pairs:
        await budget_lifecycle.reconcile_transaction_change(db, pairs)
