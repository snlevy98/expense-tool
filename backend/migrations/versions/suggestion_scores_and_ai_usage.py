"""suggestion scores, retry state and the Claude cost log

Adds to `transactions`:
  - suggestion        everything that was suggested, with scores
  - suggestion_sure   false for every row until something earns it
  - enrich_attempts, enrich_error, enrich_error_at
                      so a failure survives a restart, and one row that always
                      fails isn't retried forever

Creates `ai_usage`, one row per call to Claude. It starts closed to Supabase's
public roles: close_public_access already took away their default privileges,
and this repeats it for this table and turns row-level security on with no
policy. No access is given to assistant_ro.

No existing row is changed beyond getting the new columns' defaults.

Revision ID: c8f4a6e1b392
Revises: b5e2d8c4a719
Create Date: 2026-12-18 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c8f4a6e1b392"
down_revision: Union[str, None] = "b5e2d8c4a719"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CLOSED_TO = ("anon", "authenticated", "assistant_ro")


def upgrade() -> None:
    # Give up, and roll back, rather than queue behind a stuck transaction.
    op.execute("SET LOCAL lock_timeout = '30s'")

    op.add_column("transactions", sa.Column("suggestion", postgresql.JSONB(), nullable=True))
    op.add_column(
        "transactions",
        sa.Column("suggestion_sure", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "transactions",
        sa.Column("enrich_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("transactions", sa.Column("enrich_error", sa.String(200), nullable=True))
    op.add_column(
        "transactions", sa.Column("enrich_error_at", sa.DateTime(timezone=True), nullable=True)
    )

    op.create_table(
        "ai_usage",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("feature", sa.String(40), nullable=False),
        sa.Column("model", sa.String(80), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("request_id", sa.String(80), nullable=True),
        sa.Column("outcome", sa.String(40), nullable=False),
    )
    op.create_index("ix_ai_usage_created_at", "ai_usage", ["created_at"])

    bind = op.get_bind()
    quote = bind.dialect.identifier_preparer.quote
    roles = bind.execute(
        sa.text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:names)"),
        {"names": list(CLOSED_TO)},
    ).scalars()
    op.execute(
        "REVOKE ALL ON TABLE public.ai_usage FROM "
        + ", ".join(["PUBLIC", *(quote(r) for r in roles)])
    )
    op.execute("ALTER TABLE public.ai_usage ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_table("ai_usage")
    for column in (
        "enrich_error_at", "enrich_error", "enrich_attempts", "suggestion_sure", "suggestion",
    ):
        op.drop_column("transactions", column)
