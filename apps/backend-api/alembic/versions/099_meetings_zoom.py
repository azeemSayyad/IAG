"""Meetings: Zoom meetings inside the portal

Revision ID: 099
Revises: 098
Create Date: 2026-12-11

A meeting is either a pasted Google Meet link (as before) or a Zoom meeting the
portal creates on our Zoom account and people join inside the portal.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "099"
down_revision: Union[str, None] = "098"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("meetings", sa.Column("provider", sa.String(10), nullable=False, server_default="meet"))
    op.add_column("meetings", sa.Column("zoom_meeting_id", sa.String(32), nullable=True))
    op.add_column("meetings", sa.Column("zoom_passcode", sa.String(40), nullable=True))
    op.alter_column("meetings", "link", type_=sa.String(500))


def downgrade() -> None:
    op.alter_column("meetings", "link", type_=sa.String(300))
    op.drop_column("meetings", "zoom_passcode")
    op.drop_column("meetings", "zoom_meeting_id")
    op.drop_column("meetings", "provider")
