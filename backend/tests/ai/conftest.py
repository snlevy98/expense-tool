"""
A fake Claude, and a database the code under test can really commit to.

Enrichment, the cost log and the backfill open their own sessions and commit,
some of them at the same time, so the rolled-back session the other tests share
can't stand in. These get their own database in the same throwaway server,
emptied before each test, with sessions made the way the app makes them.
"""

import json
import re
import subprocess
import sys
import os
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.db.base import Base
from app.models.account import Account
from app.models.category import Category
from app.models.subcategory import Subcategory
from app.models.transaction import Transaction
from app.services import ai_usage, claude_client, enrichment_service, suggestions
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

DB = "expense_ai_test"
MODEL = "claude-haiku-5-5"


# ---------------------------------------------------------------------------
# Fake Claude
# ---------------------------------------------------------------------------

class Question:
    """One call, read back from what was sent."""

    def __init__(self, request: dict) -> None:
        self.request = request
        self.prompt: str = request["messages"][0]["content"]
        fields = request["output_config"]["format"]["schema"]["properties"]
        row = fields.get("rows", {}).get("items", {}).get("properties", {})
        self.about = (
            "recurring" if "recurring" in fields
            else "names" if "name" in row
            else "categories" if "categories" in row
            else "budget"
        )
        # The rows are always the last table: "number | ... | ..."
        table = self.prompt.rsplit("\n\n", 1)[-1].splitlines()
        self.rows = {
            int(cells[0]): cells[1:]
            for cells in (line.split(" | ") for line in table)
            if cells[0].isdigit()
        }

    def code(self, name: str) -> str:
        """The code of "Food" or "Food > Dining"."""
        category, _, sub = name.partition(" > ")
        code = re.search(rf"^(\d+) {re.escape(category)}$", self.prompt, re.M).group(1)
        if sub:
            code = re.search(rf"^  ({code}\.\d+) {re.escape(sub)}$", self.prompt, re.M).group(1)
        return code


class FakeClaude:
    """Takes the SDK client's place. By default it keeps every name and files
    each merchant under `files[merchant]`, or `otherwise`."""

    def __init__(self) -> None:
        self.questions: list[Question] = []
        self.files: dict[str, str] = {}
        self.otherwise: str | None = None
        self.names: dict[str, str] = {}
        self.p = 0.9
        # Called with each Question first. Return an answer, raise, or None to
        # carry on as usual.
        self.hook = None
        self.tokens = SimpleNamespace(
            input_tokens=1000, output_tokens=200,
            cache_creation_input_tokens=0, cache_read_input_tokens=0,
        )
        self.messages = self

    def with_options(self, **options):
        self.options = options
        return self

    def asked(self, about: str) -> list[Question]:
        return [q for q in self.questions if q.about == about]

    def category(self, question: Question, name: str, p=None, sub_p=None) -> dict:
        category = name.partition(" > ")[0]
        subs = [{"code": question.code(name), "p": sub_p or self.p}] if ">" in name else []
        return {"code": question.code(category), "p": p or self.p, "subcategories": subs}

    async def create(self, **request):
        question = Question(request)
        self.questions.append(question)
        answer = None
        if self.hook:
            answer = self.hook(question)
            if hasattr(answer, "__await__"):
                answer = await answer
        if answer is None:
            answer = getattr(self, f"_{question.about}")(question)
        return self.reply(answer)

    def reply(self, answer, stop_reason="end_turn"):
        if isinstance(answer, SimpleNamespace):
            return answer
        content = [
            SimpleNamespace(type="thinking", thinking="hm"),
            SimpleNamespace(
                type="text", text=answer if isinstance(answer, str) else json.dumps(answer)
            ),
        ]
        return SimpleNamespace(
            stop_reason=stop_reason, content=content, usage=self.tokens, _request_id="req_1"
        )

    def _names(self, q: Question) -> dict:
        return {
            "rows": [{"n": n, "name": self.names.get(raw, now)} for n, (raw, now) in q.rows.items()]
        }

    def _categories(self, q: Question) -> dict:
        rows = []
        for n, (merchant, _raw, _amount) in q.rows.items():
            name = self.files.get(merchant, self.otherwise)
            if name:
                rows.append({"n": n, "categories": [self.category(q, name)]})
        return {"rows": rows}

    def _recurring(self, q: Question) -> dict:
        return {"recurring": []}

    def _budget(self, q: Question) -> dict:
        return {"rows": [{"n": n, "amount": 100, "rationale": "Fine."} for n in q.rows]}


def stopped(text="Claude is unavailable (529)", temporary=True):
    return claude_client.ClaudeStopped(text, temporary=temporary)


@pytest.fixture
def ai_settings(no_real_claude, monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "a-made-up-key")
    monkeypatch.setattr(settings, "CLAUDE_MODEL", MODEL)
    monkeypatch.setattr(settings, "AI_MONTHLY_BUDGET_USD", "1")
    return settings


