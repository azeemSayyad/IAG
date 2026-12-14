"""Which portal page each user last had open (apps/frontendall/presence.js), for
the Agents page. One row per user, overwritten by every beat."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, String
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


class AgentWorkSession(Base):
    """A stretch of time a person was signed in to Lead Manager / the dialer
    (sms_queue_agents status not OFFLINE / NOT_WORKING). Written by
    app.agents_admin.worktime.sample every minute: an open stretch's last_at is
    moved to now; a gap over GAP starts a new row. Sales Dashboard 'work time'."""

    __tablename__ = "agent_work_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    last_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("idx_agent_work_sessions_tenant_last", "tenant_id", "last_at"),
        Index("idx_agent_work_sessions_user_last", "user_id", "last_at"),
    )
