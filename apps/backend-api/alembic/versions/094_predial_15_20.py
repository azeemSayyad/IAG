"""Power Dialer: agents on a call get ONE pre-dialed line from 15 to 20 min

Revision ID: 094
Revises: 093
Create Date: 2026-12-10

Stan, 2026-12-10: "dialing next lead when agents are busy" at 15 minutes for
everyone; agents on calls longer than 20 minutes -> stop dialing until they are
free. Replaces the 5-7 / 13+ windows of migration 083 (schedule.predials).
"""
from typing import Sequence, Union

from alembic import op


revision: str = "094"
down_revision: Union[str, None] = "093"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE cold_dialer_settings SET predial_after_min = 15, long_call_min = 20, problem_predial_min = 90")
    op.alter_column("cold_dialer_settings", "predial_after_min", server_default="15")
    op.alter_column("cold_dialer_settings", "long_call_min", server_default="20")
    op.alter_column("cold_dialer_settings", "problem_predial_min", server_default="90")


def downgrade() -> None:
    op.execute("UPDATE cold_dialer_settings SET predial_after_min = 5, long_call_min = 7, problem_predial_min = 13")
    op.alter_column("cold_dialer_settings", "predial_after_min", server_default="5")
    op.alter_column("cold_dialer_settings", "long_call_min", server_default="7")
    op.alter_column("cold_dialer_settings", "problem_predial_min", server_default="13")
