import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, Index, Integer, LargeBinary, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship

from app.core.database import Base


class AgentStateLicense(Base):
    __tablename__ = "agent_state_licenses"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    agent_id = Column(UUID(as_uuid=True), ForeignKey("agents.id"), nullable=False, index=True)
    state_code = Column(String(2), nullable=False)
    license_number = Column(String(100), nullable=False)
    effective_date = Column(Date, nullable=False)
    expiration_date = Column(Date, nullable=True)
    status = Column(String(50), nullable=False, default="ACTIVE")
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    agent = relationship("Agent")

    __table_args__ = (
        Index("idx_agent_state_licenses_agent_state", "tenant_id", "agent_id", "state_code"),
        Index("idx_agent_state_licenses_expiration", "tenant_id", "expiration_date"),
    )


class AgentCarrierAppointment(Base):
    __tablename__ = "agent_carrier_appointments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    agent_id = Column(UUID(as_uuid=True), ForeignKey("agents.id"), nullable=False, index=True)
    carrier_name = Column(String(120), nullable=False)
    carrier_key = Column(String(120), nullable=False)
    state_code = Column(String(2), nullable=False)
    appointment_number = Column(String(100), nullable=True)
    effective_date = Column(Date, nullable=False)
    expiration_date = Column(Date, nullable=True)
    status = Column(String(50), nullable=False, default="ACTIVE")
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    agent = relationship("Agent")

    __table_args__ = (
        Index("idx_agent_carrier_appts_agent_carrier_state", "tenant_id", "agent_id", "carrier_key", "state_code"),
        Index("idx_agent_carrier_appts_expiration", "tenant_id", "expiration_date"),
        Index("idx_agent_carrier_appts_status", "tenant_id", "status"),
    )


class ComplianceEvent(Base):
    __tablename__ = "compliance_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    agent_id = Column(UUID(as_uuid=True), ForeignKey("agents.id"), nullable=True, index=True)
    appointment_id = Column(UUID(as_uuid=True), ForeignKey("agent_carrier_appointments.id"), nullable=True)
    deal_id = Column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=True)
    event_type = Column(String(80), nullable=False)
    carrier = Column(String(120), nullable=True)
    state = Column(String(2), nullable=True)
    message = Column(Text, nullable=False)
    severity = Column(String(30), nullable=False, default="info")
    resolved = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    agent = relationship("Agent")

    __table_args__ = (
        Index("idx_compliance_events_tenant_created", "tenant_id", "created_at"),
        Index("idx_compliance_events_type", "tenant_id", "event_type"),
        Index("idx_compliance_events_resolved", "tenant_id", "resolved"),
    )


