"""Which portal page each user last had open (apps/frontendall/presence.js), for
the Agents page. One row per user, overwritten by every beat."""

from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class UserPresence(Base):
    __tablename__ = "user_presence"

    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    page = Column(String(300), nullable=True)      # path + hash, e.g. /sms/#/queue
    title = Column(String(200), nullable=True)     # document.title
    visible = Column(Boolean, nullable=False, default=True, server_default="true")
    seen_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