@pytest.fixture
def claude(ai_settings, monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(claude_client, "_client", lambda api_key: fake)
    return fake


class MemoryLedger:
    def __init__(self, cap="1", spent="0") -> None:
        self._cap = None if cap is None else Decimal(cap)
        self._spent = Decimal(spent)
        self.rows: list[dict] = []

    def cap(self):
        return self._cap

    async def spent(self):
        return self._spent + sum((r["cost"] for r in self.rows), Decimal(0))

    async def record(self, **row):
        self.rows.append(row)


@pytest.fixture
def ledger(monkeypatch):
    """For tests that don't need a database."""
    memory = MemoryLedger()
    monkeypatch.setattr(claude_client, "MonthlyLedger", lambda: memory)
    return memory


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _url(db: str) -> str:
    parts = urlsplit(TEST_DATABASE_URL)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db}", "", ""))


async def _admin(*statements: str) -> None:
    conn = await asyncpg.connect(TEST_DATABASE_URL.replace("+asyncpg", ""))
    try:
        for statement in statements:
            await conn.execute(statement)
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def ai_database(_migrate_test_db):
    import asyncio

    asyncio.run(_admin(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", f"CREATE DATABASE {DB}"))
    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(BACKEND_DIR), env={**os.environ, "DATABASE_URL": _url(DB)},
            check=True, capture_output=True,
        )
        yield _url(DB)
    finally:
        asyncio.run(_admin(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))


@pytest_asyncio.fixture
async def Session(ai_database, monkeypatch):
    """Makes sessions the way the app does: separate connections, real commits,
    and no flushing unless the code asks for it."""
    engine = create_async_engine(ai_database, poolclass=NullPool)
    maker = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE " + ", ".join(Base.metadata.tables) + " RESTART IDENTITY CASCADE")
        )
    for module in (enrichment_service, ai_usage):
        monkeypatch.setattr(module, "AsyncSessionLocal", maker)
    monkeypatch.setattr(suggestions, "_trained", None)
    yield maker
    await engine.dispose()


class House:
    """A small household to fill the database with."""

    def __init__(self, maker) -> None:
        self.Session = maker
        self.account: uuid.UUID
        self.ids: dict[str, uuid.UUID] = {}

    async def set_up(self) -> None:
        async with self.Session() as db:
            account = Account(id=uuid.uuid4(), name="Checking", type="checking", institution="Bank")
            db.add(account)
            for name, subs in {
                "Food": ["Dining", "Groceries"],
                "Home": ["Rent", "Utilities"],
                "Income": ["Pay"],
                "Travel": ["Other", "Trips"],
            }.items():
                category = Category(id=uuid.uuid4(), name=name, color="#111111")
                self.ids[name] = category.id
                db.add(category)
                await db.flush()
                for sub in subs:
                    row = Subcategory(id=uuid.uuid4(), category_id=category.id, name=sub)
                    self.ids[f"{name} > {sub}"] = row.id
                    db.add(row)
            await db.commit()
            self.account = account.id

    async def add(self, merchant="Corner Cafe", raw=None, amount="10.00", when="2026-11-05",
                  filed=None, **kw) -> uuid.UUID:
        """One transaction. `filed` is "Food > Dining" for a confirmed one."""
        txn = Transaction(
            id=uuid.uuid4(), account_id=self.account, merchant_name=merchant,
            raw_description=raw or f"{merchant.upper()} 0123 TX", amount=Decimal(amount),
            transaction_date=date.fromisoformat(when), import_source=kw.pop("import_source", "plaid"),
            **kw,
        )
        if filed:
            txn.category_id = self.ids[filed.partition(" > ")[0]]
            txn.subcategory_id = self.ids[filed] if ">" in filed else None
            txn.ai_enriched = True
        async with self.Session() as db:
            db.add(txn)
            await db.commit()
        return txn.id

    async def history(self) -> None:
        """Enough confirmed rows for the classifier to know these merchants.

        Four categories with ten rows each at the same amount, so that the name
        is all there is to go by and an unfamiliar one scores low.
        """
        for merchant, filed, rows in [
            ("Corner Cafe", "Food > Dining", 5),
            ("Big Grocer", "Food > Groceries", 5),
            ("Landlord LLC", "Home > Rent", 10),
            ("Acme Payroll", "Income > Pay", 10),
            ("Blue Airline", "Travel > Trips", 10),
        ]:
            for day in range(1, rows + 1):
                await self.add(merchant, when=f"2026-06-{day:02d}", filed=filed)

    async def get(self, txn_id) -> Transaction:
        async with self.Session() as db:
            return (
                await db.execute(select(Transaction).where(Transaction.id == txn_id))
            ).scalar_one()

    async def all(self, model) -> list:
        async with self.Session() as db:
            return list((await db.execute(select(model))).scalars())

    async def save(self, *rows) -> None:
        async with self.Session() as db:
            db.add_all(rows)
            await db.commit()

    def name_of(self, id_) -> str | None:
        return next((n for n, i in self.ids.items() if i == id_), None)


@pytest_asyncio.fixture
async def house(Session) -> House:
    h = House(Session)
    await h.set_up()
    return h
