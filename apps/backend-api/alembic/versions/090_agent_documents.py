"""Agents page: hiring documents per person

Revision ID: 090
Revises: 089
Create Date: 2026-12-07

Stan, 2026-12-07: an "Add documents" option next to each agent to keep every file
about hiring them, downloadable later. Bytes in S3 when configured, else inline.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID


revision: str = "090"
down_revision: Union[str, None] = "089"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "agent_documents",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(120), nullable=True),
        sa.Column("byte_size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("storage", sa.String(10), nullable=False, server_default="db"),
        sa.Column("s3_key", sa.String(600), nullable=True),
        sa.Column("data", sa.LargeBinary(), nullable=True),
        sa.Column("uploaded_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("idx_agent_documents_user", "agent_documents", ["tenant_id", "user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("idx_agent_documents_user", table_name="agent_documents")
    op.drop_table("agent_documents")
