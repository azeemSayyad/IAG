"""Carrier mix (CM) per agent + AOR check at Log Sale (2026-12-16)

Revision ID: 107
Revises: 106
Create Date: 2026-12-16

- agent_carrier_mixes: every uploaded version of an agent's carrier mix (rows =
  [{state, carrier, sales_basis}]); the newest is the live one, older kept with dates.
- deals.aor_*: the AOR the deal should have (worked out at Log Sale for ACA sales)
  and the agent's answer. aor_status: pending | confirmed | review | not_on_cm.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import JSONB, UUID


revision: str = "107"
down_revision: Union[str, None] = "106"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DEAL_COLS = [
    ("aor_status", sa.String(20)),
    ("aor_basis", sa.String(20)),       # hs | direct | not_on_cm
    ("aor_source", sa.String(10)),      # cm | eap (no carrier mix uploaded)
    ("aor_text", sa.Text()),
    ("aor_answered_by", UUID(as_uuid=True)),
    ("aor_answered_at", sa.DateTime(timezone=True)),
]


def upgrade() -> None:
    insp = inspect(op.get_bind())
    if "agent_carrier_mixes" not in insp.get_table_names():
        op.create_table(
            "agent_carrier_mixes",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False, index=True),
            sa.Column("rows", JSONB(), nullable=False),
            sa.Column("filename", sa.String(255), nullable=True),
            sa.Column("uploaded_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    have = {c["name"] for c in insp.get_columns("deals")}
    for name, typ in _DEAL_COLS:
        if name not in have:
            op.add_column("deals", sa.Column(name, typ, nullable=True))
    if "ix_deals_aor_status" not in {i["name"] for i in insp.get_indexes("deals")}:
        op.create_index("ix_deals_aor_status", "deals", ["tenant_id", "aor_status"])


def downgrade() -> None:
    insp = inspect(op.get_bind())
    if "ix_deals_aor_status" in {i["name"] for i in insp.get_indexes("deals")}:
        op.drop_index("ix_deals_aor_status", table_name="deals")
    have = {c["name"] for c in insp.get_columns("deals")}
    for name, _ in _DEAL_COLS:
        if name in have:
            op.drop_column("deals", name)
    if "agent_carrier_mixes" in insp.get_table_names():
        op.drop_table("agent_carrier_mixes")
