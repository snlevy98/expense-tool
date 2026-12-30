"""merchant rules, and a note on a transaction

Adds:
  - transactions.note    up to 500 characters the household writes about a
                         charge ("what was it"). Nullable; nothing else reads it.
  - merchant_rules       one rule per merchant: "always suggest this category
                         and subcategory". A rule makes a waiting transaction
                         *sure*, so Sage shows it in Ready, but it never files
                         anything by itself: a person still confirms it.

merchant_key is the merchant name trimmed, with runs of spaces made one, and
lowercased (services/merchant_rules.merchant_key). merchant_name is the name as
it was shown when the rule was made, for the list of rules.

A rule goes with its category or subcategory if either is deleted. One that is
only switched off stays, and does nothing until it is switched back on.

Access: closed to Supabase's public roles, as close_public_access does for
every table, with row-level security on. assistant_ro (Sage's read-only login)
gets SELECT and a read policy, so Sage can list the rules without waking this
app (Levy's choice, 2026-12-29). Skipped, with nothing else changed, where
that role doesn't exist.

No existing row is changed.

Revision ID: d4a7b2c9e815
Revises: c8f4a6e1b392
Create Date: 2026-12-29 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4a7b2c9e815"
down_revision: Union[str, None] = "c8f4a6e1b392"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PUBLIC_ROLES = ("anon", "authenticated")
READER = "assistant_ro"
READER_POLICY = "assistant_ro_read"


def upgrade() -> None:
    # Give up, and roll back, rather than queue behind a stuck transaction.
    op.execute("SET LOCAL lock_timeout = '30s'")

    op.add_column("transactions", sa.Column("note", sa.String(500), nullable=True))

    op.create_table(
        "merchant_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("merchant_key", sa.String(200), nullable=False, unique=True),
        sa.Column("merchant_name", sa.String(200), nullable=False),
        sa.Column(
            "category_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("categories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "subcategory_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("subcategories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )

    bind = op.get_bind()
    quote = bind.dialect.identifier_preparer.quote
    roles = set(
        bind.execute(
            sa.text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:names)"),
            {"names": [*PUBLIC_ROLES, READER]},
        ).scalars()
    )
    closed_to = ["PUBLIC", *(quote(r) for r in PUBLIC_ROLES if r in roles)]
    op.execute("REVOKE ALL ON TABLE public.merchant_rules FROM " + ", ".join(closed_to))
    op.execute("ALTER TABLE public.merchant_rules ENABLE ROW LEVEL SECURITY")
    if READER in roles:
        op.execute(f"GRANT SELECT ON TABLE public.merchant_rules TO {quote(READER)}")
        op.execute(
            f"CREATE POLICY {READER_POLICY} ON public.merchant_rules "
            f"FOR SELECT TO {quote(READER)} USING (true)"
        )


def downgrade() -> None:
    op.drop_table("merchant_rules")
    op.drop_column("transactions", "note")
