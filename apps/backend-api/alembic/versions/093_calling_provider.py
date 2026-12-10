"""Calling provider switch: SignalWire or Telnyx

Revision ID: 093
Revises: 092
Create Date: 2026-12-10

Stan, 2026-12-10: Telnyx deactivated our account, every call moves to SignalWire.
The Telnyx calling code stays; voice_dialer_settings.calling_provider picks which
carrier places and controls calls (Settings → Calling). Default "signalwire".
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID


revision: str = "093"
down_revision: Union[str, None] = "092"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("voice_dialer_settings",
                  sa.Column("calling_provider", sa.String(20), nullable=False, server_default="signalwire"))
    op.add_column("voice_dialer_settings", sa.Column("calling_provider_set_by", UUID(as_uuid=True), nullable=True))
    op.add_column("voice_dialer_settings",
                  sa.Column("calling_provider_set_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("voice_dialer_settings", "calling_provider_set_at")
    op.drop_column("voice_dialer_settings", "calling_provider_set_by")
    op.drop_column("voice_dialer_settings", "calling_provider")
