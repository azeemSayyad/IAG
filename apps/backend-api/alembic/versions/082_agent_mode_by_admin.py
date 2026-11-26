"""Agents' dialer campaign is set by an admin (who + when)

Revision ID: 082
Revises: 081
Create Date: 2026-11-26

Stan, 2026-11-26: agents only pick Leads or Dialer; an admin decides which
dialer campaigns (Auto dialer / Power Dialer / both) each agent takes calls for.
sms_queue_agents.voice_mode stays the routing field; these record who set it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID


revision: str = "082"
down_revision: Union[str, None] = "081"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sms_queue_agents", sa.Column("voice_mode_set_by", UUID(as_uuid=True),
                                                sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("sms_queue_agents", sa.Column("voice_mode_set_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("sms_queue_agents", "voice_mode_set_at")
    op.drop_column("sms_queue_agents", "voice_mode_set_by")
