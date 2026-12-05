"""Already sold = never dialed again

Revision ID: 086
Revises: 085
Create Date: 2026-12-05

Stan, 2026-12-05: sold clients kept getting called. compliance/sold.py checks
every dial / offer / text against logged sales. cold_lists.skipped_sold = rows of
an upload skipped because the number already bought. The index makes the per-dial
"is this number sold?" lookup on deals cheap.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "086"
down_revision: Union[str, None] = "085"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cold_lists", sa.Column("skipped_sold", sa.Integer(), nullable=False, server_default="0"))
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_deals_phone_last10 ON deals "
        "(tenant_id, right(regexp_replace(customer_phone, '\\D', '', 'g'), 10))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_deals_phone_last10")
    op.drop_column("cold_lists", "skipped_sold")
