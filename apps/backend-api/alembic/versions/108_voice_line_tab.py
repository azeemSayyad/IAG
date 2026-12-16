"""Which browser tab holds the agent's headset line (2026-12-16)

Revision ID: 108
Revises: 107
Create Date: 2026-12-16

Two tabs (or devices) of one agent each opened the line and hung the other's up,
every few seconds — calls reached the agent with no audio. The line now belongs
to one tab; another tab is refused unless the agent takes it over.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect


revision: str = "108"
down_revision: Union[str, None] = "107"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    cols = {c["name"] for c in inspect(op.get_bind()).get_columns("sms_queue_agents")}
    if "voice_line_tab" not in cols:
        op.add_column("sms_queue_agents", sa.Column("voice_line_tab", sa.String(40), nullable=True))


def downgrade() -> None:
    op.drop_column("sms_queue_agents", "voice_line_tab")
