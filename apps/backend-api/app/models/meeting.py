"""Internal meetings held on Google Meet. The portal keeps the link, the time and
who is invited; the video itself is never ours."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base


class Meeting(Base):
    __tablename__ = "meetings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    title = Column(String(160), nullable=False)
    notes = Column(Text, nullable=True)
    link = Column(String(500), nullable=False)   # Meet link, or Zoom's join_url (opens the Zoom app)
    provider = Column(String(10), nullable=False, default="meet", server_default="meet")   # meet | zoom
    zoom_meeting_id = Column(String(32), nullable=True)    # Zoom meeting number (joined inside the portal)
    zoom_passcode = Column(String(40), nullable=True)
    starts_at = Column(DateTime(timezone=True), nullable=False)
    minutes = Column(Integer, nullable=False, default=60, server_default="60")
    # Invited users as id strings. NULL = everyone, people who join the company later included.
    user_ids = Column(JSONB(none_as_null=True), nullable=True)
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    ended_at = Column(DateTime(timezone=True), nullable=True)       # an admin pressed "Mark done"
    cancelled_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("idx_meetings_tenant_starts", "tenant_id", "starts_at"),)