class Deal(Base):
    __tablename__ = "deals"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    agent_id = Column(UUID(as_uuid=True), ForeignKey("agents.id"), nullable=False, index=True)
    lead_id = Column(UUID(as_uuid=True), ForeignKey("leads.id"), nullable=True, index=True)
    customer_name = Column(String(255), nullable=True)
    customer_phone = Column(String(50), nullable=True)
    customer_dob = Column(String(20), nullable=True)   # per-person date of birth
    customer_email = Column(String(255), nullable=True)
    customer_address = Column(String(255), nullable=True)
    customer_city = Column(String(120), nullable=True)
    customer_zip = Column(String(20), nullable=True)
    customer_gender = Column(String(20), nullable=True)
    customer_marital_status = Column(String(30), nullable=True)
    customer_tobacco = Column(String(20), nullable=True)   # Non-smoker | Smoker
    customer_income = Column(String(50), nullable=True)    # annual household income (freeform)
    customer_ssn = Column(String(20), nullable=True)       # "Social" (SSN) — sensitive PII
    carrier = Column(String(120), nullable=False)
    carrier_key = Column(String(120), nullable=False)
    state = Column(String(2), nullable=False)
    plan_type = Column(String(120), nullable=True)
    premium = Column(Numeric(12, 2), nullable=True)
    # 'carrier' (default — e.g. an Anthem sale) or 'eap'. Ticked per person on the
    # Add Deal form; the carrier / plan fields are filled the same way for both.
    deal_source = Column(String(20), nullable=False, default="carrier", server_default="carrier")
    # Policy breakdown for one enrollment (ACA master + ancillary dental/vision).
    # Total deals = aca_count + dental_count + vision_count. Defaults model a
    # plain single ACA policy (1/0/0) so existing behavior is unchanged.
    aca_count = Column(Integer, nullable=False, default=1, server_default="1")
    dental_count = Column(Integer, nullable=False, default=0, server_default="0")
    vision_count = Column(Integer, nullable=False, default=0, server_default="0")
    ancillary_count = Column(Integer, nullable=False, default=0, server_default="0")
    # Groups the person-deals logged in ONE Log Sale submission. Pay rules count
    # commissions per application (NULL on older rows = its own application).
    application_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    # Marketplace (FFM) application ID typed on Add Deal (required there since
    # 2026-12-16, migration 104); the same on every person of one submission.
    ffm_id = Column(String(40), nullable=True)
    # When the plan starts (app/compliance/effective_date.py, migration 105). Filled
    # from the Eastern log date; source = 'auto' | 'backfilled' | 'edited'. The DMI
    # forms read Coverage Year from it.
    effective_date = Column(Date, nullable=True)
    effective_date_source = Column(String(12), nullable=True)
    # DMI forms (app/compliance/dmi.py, migration 106): names kept apart (older
    # deals split customer_name), and what the agent typed in the DMI pop-ups so
    # they're never asked twice. Only the LAST 4 of an SSN is kept here.
    customer_first_name = Column(String(120), nullable=True)
    customer_last_name = Column(String(120), nullable=True)
    dmi_income = Column(Integer, nullable=True)          # whole dollars, annual household
    dmi_ssn_last4 = Column(String(4), nullable=True)
    # AOR check at Log Sale (app/compliance/aor.py, migration 107). Set for ACA sales:
    # the AOR the deal should have + the agent's answer. NULL = no check (older deals,
    # no ACA). aor_status: pending | confirmed | review (answered No) | not_on_cm.
    aor_status = Column(String(20), nullable=True)
    aor_basis = Column(String(20), nullable=True)
    aor_source = Column(String(10), nullable=True)
    aor_text = Column(Text, nullable=True)
    aor_answered_by = Column(UUID(as_uuid=True), nullable=True)
    aor_answered_at = Column(DateTime(timezone=True), nullable=True)
    # Trash (All Deals -> admin delete). Set = the sale is in Trash: it is hidden
    # from EVERY Deal query by core/database.py, so it stops counting toward
    # commissions and the weekly tier until an admin restores it. Never hard-deleted.
    trashed_at = Column(DateTime(timezone=True), nullable=True, index=True)
    trashed_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    # Full per-product plan detail for THIS person's deal: a list of
    # {product, carrier, tier, plan_name, premium, effective_date, decision}.
    # The aca/dental/vision counts above stay as the 0/1 flags the dashboards sum.
    products = Column(JSONB, nullable=True)
    # Call recording, attached by phone number (compliance/call_recordings.py);
    # older deals hold uploaded ones. NULL = none found. One recording can back
    # several people's deals in the same enrollment.
    recording_id = Column(UUID(as_uuid=True), ForeignKey("deal_recordings.id"), nullable=True, index=True)
    # Every call recording (list of UUID strings). recording_id above stays the
    # PRIMARY (first) for back-compat; this holds the full set for this submission.
    recording_ids = Column(JSONB, nullable=True)
    # Signed consent / scope-of-appointment paperwork for this enrollment (list of
    # deal_recordings UUID strings with kind='consent'). The Add Deal form requires one.
    consent_form_ids = Column(JSONB, nullable=True)
    status = Column(String(50), nullable=False, default="submitted")
    approval_decision = Column(String(50), nullable=True)
    approval_reason = Column(Text, nullable=True)
    submitted_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    agent = relationship("Agent")
    lead = relationship("Lead")

    __table_args__ = (
        Index("idx_deals_tenant_created", "tenant_id", "created_at"),
        Index("idx_deals_agent_created", "tenant_id", "agent_id", "created_at"),
        Index("idx_deals_approval", "tenant_id", "approval_decision"),
    )


