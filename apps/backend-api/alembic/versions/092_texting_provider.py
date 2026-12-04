"""Texting provider switch: Telnyx or Engage Cloud

Revision ID: 092
Revises: 091
Create Date: 2026-12-04

Stan, 2026-12-01: texting moves to Engage Cloud while Telnyx keeps the calls (and
can still text until its balance is used). voice_dialer_settings.texting_provider
= which provider texts NEW conversations ("telnyx" default, so deploying changes
nothing); set_by / set_at = who flipped it last (Settings → Texting).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID


revision: str = "092"
down_revision: Union[str, None] = "091"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("voice_dialer_settings",
                  sa.Column("texting_provider", sa.String(20), nullable=False, server_default="telnyx"))
    op.add_column("voice_dialer_settings", sa.Column("texting_provider_set_by", UUID(as_uuid=True), nullable=True))
    op.add_column("voice_dialer_settings",
                  sa.Column("texting_provider_set_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("voice_dialer_settings", "texting_provider_set_at")
    op.drop_column("voice_dialer_settings", "texting_provider_set_by")
    op.drop_column("voice_dialer_settings", "texting_provider")
