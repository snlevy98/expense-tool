"""
The close_public_access migration, against a copy of the hosted setup.

The shared test database has none of Supabase's roles and is used as a
superuser, which every privilege check lets through, so it can't show whether
access is closed. These tests build their own database in the same throwaway
server instead:

  - owned by an ordinary login (no superuser, no BYPASSRLS), standing in for the
    role the app and its migrations connect as;
  - migrated to the revision before this one, then given the roles, grants,
    policies and default privileges the hosted project had on 2026-12-18;
  - then upgraded to head, so a table added by a later migration is covered too.

Roles belong to the whole server, not one database, so the fixture only ever
creates and drops roles it has marked as its own, and skips if it finds any of
these names unmarked: that would be a real Supabase stack, not a throwaway.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

BEFORE = "a3f1c9d27b64"
THIS = "b5e2d8c4a719"
DB = "expense_access_test"
APP = "tracker_app"
MARK = "created by test_public_access.py"
PUBLIC_ROLES = ("anon", "authenticated")
# Created in this order and dropped in reverse.
ROLES = {
    APP: "LOGIN PASSWORD 'app' NOSUPERUSER NOBYPASSRLS",
    "supabase_admin": "SUPERUSER",
    "anon": "NOLOGIN",
    "authenticated": "NOLOGIN",
    "service_role": "NOLOGIN BYPASSRLS",
    "assistant_ro": "NOLOGIN",
}

READER_TABLES = {
    "accounts", "budget_months", "budgets", "categories",
    "saved_balances", "subcategories", "transactions",
}
OPEN_POLICY_TABLES = {
    "accounts", "alembic_version", "budgets", "categories", "subcategories", "transactions",
}
NO_RLS_TABLES = {
    "budget_exclusion_rules", "budget_months", "plaid_items",
    "saved_balance_events", "saved_balances",
}
HOSTED_TABLES = OPEN_POLICY_TABLES | NO_RLS_TABLES
# Tables added after close_public_access that Sage may read, each by Levy's
# choice: merchant_rules (Increment 34c, 2026-12-29), so Sage lists the rules
# without waking the tracker.
LATER_READER_TABLES = {"merchant_rules"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _url(db: str, user: str | None = None, password: str | None = None) -> str:
    parts = urlsplit(TEST_DATABASE_URL)
    user, password = user or parts.username, password or parts.password
    netloc = f"{user}:{password}@{parts.hostname}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, f"/{db}", "", ""))


async def _connect(db: str = DB, user: str | None = None, password: str | None = None):
    return await asyncpg.connect(_url(db, user, password).replace("+asyncpg", ""))


def _alembic(*args: str) -> str:
    """Run alembic as the app's login. Returns its log, fails on an error."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(BACKEND_DIR),
        env={**os.environ, "DATABASE_URL": _url(DB, APP, "app")},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"alembic {' '.join(args)} failed:\n{result.stderr}"
    return result.stderr


async def _marked_roles(conn) -> dict[str, bool]:
    rows = await conn.fetch(
        "SELECT rolname, shobj_description(oid, 'pg_authid') = $2 AS ours "
        "FROM pg_roles WHERE rolname = ANY($1::text[])",
        list(ROLES), MARK,
    )
    return {r["rolname"]: bool(r["ours"]) for r in rows}


async def _clean_up() -> None:
    conn = await _connect(urlsplit(TEST_DATABASE_URL).path.lstrip("/"))
    try:
        await conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        found = await _marked_roles(conn)
        for role in reversed(ROLES):
            if found.get(role):
                await conn.execute(f"DROP ROLE {role}")
    finally:
        await conn.close()


async def _create_database(roles) -> None:
    """A new database owned by APP, on a server that has only `roles`."""
    await _clean_up()
    conn = await _connect(urlsplit(TEST_DATABASE_URL).path.lstrip("/"))
    try:
        unmarked = [r for r, ours in (await _marked_roles(conn)).items() if not ours]
        if unmarked:
            pytest.skip(f"not a throwaway server: it already has the role(s) {unmarked}")
        for role in roles:
            await conn.execute(f"CREATE ROLE {role} {ROLES[role]}")
            await conn.execute(f"COMMENT ON ROLE {role} IS '{MARK}'")
        await conn.execute(f"CREATE DATABASE {DB} OWNER {APP}")
    finally:
        await conn.close()


