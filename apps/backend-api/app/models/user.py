import uuid
from datetime import datetime, timezone

from sqlalchemy import BigInteger, Column, String, Integer, DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID, JSON
from sqlalchemy.orm import relationship

from app.core.database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    email = Column(String(255), nullable=False, unique=True)
    password_hash = Column(String(255), nullable=False)
    first_name = Column(String(100), nullable=False)
    last_name = Column(String(100), nullable=False)
    role = Column(String(50), nullable=False, default="agent")
    status = Column(String(50), nullable=False, default="active")
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    failed_login_attempts = Column(Integer, nullable=False, default=0)
    locked_until = Column(DateTime(timezone=True), nullable=True)
    # An admin signed them out of the portal (migration 097): every token issued
    # before this is refused (core.security.signed_out).
    signed_out_at = Column(DateTime(timezone=True), nullable=True)
    # Second sign-in step (migrations 101 + 103, app/auth/mfa.py).
    # dev: authenticator app — secret (encrypted), confirmed at, last 30 s step used.
    mfa_secret_enc = Column(Text, nullable=True)
    mfa_enabled_at = Column(DateTime(timezone=True), nullable=True)
    mfa_last_step = Column(BigInteger, nullable=True)
    # super_admin: texted code.
    mfa_code_enc = Column(Text, nullable=True)          # pending code, encrypted
    mfa_code_expires_at = Column(DateTime(timezone=True), nullable=True)
    mfa_code_sent_at = Column(DateTime(timezone=True), nullable=True)
    mfa_failed = Column(Integer, nullable=True)
    mfa_reset_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    preferences = Column(JSON, nullable=True, default=dict)
    # Profile photo: S3 object (bucket/key) when S3 is configured — the same
    # client as training videos and deal consent forms (app/auth/avatar.py).
    # `avatar_url` is only the inline data-URL fallback when S3 isn't set up.
    avatar_url = Column(Text, nullable=True)
    avatar_s3_bucket = Column(String(255), nullable=True)
    avatar_s3_key = Column(String(512), nullable=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    tenant = relationship("Tenant", back_populates="users")
    agent = relationship("Agent", back_populates="user", uselist=False)
