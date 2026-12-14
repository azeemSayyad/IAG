"""Agent work time: one row per stretch signed in to Lead Manager / the dialer

Revision ID: 102
Revises: 101
Create Date: 2026-12-14

agent_work_sessions(tenant_id, user_id, started_at, last_at), written every
minute by app.agents_admin.worktime.sample; the Sales Dashboard sums it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import UUID


revision: str = "102"
down_revision: Union[str, None] = "101"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if "agent_work_sessions" in inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "agent_work_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_agent_work_sessions_tenant_last", "agent_work_sessions", ["tenant_id", "last_at"])
    op.create_index("idx_agent_work_sessions_user_last", "agent_work_sessions", ["user_id", "last_at"])


def downgrade() -> None:
    op.drop_table("agent_work_sessions")
