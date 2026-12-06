"""Power Dialer: wait up to 2 s on pickup for the voicemail detector

Revision ID: 088
Revises: 087
Create Date: 2026-12-06

Stan, 2026-12-06 (Azeem's plan): voicemails were reaching agents. On pickup the
call waits up to 2 s in silence for the detector; "voicemail" -> hung up, never
reaches an agent; "person" or 2 s -> put through. voice_call_attempts.amd:
waiting (the 2 s are running) | human | machine | NULL (no verdict yet).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "088"
down_revision: Union[str, None] = "087"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("voice_call_attempts", sa.Column("amd", sa.String(10), nullable=True))


def downgrade() -> None:
    op.drop_column("voice_call_attempts", "amd")
