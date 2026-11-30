"""Power Dialer: agents per list (campaign) + Medicare permission

Revision ID: 084
Revises: 083
Create Date: 2026-11-30

Stan, 2026-11-30: agents are hired per product (Medicare, ACA, ...), so each list
has its own agents. cold_lists.agent_ids = the users who take that list's calls
(NULL / empty = every Power Dialer agent, as before). medicare_ok = the uploader
confirmed these people gave permission to be contacted, so Medicare rows are kept.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision: str = "084"
down_revision: Union[str, None] = "083"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cold_lists", sa.Column("agent_ids", JSONB(), nullable=True))
    op.add_column("cold_lists", sa.Column("medicare_ok", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("cold_lists", "medicare_ok")
    op.drop_column("cold_lists", "agent_ids")
