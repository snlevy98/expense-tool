"""link the rows of a split charge

Itemizing turns one bank charge into item rows plus a remainder row, which
keeps the bank's reference. split_parent_id links the items to that row and
bank_amount records what the bank charged, so a later Plaid "modified" or
"removed" can be applied to the whole split instead of one row of it.

No backfill: when this was written, no Plaid-synced row had been itemized.

Revision ID: a3f1c9d27b64
Revises: d9e0f1a2b3c4
Create Date: 2026-12-18 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a3f1c9d27b64"
down_revision: Union[str, None] = "d9e0f1a2b3c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column("split_parent_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column("transactions", sa.Column("bank_amount", sa.Numeric(10, 2), nullable=True))
    op.create_foreign_key(
        "fk_transactions_split_parent_id",
        "transactions",
        "transactions",
        ["split_parent_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_transactions_split_parent_id", "transactions", ["split_parent_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_transactions_split_parent_id", table_name="transactions")
    op.drop_constraint(
        "fk_transactions_split_parent_id", "transactions", type_="foreignkey"
    )
    op.drop_column("transactions", "bank_amount")
    op.drop_column("transactions", "split_parent_id")
