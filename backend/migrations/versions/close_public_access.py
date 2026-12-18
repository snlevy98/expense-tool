"""close the tables to Supabase's public roles

Supabase gives its `anon` and `authenticated` roles every privilege on every
table in `public`, and its Data API acts as those roles for anyone holding the
anon key, which ships in this app's website. Only Postgres can refuse them, and
it didn't: six tables had row-level security with an allow-everyone policy, and
five, including plaid_items, had none. The website uses Supabase for sign-in
only and reaches the data through this API, so nothing needs that access.

What changes:
  - anon, authenticated and PUBLIC lose every privilege on the tables,
    sequences and functions here, and on ones this role creates later.
  - Row-level security is on everywhere and the allow-everyone policy is gone,
    so a privilege granted back by mistake still shows no rows.
  - assistant_ro (Sage's read-only login) gets a read policy on each table it
    has been granted. Without one, row-level security would silently hand it
    zero rows instead of an error.

This app keeps full access because it runs migrations and queries with the same
login. That login owns the tables, and an owner is not subject to row-level
security unless it is FORCEd, which nothing here does.

The start command runs migrations first, so an error here would keep the app
from starting. Anything that can be missing or out of this login's reach (the
roles, a table owned by someone else) is skipped with a warning instead.

Revision ID: b5e2d8c4a719
Revises: a3f1c9d27b64
Create Date: 2026-12-18 00:00:00.000000

"""
import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b5e2d8c4a719"
down_revision: Union[str, None] = "a3f1c9d27b64"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.close_public_access")

PUBLIC_ROLES = ("anon", "authenticated")
READER = "assistant_ro"
READER_POLICY = "assistant_ro_read"


def _existing_roles(bind, names: Sequence[str]) -> list[str]:
    rows = bind.execute(
        sa.text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:names) ORDER BY rolname"),
        {"names": list(names)},
    )
    return [r.rolname for r in rows]


def upgrade() -> None:
    bind = op.get_bind()
    quote = bind.dialect.identifier_preparer.quote

    # Give up, and roll back, rather than queue behind a stuck transaction with
    # every other query queueing behind us.
    op.execute("SET LOCAL lock_timeout = '30s'")

    public_roles = _existing_roles(bind, PUBLIC_ROLES)
    grantees = ", ".join(["PUBLIC", *(quote(r) for r in public_roles)])

    # --- What exists today -------------------------------------------------
    relations = bind.execute(
        sa.text(
            """
            SELECT c.relname, c.relkind::text AS kind,
                   pg_has_role(current_user, c.relowner, 'USAGE') AS ours
            FROM pg_class c
            WHERE c.relnamespace = 'public'::regnamespace
              AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
              -- an extension's own objects are not ours to change
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_class'::regclass
                    AND d.objid = c.oid AND d.deptype = 'e')
            ORDER BY c.relname
            """
        )
    ).all()
    tables = []
    for rel in relations:
        if not rel.ours:
            logger.warning(
                "public.%s belongs to another role, so its access was NOT changed", rel.relname
            )
            continue
        keyword = "SEQUENCE" if rel.kind == "S" else "TABLE"
        op.execute(f"REVOKE ALL ON {keyword} public.{quote(rel.relname)} FROM {grantees}")
        if rel.kind in ("r", "p"):
            tables.append(rel.relname)

    functions = bind.execute(
        sa.text(
            """
            SELECT p.oid::regprocedure::text AS signature
            FROM pg_proc p
            WHERE p.pronamespace = 'public'::regnamespace
              AND pg_has_role(current_user, p.proowner, 'USAGE')
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_proc'::regclass
                    AND d.objid = p.oid AND d.deptype = 'e')
            """
        )
    ).all()
    for fn in functions:
        op.execute(f"REVOKE ALL ON ROUTINE {fn.signature} FROM {grantees}")

    # --- What gets created later, by this role -----------------------------
    # Another role's defaults can only be changed by that role. On Supabase that
    # leaves supabase_admin, which none of this app's tables are created by.
    for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
        op.execute(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON {kind} FROM {grantees}"
        )
    # Postgres itself lets everyone run a new function, and that default can't be
    # taken away for one schema, only for everything this role creates.
    op.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")

    # --- Row-level security ------------------------------------------------
    reader_exists = bool(_existing_roles(bind, [READER]))
    for name in tables:
        table = f"public.{quote(name)}"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS allow_all ON {table}")
        op.execute(f"DROP POLICY IF EXISTS {READER_POLICY} ON {table}")
        if reader_exists and bind.execute(
            sa.text("SELECT has_table_privilege(:role, :table, 'SELECT')"),
            {"role": READER, "table": table},
        ).scalar_one():
            op.execute(
                f"CREATE POLICY {READER_POLICY} ON {table} "
                f"FOR SELECT TO {READER} USING (true)"
            )

    logger.info(
        "closed %d tables to %s; %s",
        len(tables),
        grantees,
        f"{READER} keeps its read access" if reader_exists else f"no {READER} role here",
    )


def downgrade() -> None:
    """Steps the version back and changes nothing else.

    Undoing this for real would open the bank data to anyone with the public
    key, which a downgrade should never do as a side effect. Upgrading again is
    safe: every step above can be repeated.
    """
    logger.warning(
        "public access stays closed: this downgrade does not restore the old "
        "grants, the allow_all policies or the default privileges"
    )
