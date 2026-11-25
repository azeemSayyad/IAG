"""Auto Dialer text campaigns: soft remove (deleted_at)

Revision ID: 080
Revises: 079
Create Date: 2026-11-24

Owner, 2026-11-24: past campaigns can be removed from the Auto Dialer page. A
campaign that already texted is hidden, not deleted: its texts stay so a late
reply is still matched, and today's send count stays right.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "080"
down_revision: Union[str, None] = "079"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("text_campaigns", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("text_campaigns", "deleted_at")
