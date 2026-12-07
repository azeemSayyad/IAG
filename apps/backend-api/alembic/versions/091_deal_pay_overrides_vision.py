"""One-time deal pay exceptions + vision pay

Revision ID: 091
Revises: 090
Create Date: 2026-12-07

Stan, 2026-12-07:
  * deal_pay_overrides — an admin sets ONE deal's pay (e.g. an ancillary deal
    worth $70 instead of $20). The agent sees what the deal is worth.
  * Vision: $10 per vision sale, $20 for a household of 3+. Saved as a NEW
    pay-rules version (only where vision was still "not offered"), so closed
    weeks keep the version they closed under.
Idempotent.
"""
import json
import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import UUID


revision: str = "091"
down_revision: Union[str, None] = "090"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if not insp.has_table("deal_pay_overrides"):
        op.create_table(
            "deal_pay_overrides",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("deal_id", UUID(as_uuid=True), sa.ForeignKey("deals.id", ondelete="CASCADE"), nullable=False),
            sa.Column("agent_id", UUID(as_uuid=True), sa.ForeignKey("agents.id"), nullable=False),
            sa.Column("cents", sa.Integer(), nullable=False),
            sa.Column("reason", sa.String(500), nullable=False),
            sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        )
        op.create_index("ix_deal_pay_overrides_tenant_id", "deal_pay_overrides", ["tenant_id"])
        op.create_index("ix_deal_pay_overrides_deal_id", "deal_pay_overrides", ["deal_id"])
        op.create_index("ix_deal_pay_overrides_agent_id", "deal_pay_overrides", ["agent_id"])

    # Vision $10 / $20 (3+) — a new rules version on top of each tenant's latest.
    if insp.has_table("pay_rules"):
        latest = bind.execute(sa.text(
            "SELECT DISTINCT ON (tenant_id) tenant_id, rules, starts_on FROM pay_rules "
            "ORDER BY tenant_id, created_at DESC")).fetchall()
        for tenant_id, rules, starts_on in latest:
            rules = dict(rules or {})
            if rules.get("vision_cents") is not None:
                continue
            rules["vision_cents"] = 1000
            rules["vision_large_cents"] = 2000
            bind.execute(sa.text(
                "INSERT INTO pay_rules (id, tenant_id, rules, starts_on, created_at) "
                "VALUES (:id, :t, CAST(:r AS jsonb), :s, now())"),
                {"id": str(uuid.uuid4()), "t": str(tenant_id), "r": json.dumps(rules), "s": starts_on})


def downgrade() -> None:
    insp = inspect(op.get_bind())
    if insp.has_table("deal_pay_overrides"):
        op.drop_table("deal_pay_overrides")
