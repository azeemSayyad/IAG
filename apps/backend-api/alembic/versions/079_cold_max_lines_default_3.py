"""Cold calling: "Most lines at once" defaults to 3 (was 5)

Revision ID: 079
Revises: 078
Create Date: 2026-11-24

Owner, 2026-11-24: start at 3 lines at once. 5 stays the hard ceiling (Dialer
Logic rule 1) — a manager can still raise it on the Cold Calling page. Rows still
at the old default 5 are moved to 3.
"""
from typing import Sequence, Union

from alembic import op


revision: str = "079"
down_revision: Union[str, None] = "078"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("cold_dialer_settings", "max_lines", server_default="3")
    op.execute("UPDATE cold_dialer_settings SET max_lines = 3 WHERE max_lines = 5")


def downgrade() -> None:
    op.alter_column("cold_dialer_settings", "max_lines", server_default="5")