class DealEffectiveDateChange(Base):
    """One edit of a deal's effective date: old, new, who, when (migration 105)."""
    __tablename__ = "deal_effective_date_changes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    deal_id = Column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False, index=True)
    old_date = Column(Date, nullable=True)
    new_date = Column(Date, nullable=False)
    changed_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    changed_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class DealDmiForm(Base):
    """A DMI form made for a deal: which, by whom, when. The PDF itself is never stored."""
    __tablename__ = "deal_dmi_forms"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    deal_id = Column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False, index=True)
    kind = Column(String(30), nullable=False)
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class UserSignature(Base):
    """A user's cursive signature for DMI forms: their typed name drawn in a
    script font, saved as a transparent PNG (one per user, changeable)."""
    __tablename__ = "user_signatures"

    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), primary_key=True)
    typed_name = Column(String(120), nullable=False)
    style = Column(String(40), nullable=True)
    png = Column(LargeBinary, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))


class AgentCarrierMix(Base):
    """One uploaded version of an agent's carrier mix: which carriers they sell in
    which state, and how (HealthSherpa AOR / Direct Appointment / Not available).
    The newest row per user is live; older ones stay as history (migration 107)."""
    __tablename__ = "agent_carrier_mixes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    rows = Column(JSONB, nullable=False)
    filename = Column(String(255), nullable=True)
    uploaded_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    uploaded_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class DealApprovalLog(Base):
    __tablename__ = "deal_approval_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    deal_id = Column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False, index=True)
    agent_id = Column(UUID(as_uuid=True), ForeignKey("agents.id"), nullable=False, index=True)
    carrier = Column(String(120), nullable=False)
    state = Column(String(2), nullable=False)
    decision = Column(String(50), nullable=False)
    reason = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    deal = relationship("Deal")
    agent = relationship("Agent")

    __table_args__ = (
        Index("idx_deal_approval_logs_tenant_created", "tenant_id", "created_at"),
        Index("idx_deal_approval_logs_decision", "tenant_id", "decision"),
    )


class DealRecording(Base):
    """Audio of a call (saved by the dialer, attached to sales by phone number) or
    a consent form uploaded on the Add Deal form. Stored in S3 when configured, otherwise
    inline in the DB so the upload always works on any deploy. One recording can
    back several deals (one per person in a household enrollment) via
    deals.recording_id."""

    __tablename__ = "deal_recordings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    agent_id = Column(UUID(as_uuid=True), ForeignKey("agents.id"), nullable=True, index=True)
    filename = Column(String(255), nullable=True)
    content_type = Column(String(100), nullable=True)
    # 'recording' -> audio/video of the sales call; 'consent' -> a signed consent form
    # (PDF/image/doc) uploaded on the same Add Deal form. Same storage, different gate.
    kind = Column(String(20), nullable=False, default="recording", server_default="recording")
    byte_size = Column(Integer, nullable=False, default=0, server_default="0")
    # 'db' -> bytes live in `data`; 's3' -> object at s3_bucket/s3_key.
    storage = Column(String(10), nullable=False, default="db", server_default="db")
    data = Column(LargeBinary, nullable=True)
    s3_bucket = Column(String(255), nullable=True)
    s3_key = Column(String(512), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    agent = relationship("Agent")

    __table_args__ = (
        Index("idx_deal_recordings_tenant_created", "tenant_id", "created_at"),
    )
