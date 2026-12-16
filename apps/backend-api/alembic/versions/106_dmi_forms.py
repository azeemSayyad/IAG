"""DMI auto-fill forms (2026-12-16)

Revision ID: 106
Revises: 105
Create Date: 2026-12-16

- deals.customer_first_name / customer_last_name: kept apart for the forms (older
  deals split customer_name).
- deals.dmi_income (whole dollars) / dmi_ssn_last4: what the agent typed in the DMI
  pop-ups, so they are never asked twice. Only the last 4 of an SSN is kept here.
- deal_dmi_forms: which form was made for a deal, by whom, when (the PDF is not stored).
- user_signatures: each user's cursive signature (transparent PNG) for the forms.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import UUID


revision: str = "106"
down_revision: Union[str, None] = "105"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DEAL_COLS = [
    ("customer_first_name", sa.String(120)),
    ("customer_last_name", sa.String(120)),
    ("dmi_income", sa.Integer()),
    ("dmi_ssn_last4", sa.String(4)),
]


def upgrade() -> None:
    insp = inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("deals")}
    for name, typ in _DEAL_COLS:
        if name not in have:
            op.add_column("deals", sa.Column(name, typ, nullable=True))
    tables = insp.get_table_names()
    if "deal_dmi_forms" not in tables:
        op.create_table(
            "deal_dmi_forms",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("deal_id", UUID(as_uuid=True), sa.ForeignKey("deals.id"), nullable=False, index=True),
            sa.Column("kind", sa.String(30), nullable=False),
            sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if "user_signatures" not in tables:
        op.create_table(
            "user_signatures",
            sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), primary_key=True),
            sa.Column("typed_name", sa.String(120), nullable=False),
            sa.Column("style", sa.String(40), nullable=True),
            sa.Column("png", sa.LargeBinary(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    insp = inspect(op.get_bind())
    for t in ("user_signatures", "deal_dmi_forms"):
        if t in insp.get_table_names():
            op.drop_table(t)
    have = {c["name"] for c in insp.get_columns("deals")}
    for name, _ in _DEAL_COLS:
        if name in have:
            op.drop_column("deals", name)