async def _open_up_like_hosted() -> None:
    """The grants, policies and defaults read from the hosted project."""
    conn = await _connect(user=APP, password="app")
    try:
        everyone = "anon, authenticated, service_role"
        await conn.execute("GRANT USAGE ON SCHEMA public TO assistant_ro, " + everyone)
        await conn.execute(f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {everyone}")
        for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
            await conn.execute(
                f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON {kind} TO {everyone}"
            )
        for table in OPEN_POLICY_TABLES:
            await conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            await conn.execute(
                f"CREATE POLICY allow_all ON {table} FOR ALL TO public "
                "USING (true) WITH CHECK (true)"
            )
        for table in READER_TABLES:
            await conn.execute(f"GRANT SELECT ON {table} TO assistant_ro")
        await _seed(conn)
    finally:
        await conn.close()

    # Things the app's login doesn't own, which the migration has to step around.
    conn = await _connect()
    try:
        await conn.execute("GRANT USAGE, CREATE ON SCHEMA public TO supabase_admin")
        await conn.execute("SET ROLE supabase_admin")
        await conn.execute("CREATE TABLE someone_elses (id int)")
        await conn.execute("GRANT SELECT ON someone_elses TO anon")
        await conn.execute(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO {everyone}"
        )
    finally:
        await conn.close()


async def _seed(conn) -> None:
    """At least one row in every table, so "zero rows" always means refused."""
    acct, cat, sub, txn = (uuid.uuid4() for _ in range(4))
    for sql, *args in [
        ("INSERT INTO accounts (id, name, type, institution, is_active) VALUES ($1, 'A', 'checking', 'B', true)", acct),
        ("INSERT INTO categories (id, name, color, is_active) VALUES ($1, 'Seed', '#000000', true)", cat),
        ("INSERT INTO subcategories (id, category_id, name, is_active) VALUES ($1, $2, 'Seed', true)", sub, cat),
        (
            "INSERT INTO transactions (id, account_id, category_id, subcategory_id, transaction_date,"
            " raw_description, merchant_name, amount, is_recurring, import_source)"
            " VALUES ($1, $2, $3, $4, '2026-11-01', 'seed', 'Seed', 10, false, 'csv')",
            txn, acct, cat, sub,
        ),
        ("INSERT INTO budgets (id, category_id, subcategory_id, month, year, amount)"
         " VALUES ($1, $2, $3, 11, 2026, 50)", uuid.uuid4(), cat, sub),
        ("INSERT INTO budget_months (id, month, year) VALUES ($1, 11, 2026)", uuid.uuid4()),
        ("INSERT INTO saved_balances (subcategory_id, balance) VALUES ($1, 25)", sub),
        ("INSERT INTO saved_balance_events (id, subcategory_id, delta, balance_after, reason, month, year)"
         " VALUES ($1, $2, 25, 25, 'settlement', 10, 2026)", uuid.uuid4(), sub),
        ("INSERT INTO budget_exclusion_rules (id, rule_type, match_value, active)"
         " VALUES ($1, 'merchant_match', 'x', true)", uuid.uuid4()),
        ("INSERT INTO plaid_items (id, item_id, access_token, institution_name, is_active)"
         " VALUES ($1, 'item', 'made-up-token', 'B', true)", uuid.uuid4()),
    ]:
        await conn.execute(sql, *args)


SEED_RULE = (
    "INSERT INTO merchant_rules (id, merchant_key, merchant_name, category_id, subcategory_id)"
    " SELECT $1, 'seed', 'Seed', category_id, id FROM subcategories LIMIT 1"
)


async def _seed_later_tables() -> None:
    """A row in each table that later migrations add, written by the app's login."""
    conn = await _connect(user=APP, password="app")
    try:
        await conn.execute(
            "INSERT INTO ai_usage (id, feature, model, cost_usd, outcome)"
            " VALUES ($1, 'categories', 'made-up', 0.01, 'ok')", uuid.uuid4(),
        )
        await conn.execute(SEED_RULE, uuid.uuid4())
    finally:
        await conn.close()


async def _snapshot() -> dict:
    """Who can do what, asked of Postgres and then actually tried."""
    conn = await _connect()
    try:
        tables = [
            r["relname"]
            for r in await conn.fetch(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
                "AND relkind IN ('r', 'p') AND relowner = $1::regrole ORDER BY 1", APP,
            )
        ]
        snap: dict = {"tables": set(tables), "privileges": {}, "works": {}, "rows": {}}
        for role in (*PUBLIC_ROLES, "assistant_ro"):
            for table in tables:
                snap["privileges"][role, table] = {
                    p
                    for p in ("SELECT", "INSERT", "UPDATE", "DELETE",
                              "TRUNCATE", "REFERENCES", "TRIGGER")
                    if await conn.fetchval("SELECT has_table_privilege($1, $2, $3)", role, table, p)
                }
                column = await conn.fetchval(
                    "SELECT attname FROM pg_attribute WHERE attrelid = $1::regclass AND attnum = 1",
                    table,
                )
                worked = set()
                for verb, sql in {
                    "SELECT": f"SELECT count(*) FROM {table}",
                    "INSERT": f"INSERT INTO {table} SELECT * FROM {table} WHERE false",
                    "UPDATE": f"UPDATE {table} SET {column} = {column} WHERE false",
                    "DELETE": f"DELETE FROM {table} WHERE false",
                }.items():
                    tx = conn.transaction()
                    await tx.start()
                    await conn.execute(f"SET LOCAL ROLE {role}")
                    try:
                        result = await conn.fetchval(sql)
                        worked.add(verb)
                        if verb == "SELECT":
                            snap["rows"][role, table] = result
                    except asyncpg.InsufficientPrivilegeError:
                        pass
                    await tx.rollback()
                snap["works"][role, table] = worked
        return snap
    finally:
        await conn.close()


def test_runs_where_supabase_roles_do_not_exist(_migrate_test_db):
    """A plain Postgres: every migration from nothing, down one, and up again.

    First in the file because it needs the server without those roles, and the
    fixture below adds them until the file is done.
    """
    if urlsplit(TEST_DATABASE_URL).hostname not in ("localhost", "127.0.0.1"):
        pytest.skip("only runs against a local throwaway server")
    asyncio.run(_create_database([APP]))
    try:
        assert "no assistant_ro role here" in _alembic("upgrade", "head")
        _alembic("downgrade", BEFORE)
        _alembic("upgrade", "head")
    finally:
        asyncio.run(_clean_up())


@pytest.fixture(scope="module")
def hosted(_migrate_test_db):
    """The hosted-like database, upgraded. Yields what was true before and after."""
    if urlsplit(TEST_DATABASE_URL).hostname not in ("localhost", "127.0.0.1"):
        pytest.skip("only runs against a local throwaway server")
    asyncio.run(_create_database(ROLES))
    try:
        _alembic("upgrade", BEFORE)
        asyncio.run(_open_up_like_hosted())
        before = asyncio.run(_snapshot())
        log = _alembic("upgrade", "head")
        asyncio.run(_seed_later_tables())
        yield {"before": before, "after": asyncio.run(_snapshot()), "log": log}
    finally:
        asyncio.run(_clean_up())


# ---------------------------------------------------------------------------
# The public roles
# ---------------------------------------------------------------------------

def test_the_copy_really_starts_open(hosted):
    """Without this, "refused" below could just mean the copy was never open."""
    before = hosted["before"]
    assert before["tables"] == HOSTED_TABLES
    for role in PUBLIC_ROLES:
        for table in HOSTED_TABLES:
            assert before["works"][role, table] == {"SELECT", "INSERT", "UPDATE", "DELETE"}
            assert before["rows"][role, table] >= 1


def test_every_table_is_covered_including_later_ones(hosted):
    """The tests below go through this list, so a table missing from it would
    pass unseen."""
    import app.models  # noqa: F401 — registers every model
    from app.db.base import Base

    assert hosted["after"]["tables"] == set(Base.metadata.tables) | {"alembic_version"}
    assert "ai_usage" in hosted["after"]["tables"]


@pytest.mark.parametrize("role", PUBLIC_ROLES)
def test_public_roles_are_refused_on_every_table(hosted, role):
    after = hosted["after"]
    assert after["tables"] >= HOSTED_TABLES
    still_held = {t: after["privileges"][role, t] for t in after["tables"] if after["privileges"][role, t]}
    still_works = {t: after["works"][role, t] for t in after["tables"] if after["works"][role, t]}
    assert still_held == {}
    assert still_works == {}


async def test_a_grant_made_by_mistake_still_shows_no_rows(hosted):
    """Row-level security is the second lock, and on by itself it has to hold."""
    conn = await _connect()
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO anon")
        await conn.execute("SET LOCAL ROLE anon")
        seen = {t: await conn.fetchval(f"SELECT count(*) FROM {t}") for t in hosted["after"]["tables"]}
        await tx.rollback()
    finally:
        await conn.close()
    assert {t: n for t, n in seen.items() if n} == {}


@pytest.mark.parametrize("role", PUBLIC_ROLES)
async def test_things_created_later_start_closed(hosted, role):
    conn = await _connect(user=APP, password="app")
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute("CREATE TABLE later (id serial PRIMARY KEY)")
        await conn.execute("CREATE FUNCTION later_fn() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        held = [
            p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
            if await conn.fetchval("SELECT has_table_privilege($1, 'later', $2)", role, p)
        ]
        sequence = await conn.fetchval("SELECT has_sequence_privilege($1, 'later_id_seq', 'USAGE')", role)
        function = await conn.fetchval("SELECT has_function_privilege($1, 'later_fn()', 'EXECUTE')", role)
        await tx.rollback()
    finally:
        await conn.close()
    assert (held, sequence, function) == ([], False, False)


# ---------------------------------------------------------------------------
# Sage's read-only login
# ---------------------------------------------------------------------------

def test_sage_reads_exactly_what_it_read_before(hosted):
    before, after = hosted["before"], hosted["after"]
    readable = {t for t in before["tables"] if "SELECT" in before["works"]["assistant_ro", t]}
    assert readable == READER_TABLES
    for table in before["tables"]:
        key = ("assistant_ro", table)
        assert after["works"][key] == before["works"][key]
        assert after["privileges"][key] == before["privileges"][key]
        assert after["rows"].get(key) == before["rows"].get(key)
    assert all(after["rows"]["assistant_ro", t] >= 1 for t in READER_TABLES)


def test_sage_was_given_nothing_new(hosted):
    """The cost log above all: no grant, and no policy that would let one work."""
    after = hosted["after"]
    for table in after["tables"] - READER_TABLES - LATER_READER_TABLES:
        assert after["privileges"]["assistant_ro", table] == set(), table
        assert after["works"]["assistant_ro", table] == set(), table


async def test_the_cost_log_is_locked_twice(hosted):
    conn = await _connect()
    try:
        assert await conn.fetchval(
            "SELECT relrowsecurity FROM pg_class WHERE oid = 'ai_usage'::regclass"
        )
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_policies WHERE tablename = 'ai_usage'"
        ) == 0
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# The app's own login
# ---------------------------------------------------------------------------

