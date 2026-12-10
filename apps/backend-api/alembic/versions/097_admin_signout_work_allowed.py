"""Admin Log out (whole portal) + which systems an agent may use

Revision ID: 097
Revises: 096
Create Date: 2026-12-10

Stan, 2026-12-10:
- Log out on the Agents page, always there: signs the person out of the WHOLE
  portal (they sign in again). On a call it waits until the call is over and the
  result is saved. users.signed_out_at = every sign-in issued before it is refused;
  sms_queue_agents.logout_pending_* = a log out waiting for the call to end.
- An admin can turn off Leads or Dialer for an agent (or keep both), just for
  today or until changed: sms_queue_agents.work_allowed (both | sms | dialer),
  work_allowed_until NULL = until changed.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID


revision: str = "097"
down_revision: Union[str, None] = "096"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("signed_out_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sms_queue_agents", sa.Column("logout_pending_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sms_queue_agents", sa.Column(
        "logout_pending_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("sms_queue_agents", sa.Column("logout_message", sa.String(300), nullable=True))
    op.add_column("sms_queue_agents", sa.Column(
        "work_allowed", sa.String(10), nullable=False, server_default="both"))
    op.add_column("sms_queue_agents", sa.Column("work_allowed_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sms_queue_agents", sa.Column(
        "work_allowed_set_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("sms_queue_agents", sa.Column("work_allowed_set_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for col in ("work_allowed_set_at", "work_allowed_set_by", "work_allowed_until", "work_allowed",
                "logout_message", "logout_pending_by", "logout_pending_at"):
        op.drop_column("sms_queue_agents", col)
    op.drop_column("users", "signed_out_at")
