"""Cold calling: protect our numbers + calling-law checks

Revision ID: 081
Revises: 080
Create Date: 2026-11-24

Owner + Stan, 2026-11-24 (spam-flag research):
  settings: dials_per_day (2-3), number_daily_cap (calls per number per day),
            warmup (new numbers start low), rested_numbers (number -> until)
  lists:    dnc_checked_on (national DNC scrub date; a list dials only within
            31 days of it), skipped_medicare (Medicare rows are never cold called)
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision: str = "081"
down_revision: Union[str, None] = "080"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cold_dialer_settings", sa.Column("dials_per_day", sa.Integer(), nullable=False, server_default="3"))
    op.add_column("cold_dialer_settings", sa.Column("number_daily_cap", sa.Integer(), nullable=False, server_default="50"))
    op.add_column("cold_dialer_settings", sa.Column("warmup", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("cold_dialer_settings", sa.Column("rested_numbers", JSONB(), nullable=True))
    op.add_column("cold_lists", sa.Column("dnc_checked_on", sa.Date(), nullable=True))
    op.add_column("cold_lists", sa.Column("skipped_medicare", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("cold_lists", "skipped_medicare")
    op.drop_column("cold_lists", "dnc_checked_on")
    op.drop_column("cold_dialer_settings", "rested_numbers")
    op.drop_column("cold_dialer_settings", "warmup")
    op.drop_column("cold_dialer_settings", "number_daily_cap")
    op.drop_column("cold_dialer_settings", "dials_per_day")
