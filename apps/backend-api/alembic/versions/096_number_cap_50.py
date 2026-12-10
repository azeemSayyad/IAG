"""Calls per caller ID per day: 50 (max 100)

Revision ID: 096
Revises: 095
Create Date: 2026-12-10

Stan, 2026-12-10: "Since we have 10 numbers let's do 50 to be safe, with the
option to increase to 100 if needed" — the setting now allows 10-100
(schedule.NUMBER_CAP_MAX); every tenant starts at 50.
"""
from typing import Sequence, Union

from alembic import op


revision: str = "096"
down_revision: Union[str, None] = "095"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE cold_dialer_settings SET number_daily_cap = 50")


def downgrade() -> None:
    pass
