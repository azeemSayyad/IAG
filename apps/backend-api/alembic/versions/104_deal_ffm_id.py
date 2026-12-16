"""FFM ID on a logged sale (Add Deal, required) (2026-12-16)

Revision ID: 104
Revises: 103
Create Date: 2026-12-16

The Marketplace (FFM) application ID the agent types on Add Deal. One per Log Sale
submission, saved on every person's deal. NULL on deals logged before this.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect


revision: str = "104"
down_revision: Union[str, None] = "103"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _cols() -> set[str]:
    return {c["name"] for c in inspect(op.get_bind()).get_columns("deals")}


def upgrade() -> None:
    if "ffm_id" not in _cols():
        op.add_column("deals", sa.Column("ffm_id", sa.String(40), nullable=True))


def downgrade() -> None:
    if "ffm_id" in _cols():
        op.drop_column("deals", "ffm_id")
