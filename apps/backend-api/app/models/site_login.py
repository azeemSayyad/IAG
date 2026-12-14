"""Website logins the admins share (Contacts → Websites & passwords).

The password is kept ENCRYPTED in `password_enc` (Fernet, app.security.encryption)
and is never sent in a list — only by the reveal route, which is audited.
super_admin + dev only. Soft-deleted (`deleted_at`).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class SiteLogin(Base):
    __tablename__ = "site_logins"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(String(120), nullable=False)
    url = Column(String(500), nullable=True)
    username = Column(String(255), nullable=True)
    password_enc = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)

    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    updated_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc),
    )
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("idx_site_logins_tenant_name", "tenant_id", "name"),)
