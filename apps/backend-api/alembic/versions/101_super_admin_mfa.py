"""Two-step sign-in (authenticator app) for super_admin accounts

Revision ID: 101
Revises: 100
Create Date: 2026-12-14

users.mfa_secret_enc      authenticator secret, encrypted (app.security.encryption);
                          set but mfa_enabled_at NULL = set-up started, not confirmed
users.mfa_enabled_at      when the person confirmed their first code
users.mfa_last_step       last 30-second step used (a code works once)
users.mfa_backup_codes    sha256 hashes of the unused one-time backup codes
users.mfa_failed          wrong codes in a row on the code screen
users.mfa_reset_at        code-screen tickets issued before this are refused
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import JSON


revision: str = "101"
down_revision: Union[str, None] = "100"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLS = [
    ("mfa_secret_enc", sa.Text()),
    ("mfa_enabled_at", sa.DateTime(timezone=True)),
    ("mfa_last_step", sa.BigInteger()),
    ("mfa_backup_codes", JSON()),
    ("mfa_failed", sa.Integer()),
    ("mfa_reset_at", sa.DateTime(timezone=True)),
]


def upgrade() -> None:
    have = {c["name"] for c in inspect(op.get_bind()).get_columns("users")}
    for name, typ in _COLS:
        if name not in have:
            op.add_column("users", sa.Column(name, typ, nullable=True))


def downgrade() -> None:
    have = {c["name"] for c in inspect(op.get_bind()).get_columns("users")}
    for name, _ in reversed(_COLS):
        if name in have:
            op.drop_column("users", name)
