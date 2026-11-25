"""Agents pick WHICH calls they take: YES-reply (auto dialer) or cold calls

Revision ID: 078
Revises: 077
Create Date: 2026-11-23

Lead Manager's chooser gets a third card, "Cold calls". sms_queue_agents.voice_mode
says which calls a voice_ready agent takes: 'yes' (texting / auto dialer, the
default — everyone today) or 'cold' (app/cold_dialer).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "078"
down_revision: Union[str, None] = "077"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sms_queue_agents", sa.Column("voice_mode", sa.String(10), nullable=False, server_default="yes"))


def downgrade() -> None:
    op.drop_column("sms_queue_agents", "voice_mode")
