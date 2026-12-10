"""sms_messages.our_number: which of our numbers a text went from / came to

Revision ID: 095
Revises: 094
Create Date: 2026-12-10

The Auto Dialer inbox's info button shows the number and carrier of every text
and call (Azeem, 2026-12-10). Calls and campaign texts already keep it; inbox
texts and replies didn't. Older rows stay NULL ("not recorded").
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "095"
down_revision: Union[str, None] = "094"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sms_messages", sa.Column("our_number", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("sms_messages", "our_number")
