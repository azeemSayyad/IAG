"""Effective date on every deal + a log of every change (2026-12-16)

Revision ID: 105
Revises: 104
Create Date: 2026-12-16

deals.effective_date is filled from the Eastern date the sale was logged
(app/compliance/effective_date.py has the rules); effective_date_source says how:
'auto', 'backfilled' (set here for deals logged before) or 'edited'. Every edit
writes a deal_effective_date_changes row (old, new, who, when).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import UUID


revision: str = "105"
down_revision: Union[str, None] = "104"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Same rules as effective_date.auto_date, on the Eastern log date.
_BACKFILL = """
UPDATE deals SET effective_date_source = 'backfilled', effective_date = (
  SELECT CASE
    WHEN EXTRACT(MONTH FROM d) = 11 OR (EXTRACT(MONTH FROM d) = 12 AND EXTRACT(DAY FROM d) <= 15)
      THEN make_date(EXTRACT(YEAR FROM d)::int + 1, 1, 1)
    WHEN EXTRACT(MONTH FROM d) = 12
      THEN make_date(EXTRACT(YEAR FROM d)::int + 1, 2, 1)
    WHEN EXTRACT(MONTH FROM d) = 1 AND EXTRACT(DAY FROM d) <= 15
      THEN make_date(EXTRACT(YEAR FROM d)::int, 2, 1)
    ELSE (date_trunc('month', d) + interval '1 month')::date
  END
  FROM (SELECT (deals.created_at AT TIME ZONE 'America/New_York')::date AS d) s
)
WHERE effective_date IS NULL
"""


def upgrade() -> None:
    insp = inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns("deals")}
    if "effective_date" not in cols:
        op.add_column("deals", sa.Column("effective_date", sa.Date(), nullable=True))
    if "effective_date_source" not in cols:
        op.add_column("deals", sa.Column("effective_date_source", sa.String(12), nullable=True))
    if "deal_effective_date_changes" not in insp.get_table_names():
        op.create_table(
            "deal_effective_date_changes",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("deal_id", UUID(as_uuid=True), sa.ForeignKey("deals.id"), nullable=False, index=True),
            sa.Column("old_date", sa.Date(), nullable=True),
            sa.Column("new_date", sa.Date(), nullable=False),
            sa.Column("changed_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    op.execute(_BACKFILL)


def downgrade() -> None:
    insp = inspect(op.get_bind())
    if "deal_effective_date_changes" in insp.get_table_names():
        op.drop_table("deal_effective_date_changes")
    cols = {c["name"] for c in insp.get_columns("deals")}
    for name in ("effective_date_source", "effective_date"):
        if name in cols:
            op.drop_column("deals", name)
