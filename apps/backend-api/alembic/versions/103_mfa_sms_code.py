"""Super_admin sign-in code by TEXT; the authenticator app stays for dev only (2026-12-14)

Revision ID: 103
Revises: 102
Create Date: 2026-12-14

Adds the one pending texted code per user (encrypted, so scripts/login_code.py can
read it out when no texting provider can send). The authenticator columns from 101
(mfa_secret_enc / mfa_enabled_at / mfa_last_step) stay for the dev role; only the
backup codes go. mfa_failed / mfa_reset_at stay (5 wrong codes = password again).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import JSON


revision: str = "103"
down_revision: Union[str, None] = "102"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW = [
    ("mfa_code_enc", sa.Text()),
    ("mfa_code_expires_at", sa.DateTime(timezone=True)),
    ("mfa_code_sent_at", sa.DateTime(timezone=True)),
]
_OLD = [
    ("mfa_backup_codes", JSON()),
]


def _cols() -> set[str]:
    return {c["name"] for c in inspect(op.get_bind()).get_columns("users")}


def upgrade() -> None:
    have = _cols()
    for name, typ in _NEW:
        if name not in have:
            op.add_column("users", sa.Column(name, typ, nullable=True))
    for name, _ in _OLD:
        if name in have:
            op.drop_column("users", name)


def downgrade() -> None:
    have = _cols()
    for name, typ in _OLD:
        if name not in have:
            op.add_column("users", sa.Column(name, typ, nullable=True))
    for name, _ in _NEW:
        if name in have:
            op.drop_column("users", name)
