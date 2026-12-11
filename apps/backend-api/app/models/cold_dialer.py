"""Cold calling (app/cold_dialer) — lists we never texted, dialed by the portal.

Separate from the YES-reply auto dialer (app/voice_dialer): own lists, own
leads, own settings. Calls themselves are ordinary `voice_call_attempts` rows
with `cold_lead_id` set, so recordings, listen-in and the agent's live-call
screen work exactly as for the YES dialer.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, Date, DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ColdList(Base):
    """One uploaded CSV = one cold-calling campaign (the 3% abandon rule is
    counted per list)."""

    __tablename__ = "cold_lists"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name = Column(String(255), nullable=False)
    status = Column(String(20), nullable=False, default="RUNNING")  # RUNNING | PAUSED
    uploaded_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    total_rows = Column(Integer, nullable=False, default=0)
    imported = Column(Integer, nullable=False, default=0)
    skipped_duplicates = Column(Integer, nullable=False, default=0)
    skipped_dnc = Column(Integer, nullable=False, default=0)
    skipped_invalid = Column(Integer, nullable=False, default=0)
    skipped_medicare = Column(Integer, nullable=False, default=0)    # Medicare rows: never cold called (CMS)
    skipped_sold = Column(Integer, nullable=False, default=0)        # already a client (compliance/sold.py)
    continued = Column(Integer, nullable=False, default=0)           # carried an earlier list's plan over (migration 089)
    skipped_talked = Column(Integer, nullable=False, default=0)      # talked to an agent in the last TALKED_DAYS
    # National Do-Not-Call scrub (FTC: at most 31 days old when we call). NULL = not
    # checked -> the list doesn't dial (schedule.dnc_fresh).
    dnc_checked_on = Column(Date, nullable=True)
    # Agents who take this list's calls (user id strings). NULL / [] = every
    # Power Dialer agent. Stan 2026-11-30: Medicare agents get Medicare lists only…
    agent_ids = Column(JSONB, nullable=True)
    # Uploader confirmed permission to contact -> Medicare rows kept (CMS).
    medicare_ok = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("idx_cold_lists_tenant", "tenant_id", "created_at"),)


class ColdLead(Base):
    """One person on a cold list and where they are in the dialing plan.

    status: READY (waiting for its next 3-dial set) | DIALING (a call is in
    flight) | CALLBACK (a person answered but never reached an agent — called
    again first) | REACHED (talked to an agent; handed to the normal lead flow)
    | RECYCLED (no answer in all 12 hours) | DNC | REMOVED.

    A day's attempt = up to 3 dials in a row (set_dials counts them). Each day
    uses an hour not tried before (hours_tried: bit 0 = 9 am … bit 11 = 8 pm,
    client's local time); all 12 hours tried -> RECYCLED."""

    __tablename__ = "cold_leads"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    list_id = Column(UUID(as_uuid=True), ForeignKey("cold_lists.id", ondelete="CASCADE"), nullable=False)
    row_no = Column(Integer, nullable=False, default=0)          # order in the file
    phone_number = Column(String(32), nullable=False)            # +1XXXXXXXXXX
    first_name = Column(String(120), nullable=True)
    last_name = Column(String(120), nullable=True)
    state = Column(String(8), nullable=True)                     # 2-letter code
    details = Column(JSONB, nullable=True)                       # {"fields": [[label, value], ...], "address": ...}

    status = Column(String(20), nullable=False, default="READY")
    sms_lead_id = Column(UUID(as_uuid=True), ForeignKey("sms_leads.id", ondelete="SET NULL"), nullable=True)

    set_dials = Column(Integer, nullable=False, default=0)       # dials made in today's set (0-3)
    set_date = Column(Date, nullable=True)                       # client-local day of the last set
    set_hour = Column(Integer, nullable=True)                    # client-local hour that set started
    set_from = Column(String(32), nullable=True)                 # caller ID used for the whole set
    hours_tried = Column(Integer, nullable=False, default=0)     # bitmask of 9am..8pm
    days_tried = Column(Integer, nullable=False, default=0)      # finished sets
    day_sets = Column(Integer, nullable=False, default=0, server_default="0")   # attempts started on set_date (migration 098)
    total_dials = Column(Integer, nullable=False, default=0)
    next_dial_at = Column(DateTime(timezone=True), nullable=True)
    last_result = Column(String(20), nullable=True)
    last_dial_at = Column(DateTime(timezone=True), nullable=True)
    reached_at = Column(DateTime(timezone=True), nullable=True)
    recycled_at = Column(DateTime(timezone=True), nullable=True)
    # Rule 7: after 5 min on hold the person picks a call-back time on the keypad;
    # pressing it is their authorization to call them back.
    callback_choice = Column(String(20), nullable=True)      # HOUR | TODAY | TOMORROW_AM | TOMORROW_PM
    callback_consent_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)

    __table_args__ = (
        Index("idx_cold_leads_due", "tenant_id", "status", "next_dial_at"),
        Index("idx_cold_leads_list", "list_id", "status"),
        Index("idx_cold_leads_phone", "tenant_id", "phone_number"),
    )


class ColdDialerSettings(Base):
    """Per-tenant switch + pacing for cold calling."""

    __tablename__ = "cold_dialer_settings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, unique=True)
    enabled = Column(Boolean, nullable=False, default=False)
    lines_per_agent = Column(Float, nullable=False, default=2.0)   # 1.0 – 5.0
    max_lines = Column(Integer, nullable=False, default=3)         # starts at 3; never more than 5 (schedule.MAX_LINES)
    auto_adjust = Column(Boolean, nullable=False, default=True)    # drop to 1 line/agent near 3% abandoned
    ring_seconds = Column(Integer, nullable=False, default=25)
    # Number protection (spam-flag research, 2026-11-24)
    dials_per_day = Column(Integer, nullable=False, default=1)       # dials in an attempt: 1 (Stan 2026-12-11), 2 or 3
    number_daily_cap = Column(Integer, nullable=False, default=50)   # calls per caller ID per day
    warmup = Column(Boolean, nullable=False, default=True)           # a new number starts at 20/day
    rested_numbers = Column(JSONB, nullable=True)                    # {"+1…": "ISO until"} not used till then
    # Pre-dial for agents on a call (Stan 2026-11-26, minutes of talk time; tune from real averages)
    predial_after_min = Column(Integer, nullable=False, default=15)    # call nearly done -> 1 line (Stan 2026-12-10)
    long_call_min = Column(Integer, nullable=False, default=20)        # past this: no line until they're free
    problem_predial_min = Column(Integer, nullable=False, default=90)  # unused since 2026-12-10
    long_call_alert_min = Column(Integer, nullable=False, default=20)  # alert on the page (call untouched)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)
