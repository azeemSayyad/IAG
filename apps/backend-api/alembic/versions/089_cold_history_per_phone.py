"""Power Dialer: remember every number across lists (re-upload continues)

Revision ID: 089
Revises: 088
Create Date: 2026-12-06

Stan, 2026-12-06: deleting and re-uploading a list started everyone over (called
twice a day, FL/OK limit bypassed). Now a number called before continues its plan
on the new list. cold_lists.continued = rows that carried an earlier plan over;
skipped_talked = rows skipped because they talked to an agent in the last 30 days.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "089"
down_revision: Union[str, None] = "088"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cold_lists", sa.Column("continued", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("cold_lists", sa.Column("skipped_talked", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("cold_lists", "skipped_talked")
    op.drop_column("cold_lists", "continued")
