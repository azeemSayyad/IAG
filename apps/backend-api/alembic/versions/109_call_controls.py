"""Call controls: hold and transfer (Stan, 2026-12-18)

Revision ID: 109
Revises: 108
Create Date: 2026-12-18

Agents can put the client on hold (music) and blind-transfer a call to another
free agent or to any phone number. Transfers are allowed per agent by an admin
(Agents page). The call keeps who transferred it and where to.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql


revision: str = "109"
down_revision: Union[str, None] = "108"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = inspect(op.get_bind())
    agents = {c["name"] for c in insp.get_columns("sms_queue_agents")}
    if "can_transfer" not in agents:
        op.add_column("sms_queue_agents", sa.Column("can_transfer", sa.Boolean(), nullable=False,
                                                    server_default="false"))
    if "can_transfer_set_by" not in agents:
        op.add_column("sms_queue_agents", sa.Column("can_transfer_set_by", postgresql.UUID(as_uuid=True),
                                                    sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    if "can_transfer_set_at" not in agents:
        op.add_column("sms_queue_agents", sa.Column("can_transfer_set_at", sa.DateTime(timezone=True), nullable=True))

    calls = {c["name"] for c in insp.get_columns("voice_call_attempts")}
    if "on_hold_at" not in calls:
        op.add_column("voice_call_attempts", sa.Column("on_hold_at", sa.DateTime(timezone=True), nullable=True))
    if "transferred_from_user_id" not in calls:
        op.add_column("voice_call_attempts", sa.Column("transferred_from_user_id", postgresql.UUID(as_uuid=True),
                                                       sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    if "transferred_to" not in calls:
        op.add_column("voice_call_attempts", sa.Column("transferred_to", sa.String(32), nullable=True))
    if "transferred_at" not in calls:
        op.add_column("voice_call_attempts", sa.Column("transferred_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for col in ("transferred_at", "transferred_to", "transferred_from_user_id", "on_hold_at"):
        op.drop_column("voice_call_attempts", col)
    for col in ("can_transfer_set_at", "can_transfer_set_by", "can_transfer"):
        op.drop_column("sms_queue_agents", col)
