"""Agents page: where each user is in the portal + listen to an agent any time

Revision ID: 087
Revises: 086
Create Date: 2026-12-06

Stan, 2026-12-06: one page to see every agent, their day, and listen to them.
* user_presence: the portal page each user last had open (presence.js beacon).
* voice_monitors.agent_user_id: a listen session that follows one AGENT (their
  own room between calls, the call's room during one) instead of one call, so
  attempt_id may be NULL while they sit between calls. room = where the
  listener is now.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID


revision: str = "087"
down_revision: Union[str, None] = "086"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_presence",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("page", sa.String(300), nullable=True),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("visible", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_user_presence_tenant", "user_presence", ["tenant_id"])
    op.alter_column("voice_monitors", "attempt_id", nullable=True)
    op.add_column("voice_monitors", sa.Column(
        "agent_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True))
    op.add_column("voice_monitors", sa.Column("room", sa.String(80), nullable=True))


def downgrade() -> None:
    op.drop_column("voice_monitors", "room")
    op.drop_column("voice_monitors", "agent_user_id")
    op.execute("DELETE FROM voice_monitors WHERE attempt_id IS NULL")
    op.alter_column("voice_monitors", "attempt_id", nullable=False)
    op.drop_index("idx_user_presence_tenant", table_name="user_presence")
    op.drop_table("user_presence")
