"""Cold calling: lists, leads, settings + cold columns on voice_call_attempts

Revision ID: 077
Revises: 076
Create Date: 2026-11-22

A new feature separate from the YES-reply auto dialer: upload a CSV of people
we never texted and the portal calls them (manager's "Dialer Logic" PDF).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID


revision: str = "077"
down_revision: Union[str, None] = "076"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "cold_lists",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="RUNNING"),
        sa.Column("uploaded_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("total_rows", sa.Integer, nullable=False, server_default="0"),
        sa.Column("imported", sa.Integer, nullable=False, server_default="0"),
        sa.Column("skipped_duplicates", sa.Integer, nullable=False, server_default="0"),
        sa.Column("skipped_dnc", sa.Integer, nullable=False, server_default="0"),
        sa.Column("skipped_invalid", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("idx_cold_lists_tenant", "cold_lists", ["tenant_id", "created_at"])

    op.create_table(
        "cold_leads",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("list_id", UUID(as_uuid=True), sa.ForeignKey("cold_lists.id", ondelete="CASCADE"), nullable=False),
        sa.Column("row_no", sa.Integer, nullable=False, server_default="0"),
        sa.Column("phone_number", sa.String(32), nullable=False),
        sa.Column("first_name", sa.String(120), nullable=True),
        sa.Column("last_name", sa.String(120), nullable=True),
        sa.Column("state", sa.String(8), nullable=True),
        sa.Column("details", JSONB, nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="READY"),
        sa.Column("sms_lead_id", UUID(as_uuid=True), sa.ForeignKey("sms_leads.id", ondelete="SET NULL"), nullable=True),
        sa.Column("set_dials", sa.Integer, nullable=False, server_default="0"),
        sa.Column("set_date", sa.Date, nullable=True),
        sa.Column("set_hour", sa.Integer, nullable=True),
        sa.Column("set_from", sa.String(32), nullable=True),
        sa.Column("hours_tried", sa.Integer, nullable=False, server_default="0"),
        sa.Column("days_tried", sa.Integer, nullable=False, server_default="0"),
        sa.Column("total_dials", sa.Integer, nullable=False, server_default="0"),
        sa.Column("next_dial_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_result", sa.String(20), nullable=True),
        sa.Column("last_dial_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reached_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recycled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("callback_choice", sa.String(20), nullable=True),
        sa.Column("callback_consent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_cold_leads_due", "cold_leads", ["tenant_id", "status", "next_dial_at"])
    op.create_index("idx_cold_leads_list", "cold_leads", ["list_id", "status"])
    op.create_index("idx_cold_leads_phone", "cold_leads", ["tenant_id", "phone_number"])

    op.create_table(
        "cold_dialer_settings",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False, unique=True),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("lines_per_agent", sa.Float, nullable=False, server_default="2.0"),
        sa.Column("max_lines", sa.Integer, nullable=False, server_default="5"),
        sa.Column("auto_adjust", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("ring_seconds", sa.Integer, nullable=False, server_default="25"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.add_column("voice_call_attempts", sa.Column(
        "cold_lead_id", UUID(as_uuid=True), sa.ForeignKey("cold_leads.id", ondelete="SET NULL"), nullable=True))
    op.add_column("voice_call_attempts", sa.Column("cold_waited", sa.Boolean, nullable=True))
    op.create_index("idx_voice_attempts_cold", "voice_call_attempts", ["cold_lead_id"])


def downgrade() -> None:
    op.drop_index("idx_voice_attempts_cold", table_name="voice_call_attempts")
    op.drop_column("voice_call_attempts", "cold_waited")
    op.drop_column("voice_call_attempts", "cold_lead_id")
    op.drop_table("cold_dialer_settings")
    op.drop_table("cold_leads")
    op.drop_table("cold_lists")