async def test_the_app_still_reads_and_writes_every_table(hosted):
    """As the app connects: same login as the migrations, not a superuser, and
    without the BYPASSRLS that the hosted login also has."""
    import app.models as models

    conn = await _connect(user=APP, password="app")
    try:
        role = await conn.fetchrow("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
        assert tuple(role) == (False, False)
        for table in hosted["before"]["tables"]:
            tx = conn.transaction()
            await tx.start()
            rows = await conn.fetchval(f"SELECT count(*) FROM {table}")
            assert rows >= 1, table
            column = await conn.fetchval(
                "SELECT attname FROM pg_attribute WHERE attrelid = $1::regclass AND attnum = 1", table
            )
            assert await conn.execute(f"UPDATE {table} SET {column} = {column}") == f"UPDATE {rows}"
            await tx.rollback()
    finally:
        await conn.close()

    engine = create_async_engine(_url(DB, APP, "app"), poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            for name in models.__all__:
                assert (await session.execute(select(getattr(models, name)))).scalars().all(), name
            category = models.Category(id=uuid.uuid4(), name="New", color="#111111")
            session.add(category)
            await session.flush()
            category.name = "Renamed"
            await session.flush()
            await session.delete(category)
            await session.flush()
            await session.rollback()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Failing safe
# ---------------------------------------------------------------------------

def test_what_it_cannot_change_is_skipped_with_a_warning(hosted):
    assert "public.someone_elses belongs to another role" in hosted["log"]
    assert "closed 11 tables" in hosted["log"]


def test_down_leaves_access_closed_and_up_repeats(hosted):
    log = _alembic("downgrade", BEFORE)
    assert "public access stays closed" in log
    down = asyncio.run(_snapshot())
    _alembic("upgrade", "head")
    # Down drops the tables later migrations made, and their rows with them.
    asyncio.run(_seed_later_tables())
    again = asyncio.run(_snapshot())
    for role in PUBLIC_ROLES:
        for table in HOSTED_TABLES:
            assert down["works"][role, table] == set()
    assert again == hosted["after"]


async def test_sage_reads_the_merchant_rules_and_nothing_more(hosted):
    """Given by the migration that adds the table, SELECT only, and the read
    policy lets the rows through."""
    after = hosted["after"]
    for table in LATER_READER_TABLES:
        assert after["privileges"]["assistant_ro", table] == {"SELECT"}, table
        assert after["works"]["assistant_ro", table] == {"SELECT"}, table
    conn = await _connect()
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute(SEED_RULE + " ON CONFLICT DO NOTHING", uuid.uuid4())
        await conn.execute("SET LOCAL ROLE assistant_ro")
        assert await conn.fetchval("SELECT count(*) FROM merchant_rules") >= 1
        await tx.rollback()
    finally:
        await conn.close()
