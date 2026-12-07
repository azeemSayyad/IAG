"""Files kept for each person on the Agents page (Stan, 2026-12-07): everything about
hiring them (contracts, licenses, IDs...), uploaded by an admin and downloadable later.
Bytes live in S3 when configured, else inline (same rule as onboarding documents)."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, LargeBinary, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AgentDocument(Base):
    __tablename__ = "agent_documents"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)  # whose file
    filename = Column(String(255), nullable=False)
    content_type = Column(String(120), nullable=True)
    byte_size = Column(Integer, nullable=False, default=0)
    storage = Column(String(10), nullable=False, default="db")      # s3 | db
    s3_key = Column(String(600), nullable=True)
    data = Column(LargeBinary, nullable=True)                       # when S3 isn't configured
    uploaded_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    deleted_at = Column(DateTime(timezone=True), nullable=True)     # removed: hidden, bytes kept

    __table_args__ = (Index("idx_agent_documents_user", "tenant_id", "user_id", "created_at"),)
