"""Power Dialer: one dial per attempt, a second attempt later the same day

Revision ID: 098
Revises: 097
Create Date: 2026-12-11

Stan, 2026-12-11 (spam-risk review): no more 3 dials in a row — call once and
try again later in the day (cold_leads.day_sets counts today's attempts), and
each person always sees the same caller ID from us.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "098"
down_revision: Union[str, None] = "097"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cold_leads", sa.Column("day_sets", sa.Integer(), nullable=False, server_default="0"))
    op.execute("UPDATE cold_dialer_settings SET dials_per_day = 1")


def downgrade() -> None:
    op.drop_column("cold_leads", "day_sets")
