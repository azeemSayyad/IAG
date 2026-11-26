"""Power Dialer: pre-dial timing for agents on a call + long-call alert

Revision ID: 083
Revises: 082
Create Date: 2026-11-27

Stan, 2026-11-26 (until real call times are known): calls take ~7-8 min, a problem
call ~15. An agent on a call gets ONE line pre-dialed from 5 min (normal end) and
again from 13 min (problem call end), none between 7 and 13; nothing while they do
the disposition after hanging up. 20+ min on a call = an alert on the page only.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "083"
down_revision: Union[str, None] = "082"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLS = (("predial_after_min", "5"), ("long_call_min", "7"), ("problem_predial_min", "13"), ("long_call_alert_min", "20"))


def upgrade() -> None:
    for name, default in COLS:
        op.add_column("cold_dialer_settings", sa.Column(name, sa.Integer(), nullable=False, server_default=default))


def downgrade() -> None:
    for name, _ in COLS:
        op.drop_column("cold_dialer_settings", name)
