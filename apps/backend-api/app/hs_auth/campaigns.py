"""HealthSherpa text campaigns — the HealthSherpa page's own texting flow.

COMPLETELY separate from the Auto Dialer's text campaigns (voice_dialer/
campaigns.py): its own tables (hs_text_campaigns / hs_campaign_texts + the
conversation columns on hs_auth_requests), its own page section, and replies
to it NEVER reach the dialer or the SMS pool. Only the SENDER is shared: the
same Telnyx numbers, per-number pacing, brand-wide daily cap, client-timezone
texting window, Do-Not-Call checks, STOP footer and auto-pause rules
(voice_dialer.campaigns: senders / sender_for / claim_number / in_hours /
dnc_digits / sent_today / failure_action).

The flow, per client (`convo`):
  QUEUED         uploaded; the blast goes out in the client's texting hours
                 (8 am – 8 pm their time). That is the ONLY timed step: once a
                 client replies they're talking to us, so everything after —
                 follow-up, HealthSherpa lookup + link, reminder, manual texts —
                 happens right away, any hour (owner's rule, 2026-11-13: "anyone
                 who communicates needs to be contacted immediately").
  BLAST_SENT     blast sent — waiting for a reply
  REPLIED        any NON-negative reply -> the approved follow-up is queued
                 (sent at once, any hour — it answers their text)
  FOLLOWUP_SENT  follow-up sent — waiting answer_wait_minutes (10) for the
                 company they're renewing
  NO_ANSWER      nothing in 10 min; a LATE answer still counts
  ANSWERED       any non-negative answer = "Company they're renewing"; the
                 HealthSherpa job is queued (status PENDING) for the
                 campaign's agent, whose portal tab in AUTO MODE runs it
  DNC            STOP / no / abuse / wrong number at ANY stage: Do-Not-Call
                 (the dialer's own list and reasons), queued texts cancelled,
                 a running HealthSherpa job stopped
  INVALID        bad name / DOB / state — "Fix data"; not texted until fixed
  SKIPPED        on Do-Not-Call by send time
  BLAST_FAILED   the carrier refused the blast
  CANCELLED      campaign stopped before their blast went out

Right before HealthSherpa's link (owner's Authorization Texts spec, 2026-11-17,
auth_texts.py): the extension asks for the MAIN text ("You will get another text
that starts with: Your agent <name> with Insurance Alliance Group...") and presses
"Text link" PRE_LINK_WAIT (45 s) later, so ours arrives first. After the link is
sent: at reminder_minutes (10) ONE reminder (auth_texts REMINDER, ON by default,
no STOP line, also after auto mode moved on, never for email clients); at expire_minutes (10, owner
2026-11-15: "one at a time with a maximum 10 min wait") the extension stops
waiting, reports UNCONFIRMED ("Not confirmed — check in HealthSherpa": the link
still works until HealthSherpa's 15 min, a person checks / marks it authorized)
and the next client starts. The tick below is only the backstop if the
extension went quiet (no resend unless resend_on_expiry). Timers run in tick() — Celery beat `hs-campaign-tick`, and
locally the page's own poll. All of this is synchronous DB code: routes run it
in the threadpool (never on the event loop).

The follow-up wording is Stan's approved 10DLC exception to "one text per
person per campaign"; the approved FOLLOWUP_TEXT unless the campaign's own
followup_text was edited (followup_of).
"""
from __future__ import annotations

import csv
import io
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select, text as sql_text
from sqlalchemy.orm import Session

from app.core.active_agents import user_is_active
from app.hs_auth import auth_texts, service
from app.hs_auth.sheet import SheetError, clean_rows, find_columns, read_rows
from app.models.hs_auth import HsAuthBatch, HsAuthRequest, HsAuthRun, HsAutoHeartbeat, HsCampaignText, HsTextCampaign
from app.models.sms import SmsMessage, TextCampaignRecipient
from app.models.user import User
from app.voice_dialer import campaigns as vc
from app.voice_dialer import replies, sms_gateway, telnyx

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

FOLLOWUP_TEXT = (
    "Insurance Alliance Group: You will get a text link to authorize help with your plan. "
    "What company are you renewing?Msg&data rates apply. Reply STOP to opt out"
)
# Stan's approved first text (2026-11-13) — the New campaign form starts with it.
BLAST_DEFAULT = (
    "Insurance Alliance Group: Hi {name}, this is Stan following up on your health plan for 2027. "
    "Reply YES to renew. Reply STOP to opt out."
)
# The approved reminder (spec, 2026-11-17). {agent_name} is filled at send time.
REMINDER_DRAFT = auth_texts.AUTH_REMINDER_TEXT
LINK_LIFE = timedelta(minutes=15)   # HealthSherpa's link — no reminder after it died


def pre_link_wait() -> int:
    """Seconds between our MAIN text and HealthSherpa's link (spec: 30-60)."""
    import os

    try:
        return max(0, min(120, int(os.environ.get("HS_PRE_LINK_WAIT_SECONDS", "45"))))
    except ValueError:
        return 45

REPLY_WINDOW = vc.REPLY_WINDOW
STALE_SENDING = vc.STALE_SENDING
CANDIDATES = 400
RESEND_GRACE = timedelta(minutes=3)   # resend_on_expiry: let the extension resend first
WAIT_GRACE = timedelta(minutes=2)     # the extension ends the wait itself; the tick is the backstop
MARK_AUTH_FROM = ("UNCONFIRMED", "EXPIRED", "NEEDS_REVIEW")  # "Mark authorized" (checked in HealthSherpa)

# Wrong phone -> email (owner, 2026-11-16). HealthSherpa's mobile differs from our
# sheet: the extension stops with EMAIL_CHECK + the email HealthSherpa has. We ask
# the client by text (conversational — owner: rare, no 10DLC template needed); a YES
# within EMAIL_WAIT queues them again with send_by="email"; no answer / "no" / a
# DIFFERENT email = skipped for a person (changing contact info in HealthSherpa is a
# ~30-minute human process — owner). STOP / abuse still = Do-Not-Call.
EMAIL_WAIT = timedelta(minutes=10)
EMAIL_ASK_TEXT = "Insurance Alliance Group: Hi {first}, is {email} still your current email? Reply YES or NO."
EMAIL_NOTE_TEXT = ("Insurance Alliance Group: Thanks {first}! Please check {email} for an authorization link "
                   "from HealthSherpa, sent for {agent}.")
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
EMAIL_YES = re.compile(r"\b(yes|yeah|yep|yup|ya|yea|si|sí|correct|right|it is|still|current|active|that'?s (?:it|me|right|correct)|ok|okay|sure)\b", re.I)
EMAIL_NO = re.compile(r"\b(no|nope|nah|not|wrong|old|don'?t|dont|never)\b", re.I)
EDITABLE = ("DRAFT", "PAUSED")
# create / start / pause / stop / settings / manual texts. Owner's call
# (2026-11-13): admins and head managers (Alan is "head") run campaigns too.
CAMPAIGN_ROLES = ("super_admin", "tenant_admin", "admin", "head", "dev")

# Rows the conversation still owns (a reply is matched to them).
NOT_TEXTED = ("QUEUED", "INVALID", "SKIPPED", "BLAST_FAILED", "CANCELLED")


class CampaignError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def e164(phone10: Optional[str]) -> Optional[str]:
    return replies.normalize_phone(phone10) if phone10 else None


def can_manage(user: User) -> bool:
    return (user.role or "") in CAMPAIGN_ROLES


def can_view(user: User) -> bool:
    return service.is_manager(user)


def _et(dt: Optional[datetime]) -> str:
    return dt.astimezone(ET).strftime("%m/%d/%Y %I:%M %p ET") if dt else ""


# ---- Campaign lifecycle ---------------------------------------------------------------

def _sort_rows(db: Session, tenant_id, cleaned: list[dict]):
    """-> (rows to text [(row, +1phone)], no phone, duplicate phones, on Do-Not-Call)."""
    keep, no_phone, dupes = [], [], []
    seen: set[str] = set()
    for c in cleaned:
        phone = e164(c["phone"])
        if not phone:
            no_phone.append(c)
            continue
        if phone in seen:
            dupes.append(c)
            continue
        seen.add(phone)
        keep.append((c, phone))
    dnc = vc.dnc_digits(db, tenant_id, [p for _c, p in keep])
    texted = [(c, p) for c, p in keep if vc.digits(p) not in dnc]
    return texted, len(no_phone), len(dupes), len(keep) - len(texted)


# What a campaign file must have (the "check" shown as soon as a file is chosen).
FILE_COLUMNS = [
    ("first_name", "First Name", True), ("last_name", "Last Name", True), ("dob", "Date of Birth", True),
    ("state", "State", True), ("phone", "Phone", True), ("email", "Email", False),
]


def check_file(db: Session, tenant_id, file_name: str, raw: bytes) -> dict:
    """Read the file the way create() will and say what's there — nothing is saved.
    ok = every mandatory column is present and at least one client can be texted."""
    rows = read_rows(file_name or "clients.csv", raw)
    rows = [r for r in rows if any(str(x).strip() for x in r)]
    if not rows:
        raise CampaignError("The file is empty.")
    header = [str(h).strip() for h in rows[0]]
    col = find_columns(rows[0])
    columns = []
    for key, label, required in FILE_COLUMNS:
        i = col.get(key)
        if i is None and key in ("first_name", "last_name") and "full_name" in col:
            i = col["full_name"]        # one "Name" column is split into first + last
        columns.append({"key": key, "label": label, "required": required,
                        "found": header[i] if i is not None and i < len(header) else None})
    missing = [c["label"] for c in columns if c["required"] and not c["found"]]
    out = {"columns": columns, "missing": missing, "rows": max(0, len(rows) - 1), "ready": 0, "fix_data": 0,
           "no_phone": 0, "duplicates": 0, "dnc": 0, "problems": [], "ok": False}
    if missing:
        return out
    try:
        cleaned = clean_rows(rows)
    except SheetError as e:
        out["missing"] = [str(e)]
        return out
    texted, no_phone, dupes, dnc_n = _sort_rows(db, tenant_id, cleaned)
    fix = [c for c, _p in texted if c["errors"]]
    out.update(rows=len(cleaned), ready=len(texted) - len(fix), fix_data=len(fix), no_phone=no_phone,
               duplicates=dupes, dnc=dnc_n)
    problems = []
    for c in cleaned:
        errs = list(c["errors"])
        if not c["phone"] and not any(e.startswith("Phone") for e in errs):
            errs.append("Phone is missing — won't be texted")
        if errs:
            problems.append({"row": c["row_number"], "name": f"{c['first_name']} {c['last_name']}".strip() or "—",
                             "errors": errs})
    out["problem_count"] = len(problems)
    out["problems"] = problems[:50]
    out["ok"] = out["ready"] > 0
    return out


def followup_of(c: HsTextCampaign) -> str:
    """This campaign's follow-up (editable per campaign; default = the approved text)."""
    return (c.followup_text or "").strip() or FOLLOWUP_TEXT


def _check_followup(t: Optional[str]) -> Optional[str]:
    """None = use the approved default. The follow-up must still ask the company —
    the client's answer to it is what queues HealthSherpa."""
    t = (t or "").strip()
    if not t or t == FOLLOWUP_TEXT:
        return None
    return vc.check_template(t)


def create(db: Session, tenant_id, user: User, *, name: str, template: str, file_name: str,
           raw: bytes, hs_agent_id: Optional[str], followup_text: Optional[str] = None) -> HsTextCampaign:
    template = vc.check_template(template)
    followup = _check_followup(followup_text)
    agent_id = hs_agent_id or str(user.id)
    agent = db.query(User).filter(User.id == agent_id, User.tenant_id == tenant_id).first()
    if not agent or not user_is_active(agent):
        raise CampaignError("The HealthSherpa agent wasn't found or is disabled.")

    rows = read_rows(file_name or "clients.csv", raw)
    if rows and "phone" not in find_columns(next((r for r in rows if any(str(x).strip() for x in r)), [])):
        raise CampaignError("Missing column: Phone — a text campaign needs each client's mobile number.")
    cleaned = clean_rows(rows)
    if not cleaned:
        raise CampaignError("No client rows found under the header row.")

    keep, no_phone, dupes, dnc_n = _sort_rows(db, tenant_id, cleaned)
    texted = keep
    if not texted:
        raise CampaignError("Nobody left to text — every row had no valid mobile number, was a duplicate or is on Do-Not-Call.")

    batch = HsAuthBatch(tenant_id=tenant_id, name=f"Campaign: {(name or file_name or 'Upload')}"[:200],
                        uploaded_by=user.id)
    db.add(batch)
    db.flush()
    camp = HsTextCampaign(
        tenant_id=tenant_id, name=(name or "").strip()[:120] or (file_name or "Campaign")[:120],
        template=template, status="DRAFT", file_name=(file_name or "")[:255], hs_agent_id=agent.id,
        batch_id=batch.id, rows_in_file=len(cleaned), skipped_no_phone=no_phone, skipped_duplicate=dupes,
        skipped_dnc=dnc_n, reminder_text=REMINDER_DRAFT, created_by=user.id, followup_text=followup,
    )
    db.add(camp)
    db.flush()
    invalid = 0
    for c, _phone in texted:
        bad = bool(c["errors"])
        invalid += bad
        db.add(HsAuthRequest(
            tenant_id=tenant_id, batch_id=batch.id, campaign_id=camp.id, row_number=c["row_number"],
            first_name=c["first_name"], last_name=c["last_name"], dob=c["dob"], state=c["state"],
            phone=c["phone"], email=c["email"], assigned_to=agent.id,
            status="INVALID" if bad else "TEXTING",
            status_detail="; ".join(c["errors"]) or None,
            convo="INVALID" if bad else "QUEUED",
            convo_detail=("Fix data — not texted until fixed: " + "; ".join(c["errors"])) if bad else None,
            events=[],
        ))
    camp.skipped_invalid = invalid
    batch.total_rows = len(texted)
    batch.invalid_rows = invalid
    db.commit()
    return camp


def find(db: Session, tenant_id, campaign_id) -> HsTextCampaign:
    try:
        cid = uuid.UUID(str(campaign_id))
    except (ValueError, TypeError):
        cid = None
    c = db.query(HsTextCampaign).filter(HsTextCampaign.id == cid, HsTextCampaign.tenant_id == tenant_id,
                                        HsTextCampaign.deleted_at.is_(None)).first() if cid else None
    if c is None:
        raise CampaignError("Campaign not found", 404)
    return c


def _int(v, lo: int, hi: int, label: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise CampaignError(f"{label} must be a number")
    if not lo <= n <= hi:
        raise CampaignError(f"{label} must be between {lo} and {hi}")
    return n


def update(db: Session, c: HsTextCampaign, data: dict) -> None:
    """Name / blast while DRAFT or PAUSED; timers and the reminder any time."""
    if "template" in data and data["template"] is not None and data["template"] != c.template:
        if c.status not in EDITABLE:
            raise CampaignError("Pause the campaign to change the message", 409)
        c.template = vc.check_template(data["template"])
    if data.get("name") and str(data["name"]).strip():
        c.name = str(data["name"]).strip()[:120]
    if "followup_text" in data:
        # Any time: it only changes follow-ups sent from now on.
        c.followup_text = _check_followup(data["followup_text"])
    if "reminder_text" in data:
        t = str(data["reminder_text"] or "").strip()
        if len(t) > vc.MAX_TEMPLATE:
            raise CampaignError(f"Keep the reminder under {vc.MAX_TEMPLATE} characters")
        c.reminder_text = t or None
    if "reminder_enabled" in data:
        c.reminder_enabled = bool(data["reminder_enabled"])
        if c.reminder_enabled and not (c.reminder_text or "").strip():
            raise CampaignError("Write the reminder text before turning it on")
    if "reminder_minutes" in data:
        c.reminder_minutes = _int(data["reminder_minutes"], 1, 14, "Reminder minute")
    if "answer_wait_minutes" in data:
        c.answer_wait_minutes = _int(data["answer_wait_minutes"], 1, 120, "Wait for their answer")
    if "expire_minutes" in data:
        c.expire_minutes = _int(data["expire_minutes"], 3, 15, "Link wait")  # HealthSherpa links die at 15
    if "resend_on_expiry" in data:
        c.resend_on_expiry = bool(data["resend_on_expiry"])
    db.commit()


def start(db: Session, c: HsTextCampaign) -> None:
    if c.status not in EDITABLE:
        raise CampaignError("This campaign can't be started", 409)
    why = sms_gateway.not_ready(db, c.tenant_id)
    if why:
        raise CampaignError(why, 503)
    c.status = "RUNNING"
    c.pause_reason = None
    c.started_at = c.started_at or _now()
    db.commit()


def pause(db: Session, c: HsTextCampaign, reason: Optional[str] = None) -> None:
    if c.status != "RUNNING":
        raise CampaignError("Only a running campaign can be paused", 409)
    c.status = "PAUSED"
    c.pause_reason = reason
    db.commit()


def archive(db: Session, c: HsTextCampaign) -> None:
    """Hide it from the campaign list. Nothing else changes."""
    c.archived_at = c.archived_at or _now()
    db.commit()


def unarchive(db: Session, c: HsTextCampaign) -> None:
    c.archived_at = None
    db.commit()


def stop(db: Session, c: HsTextCampaign) -> None:
    """No more blasts. Clients already talking to us still finish (they asked)."""
    if c.status in ("COMPLETED", "STOPPED"):
        return
    now = _now()
    db.query(HsAuthRequest).filter(HsAuthRequest.campaign_id == c.id, HsAuthRequest.convo == "QUEUED").update(
        {"convo": "CANCELLED", "convo_detail": "Campaign stopped before the text went out", "updated_at": now},
        synchronize_session=False)
    db.query(HsCampaignText).filter(HsCampaignText.campaign_id == c.id, HsCampaignText.kind.in_(("BLAST", "RETEXT")),
                                    HsCampaignText.status == "QUEUED").update({"status": "CANCELLED"}, synchronize_session=False)
    c.status = "STOPPED"
    c.pause_reason = None
    c.finished_at = now
    db.commit()


def delete(db: Session, c: HsTextCampaign) -> None:
    """A draft is deleted for good. A campaign that already texted is REMOVED:
    nothing more is sent, queued/running HealthSherpa jobs are cancelled, and it
    and its clients leave the page — but its texts stay, so a late reply is
    still recognised as ours (saved; STOP still = Do-Not-Call; never dialed)."""
    if c.status != "DRAFT":
        return _remove(db, c)
    rows = db.query(HsAuthRequest.id).filter(HsAuthRequest.campaign_id == c.id)
    db.query(HsAuthRun).filter(HsAuthRun.request_id.in_(rows.subquery())).delete(synchronize_session=False)
    db.query(HsAuthRequest).filter(HsAuthRequest.campaign_id == c.id).delete(synchronize_session=False)
    batch_id = c.batch_id
    db.delete(c)
    db.flush()
    if batch_id:
        db.query(HsAuthBatch).filter(HsAuthBatch.id == batch_id).delete(synchronize_session=False)
    db.commit()


def _remove(db: Session, c: HsTextCampaign) -> None:
    now = _now()
    stop(db, c)
    R = HsAuthRequest
    db.query(HsCampaignText).filter(HsCampaignText.campaign_id == c.id, HsCampaignText.status == "QUEUED").update(
        {"status": "CANCELLED"}, synchronize_session=False)
    for row in db.query(R).filter(R.campaign_id == c.id, R.deleted_at.is_(None),
                                  R.status.in_(("PENDING",) + tuple(service.ACTIVE))).all():
        if row.status != "PENDING" or row.convo == "ANSWERED":
            service._set_status(row, "CANCELLED", "Campaign removed.", "cancelled")
    db.query(R).filter(R.campaign_id == c.id, R.deleted_at.is_(None)).update(
        {"deleted_at": now, "needs_reply": False}, synchronize_session=False)
    c.deleted_at = now
    db.commit()


MANUAL_CAMPAIGN = "Manual entries"


def add_client(db: Session, tenant_id, user: User, data: dict) -> dict:
    """ONE client typed in by hand (owner, 2026-11-15): texted now with the
    campaign's message (or an edited one), then exactly the same flow as a
    campaign client — YES → follow-up → company → HealthSherpa. The first text
    still waits for THEIR texting hours and Pause, like any blast."""
    from app.sms_queue.services import queue_service as qs

    hdr = ["First Name", "Last Name", "DOB", "State", "Phone", "Email"]
    row = [data.get("first_name") or "", data.get("last_name") or "", data.get("dob") or "",
           data.get("state") or "", data.get("phone") or "", data.get("email") or ""]
    try:
        cleaned = clean_rows([hdr, row])
    except SheetError as e:
        raise CampaignError(str(e))
    cl = cleaned[0] if cleaned else None
    if cl is None:
        raise CampaignError("Fill in the client's details.")
    errors = list(cl["errors"])
    phone = e164(cl["phone"])
    if not phone:
        errors.append("Mobile number is missing or isn't a 10-digit US number")
    if errors:
        raise CampaignError("; ".join(errors))
    if qs.is_dnc(db, tenant_id, phone):
        raise CampaignError("This number is on Do-Not-Call — it can't be texted.")

    # Which campaign: an existing one, or the shared "Manual entries" campaign.
    cid = data.get("campaign_id")
    if cid:
        c = find(db, tenant_id, cid)
        if c.status == "DRAFT":
            raise CampaignError("Run that campaign first, or pick another one.")
    else:
        agent_id = data.get("hs_agent_id") or str(user.id)
        agent = db.query(User).filter(User.id == agent_id, User.tenant_id == tenant_id).first()
        if not agent or not user_is_active(agent):
            raise CampaignError("The HealthSherpa agent wasn't found or is disabled.")
        c = (db.query(HsTextCampaign).filter(HsTextCampaign.tenant_id == tenant_id, HsTextCampaign.name == MANUAL_CAMPAIGN,
                                             HsTextCampaign.hs_agent_id == agent.id, HsTextCampaign.deleted_at.is_(None))
             .order_by(HsTextCampaign.created_at.desc()).first())
        if c is None:
            c = HsTextCampaign(tenant_id=tenant_id, name=MANUAL_CAMPAIGN,
                               template=vc.check_template(data.get("message") or BLAST_DEFAULT), status="RUNNING",
                               file_name=None, hs_agent_id=agent.id, rows_in_file=0, reminder_text=REMINDER_DRAFT,
                               created_by=user.id, started_at=_now())
            db.add(c)
            db.flush()
    if db.query(HsAuthRequest.id).filter(HsAuthRequest.campaign_id == c.id, HsAuthRequest.deleted_at.is_(None),
                                         HsAuthRequest.phone == cl["phone"]).first():
        raise CampaignError(f"{fmt_phone(cl['phone'])} is already in “{c.name}”.")

    message = vc.check_template((data.get("message") or "").strip() or c.template)
    now = _now()
    r = HsAuthRequest(
        tenant_id=tenant_id, campaign_id=c.id, first_name=cl["first_name"], last_name=cl["last_name"], dob=cl["dob"],
        state=cl["state"], phone=cl["phone"], email=cl["email"], assigned_to=c.hs_agent_id, status="TEXTING",
        convo="QUEUED", events=[], row_number=0)
    db.add(r)
    db.flush()
    service._event(r, "added", None, f"Added by hand by {(user.first_name or '').strip() or user.email}")
    db.add(HsCampaignText(tenant_id=tenant_id, campaign_id=c.id, request_id=r.id, phone_number=phone,
                          direction="OUT", kind="BLAST", body=vc.render(message, cl["first_name"]), status="QUEUED",
                          sent_by=user.id, created_at=now))
    c.rows_in_file = (c.rows_in_file or 0) + 1
    if c.status in ("COMPLETED", "STOPPED"):
        c.status, c.finished_at = "RUNNING", None   # completes again once it's sent
    db.commit()
    tick(db, tenant_id)        # goes now when we can
    db.refresh(r)
    s = vc.hours_settings(db, tenant_id)
    if r.convo == "BLAST_SENT":
        note = "Texted — their reply will move them along like any campaign client."
    elif c.status == "PAUSED":
        note = f"Queued — “{c.name}” is paused, so it goes when you resume it."
    elif not (replies.is_test_number(phone) or vc.in_hours(s, now, r.state)):
        note = "Queued — it's outside 8 am – 8 pm in their time zone; it goes out by itself when their hours open."
    else:
        note = "Queued — it goes out in a few seconds."
    return {"id": str(r.id), "campaign_id": str(c.id), "campaign_name": c.name, "convo": r.convo, "note": note}


def fmt_phone(p: Optional[str]) -> str:
    d = re.sub(r"\D", "", p or "")[-10:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else (p or "")


# ---- Re-text the clients who never replied --------------------------------------------

RETEXT_MAX = 3                    # re-texts per client in any 30 days (owner, 2026-11-13: don't waste leads)
RETEXT_WINDOW = timedelta(days=30)  # the count resets after 30 days; only opting out ends it for good
RETEXT_GAP = timedelta(hours=1)   # never re-text someone we texted within the last hour


def _retext_conditions(now: datetime) -> list:
    """Rows a re-text may go to: texted, never replied (not one text back), not
    re-texted too often or too recently, nothing waiting to go to them."""
    R, T = HsAuthRequest, HsCampaignText
    replied = select(T.id).where(T.request_id == R.id, T.direction == "IN").exists()
    pending = select(T.id).where(T.request_id == R.id, T.status == "QUEUED").exists()
    retexts = (select(func.count(T.id)).where(T.request_id == R.id, T.kind == "RETEXT",
                                              T.status.notin_(("CANCELLED", "SKIPPED")),
                                              T.created_at >= now - RETEXT_WINDOW).scalar_subquery())
    return [R.convo == "BLAST_SENT", R.deleted_at.is_(None), R.needs_reply.isnot(True),
            ~replied, ~pending, retexts < RETEXT_MAX,
            or_(R.last_text_at.is_(None), R.last_text_at <= now - RETEXT_GAP)]


def retext(db: Session, c: HsTextCampaign, body: Optional[str]) -> int:
    """Queue one more text to everyone in this campaign who never replied. Sent
    like the blast: in their texting hours, paced, from the number they already
    got the first text from, stops on Pause / Stop. Returns how many."""
    if c.status == "DRAFT":
        raise CampaignError("Run the campaign first — nobody has been texted yet", 409)
    template = vc.check_template((body or "").strip() or c.template)
    now = _now()
    rows = db.query(HsAuthRequest).filter(HsAuthRequest.campaign_id == c.id, *_retext_conditions(now)).all()
    if not rows:
        raise CampaignError("Nobody to re-text: everyone replied, opted out, was texted in the last hour, "
                            f"or already got {RETEXT_MAX} re-texts in the last 30 days.", 409)
    dnc = vc.dnc_digits(db, c.tenant_id, [e164(r.phone) for r in rows])
    n = 0
    for r in rows:
        phone = e164(r.phone)
        if not phone or vc.digits(phone) in dnc:
            continue
        db.add(HsCampaignText(tenant_id=c.tenant_id, campaign_id=c.id, request_id=r.id, phone_number=phone,
                              direction="OUT", kind="RETEXT", body=vc.render(template, r.first_name),
                              status="QUEUED", from_number=_last_from(db, r.id), created_at=now))
        n += 1
    if c.status in ("COMPLETED", "STOPPED"):
        c.status, c.finished_at = "RUNNING", None  # sending again; completes when the re-texts are out
    db.commit()
    return n


# ---- Sending (the shared Telnyx sender) -------------------------------------------------

def _lock(tenant_id) -> bool:
    r = vc._redis()
    if r is None:
        return True
    try:
        return bool(r.set(f"hs:text:tick:{tenant_id}", "1", nx=True, px=15000))
    except Exception:
        return True


def _unlock(tenant_id) -> None:
    r = vc._redis()
    try:
        if r is not None:
            r.delete(f"hs:text:tick:{tenant_id}")
    except Exception:
        pass


def tick(db: Session, tenant_id) -> int:
    """Timers + the next batch of texts. Safe to call often (Celery beat, the
    page's poll, right after a reply). Returns texts sent."""
    if not _lock(tenant_id):
        return 0
    try:
        now = _now()
        _timers(db, tenant_id, now)
        return _send(db, tenant_id, now)
    except Exception:
        db.rollback()
        logger.exception("hs text campaigns: tick failed for tenant %s", tenant_id)
        return 0
    finally:
        _unlock(tenant_id)


def _cancel_queued(db: Session, row: HsAuthRequest, kinds: tuple = ("FOLLOWUP", "REMINDER", "BLAST", "RETEXT")) -> None:
    db.query(HsCampaignText).filter(HsCampaignText.request_id == row.id, HsCampaignText.status == "QUEUED",
                                    HsCampaignText.kind.in_(kinds)).update({"status": "CANCELLED"}, synchronize_session=False)


def _timers(db: Session, tenant_id, now: datetime) -> None:
    # A send that never came back: failed, never re-sent (as the dialer's campaigns).
    db.query(HsCampaignText).filter(
        HsCampaignText.tenant_id == tenant_id, HsCampaignText.status == "SENDING",
        HsCampaignText.sent_at < now - STALE_SENDING,
    ).update({"status": "FAILED", "error": "No answer from the carrier — not retried"}, synchronize_session=False)

    camps = {c.id: c for c in db.query(HsTextCampaign).filter(HsTextCampaign.tenant_id == tenant_id).all()}
    if not camps:
        db.commit()
        return

    # 1) Follow-up sent, no answer within answer_wait_minutes -> "No answer yet".
    for r in db.query(HsAuthRequest).filter(HsAuthRequest.tenant_id == tenant_id,
                                            HsAuthRequest.convo == "FOLLOWUP_SENT",
                                            HsAuthRequest.deleted_at.is_(None)).all():
        c = camps.get(r.campaign_id)
        if c and r.followup_sent_at and r.followup_sent_at <= now - timedelta(minutes=c.answer_wait_minutes):
            r.convo = "NO_ANSWER"
            r.convo_detail = f"No answer in {c.answer_wait_minutes} min — a later answer still queues them."
            r.updated_at = now
            service._event(r, "no_answer", None, r.convo_detail)

    # 2) Link sent: one reminder (also once auto mode moved on — the link lives
    #    15 min), then the backstop for the 10-minute wait.
    for r in db.query(HsAuthRequest).filter(HsAuthRequest.tenant_id == tenant_id,
                                            HsAuthRequest.campaign_id.isnot(None),
                                            HsAuthRequest.status.in_(("LINK_SENT", "UNCONFIRMED")),
                                            HsAuthRequest.deleted_at.is_(None)).all():
        c = camps.get(r.campaign_id)
        if not c or not r.link_sent_at:
            continue
        if r.status == "LINK_SENT":
            deadline = r.link_sent_at + timedelta(minutes=c.expire_minutes) + WAIT_GRACE
            if c.resend_on_expiry and (r.link_sends or 0) < 2:
                deadline += RESEND_GRACE  # the extension resends when HealthSherpa's link expires
            if now >= deadline:
                service._set_status(r, "UNCONFIRMED", unconfirmed_note(c.expire_minutes), "unconfirmed")
        due = r.link_sent_at + timedelta(minutes=c.reminder_minutes)
        if (c.reminder_enabled and (c.reminder_text or "").strip() and r.reminder_sent_at is None
                and (r.send_by or "text") != "email"           # it says "look for the TEXT"
                and due <= now < r.link_sent_at + LINK_LIFE and c.status != "PAUSED"):
            already = db.query(HsCampaignText.id).filter(
                HsCampaignText.request_id == r.id, HsCampaignText.kind == "REMINDER",
                HsCampaignText.created_at >= (r.started_at or r.link_sent_at)).first()
            if already is None:
                db.add(HsCampaignText(
                    tenant_id=tenant_id, campaign_id=c.id, request_id=r.id, phone_number=e164(r.phone),
                    direction="OUT", kind="REMINDER", body=_reminder_body(db, c, r),
                    status="QUEUED", from_number=_last_from(db, r.id)))

    # 2b) Wrong phone -> ask the client to confirm the email HealthSherpa has; no
    #     answer within EMAIL_WAIT = skipped (a later YES still counts — on_inbound).
    for r in db.query(HsAuthRequest).filter(HsAuthRequest.tenant_id == tenant_id,
                                            HsAuthRequest.campaign_id.isnot(None),
                                            HsAuthRequest.status == "EMAIL_CHECK",
                                            HsAuthRequest.deleted_at.is_(None)).all():
        c = camps.get(r.campaign_id)
        if c is None:
            continue
        if r.convo == "DNC":
            continue
        if r.email_asked_at is None:
            if not r.hs_email:
                service._set_status(r, "NEEDS_REVIEW", "Phone in HealthSherpa differs from the sheet and there's no email — skipped.",
                                    "email_missing")
                continue
            db.add(HsCampaignText(
                tenant_id=tenant_id, campaign_id=c.id, request_id=r.id, phone_number=e164(r.phone),
                direction="OUT", kind="EMAIL_ASK", status="QUEUED", from_number=_last_from(db, r.id),
                body=vc.render(EMAIL_ASK_TEXT.format(first=_first(r.first_name), email=r.hs_email), r.first_name)))
            r.email_asked_at = now
            r.updated_at = now
        elif r.email_asked_at <= now - EMAIL_WAIT:
            service._set_status(r, "NEEDS_REVIEW",
                                f"Didn't confirm {r.hs_email} within {int(EMAIL_WAIT.total_seconds() // 60)} min — skipped. "
                                "A later YES still sends the link by email.", "email_unconfirmed")

    # 3) Blast (and any re-text) done -> COMPLETED (conversations carry on).
    for c in camps.values():
        if c.status == "RUNNING" and db.query(HsAuthRequest.id).filter(
                HsAuthRequest.campaign_id == c.id, HsAuthRequest.convo == "QUEUED").first() is None \
                and db.query(HsCampaignText.id).filter(HsCampaignText.campaign_id == c.id, HsCampaignText.kind == "RETEXT",
                                                      HsCampaignText.status == "QUEUED").first() is None:
            c.status = "COMPLETED"
            c.finished_at = now
    db.commit()


def _last_from(db: Session, request_id) -> Optional[str]:
    """The number this client already hears from (sticky sender)."""
    row = (db.query(HsCampaignText.from_number)
           .filter(HsCampaignText.request_id == request_id, HsCampaignText.direction == "OUT",
                   HsCampaignText.from_number.isnot(None))
           .order_by(HsCampaignText.created_at.desc()).first())
    return row[0] if row else None


def _send(db: Session, tenant_id, now: datetime) -> int:
    numbers = vc.senders(db, tenant_id)
    if not numbers:
        return 0
    budget = min(len(numbers), vc.daily_cap() - vc.sent_today(db, tenant_id))
    if budget <= 0:
        return 0
    s = vc.hours_settings(db, tenant_id)
    camps = {c.id: c for c in db.query(HsTextCampaign).filter(HsTextCampaign.tenant_id == tenant_id).all()}

    # Replies to a client first (follow-ups, then reminders), then the blast.
    queued = (db.query(HsCampaignText)
              .filter(HsCampaignText.tenant_id == tenant_id, HsCampaignText.status == "QUEUED",
                      HsCampaignText.direction == "OUT")
              .order_by(HsCampaignText.kind.in_(("FOLLOWUP", "MANUAL")).desc(), HsCampaignText.created_at)
              .limit(CANDIDATES).all())
    running = sorted((c for c in camps.values() if c.status == "RUNNING"), key=lambda c: c.started_at or now)
    blast_rows: list[HsAuthRequest] = []
    for c in running:
        if len(blast_rows) >= CANDIDATES:
            break
        own_text = select(HsCampaignText.id).where(
            HsCampaignText.request_id == HsAuthRequest.id, HsCampaignText.status == "QUEUED",
            HsCampaignText.kind == "BLAST").exists()
        blast_rows += (db.query(HsAuthRequest)
                       .filter(HsAuthRequest.campaign_id == c.id, HsAuthRequest.convo == "QUEUED",
                               HsAuthRequest.deleted_at.is_(None), ~own_text)
                       .order_by(HsAuthRequest.row_number)
                       .limit(CANDIDATES - len(blast_rows)).all())
    if not queued and not blast_rows:
        return 0

    rows_by_id = {r.id: r for r in db.query(HsAuthRequest).filter(
        HsAuthRequest.id.in_([t.request_id for t in queued])).all()} if queued else {}
    phones = [t.phone_number for t in queued] + [e164(r.phone) for r in blast_rows]
    dnc = vc.dnc_digits(db, tenant_id, [p for p in phones if p])

    picks: list[HsCampaignText] = []
    used: set[str] = set()
    batch = sms_gateway.Batch()

    def take(num: str) -> bool:
        if not batch.room(num):
            return False  # this provider's per-tick share is used (Engage Cloud: 1 send/s)
        if num in used or not vc.claim_number(num):
            used.add(num)
            return False
        used.add(num)
        batch.add(num)
        return True

    for t in queued:
        if len(picks) >= budget or len(used) == len(numbers):
            break
        row = rows_by_id.get(t.request_id)
        c = camps.get(t.campaign_id)
        if row is None or c is None or row.convo == "DNC":
            t.status = "CANCELLED"
            continue
        if vc.digits(t.phone_number) in dnc:
            t.status, t.error = "SKIPPED", "On Do-Not-Call by send time"
            continue
        if t.kind == "EMAIL_ASK" and row.status != "EMAIL_CHECK":
            t.status = "CANCELLED"  # answered / skipped before it could go
            continue
        if t.kind == "AUTH_MAIN" and row.status not in service.ACTIVE:
            t.status = "CANCELLED"  # the run ended before it could go
            continue
        if t.kind == "REMINDER":
            if row.status not in ("LINK_SENT", "UNCONFIRMED"):
                t.status = "CANCELLED"  # authorized / expired before it could go
                continue
            if c.status == "PAUSED":
                continue
        # FOLLOWUP / REMINDER / MANUAL: any hour — the client replied, so this is
        # part of THEIR conversation, not us reaching out. Only the blast is timed.
        if t.kind == "BLAST":
            # A client typed in by hand (add_client): the first text, so it waits
            # for Pause / THEIR texting hours exactly like the campaign blast.
            if row.convo != "QUEUED":
                t.status = "CANCELLED"
                continue
            if c.status == "PAUSED" or not (replies.is_test_number(t.phone_number) or vc.in_hours(s, now, row.state)):
                continue
        if t.kind == "RETEXT":
            # Outreach again (they never replied): only to someone still silent,
            # honours Pause and THEIR texting hours, like the blast.
            if row.convo != "BLAST_SENT" or row.needs_reply:
                t.status = "CANCELLED"
                continue
            if c.status == "PAUSED" or not (replies.is_test_number(t.phone_number) or vc.in_hours(s, now, row.state)):
                continue
        num = t.from_number if (t.from_number in numbers or sms_gateway.can_send_from(t.from_number)) \
            else vc.sender_for(t.phone_number, numbers, _last_from(db, row.id), row.state)
        if not take(num):
            continue
        t.from_number, t.status, t.sent_at = num, "SENDING", now
        picks.append(t)

    for r in blast_rows:
        if len(picks) >= budget or len(used) == len(numbers):
            break
        phone = e164(r.phone)
        if vc.digits(phone) in dnc:
            r.convo, r.convo_detail = "SKIPPED", "On Do-Not-Call by send time"
            continue
        if not (replies.is_test_number(phone) or vc.in_hours(s, now, r.state)):
            continue  # outside their texting hours — stays queued
        num = vc.sender_for(phone, numbers, None, r.state)  # a same-state number when we have one
        if not take(num):
            continue
        t = HsCampaignText(tenant_id=tenant_id, campaign_id=r.campaign_id, request_id=r.id, phone_number=phone,
                           direction="OUT", kind="BLAST", body=vc.render(camps[r.campaign_id].template, r.first_name),
                           from_number=num, status="SENDING", sent_at=now)
        db.add(t)
        r.convo, r.convo_detail = "BLAST_SENT", None  # marked now so a parallel tick can't pick it again
        picks.append(t)
    db.commit()

    hook = _status_url()
    sent = 0
    for t in picks:
        row = db.query(HsAuthRequest).filter(HsAuthRequest.id == t.request_id).first()
        try:
            res = sms_gateway.send(from_=t.from_number, to=t.phone_number, text=t.body, webhook_url=hook)
            t.provider_message_id = res.message_id
            t.status = "DELIVERED" if res.simulated else "SENT"
            if t.status == "DELIVERED":
                t.delivered_at = _now()
            sent += 1
            _after_sent(row, t)
        except sms_gateway.SendError as exc:
            if exc.retryable:
                # Certainly never left us (provider rate limit / unreachable): back in
                # line. A blast row goes back to QUEUED so the queued-text loop sends it.
                t.status, t.sent_at = "QUEUED", None
                if t.kind == "BLAST" and row is not None and row.convo == "BLAST_SENT":
                    row.convo = "QUEUED"
            else:
                _failed(db, t, row, exc.code, str(exc))
        db.commit()
    return sent


def _status_url() -> str:
    from app.voice_dialer.service import _url

    return _url("sms-status")


def _after_sent(row: Optional[HsAuthRequest], t: HsCampaignText) -> None:
    if row is None:
        return
    now = _now()
    row.last_text_at = now
    row.updated_at = now
    if t.kind == "BLAST":
        row.convo = "BLAST_SENT"
        service._event(row, "blast", None, "Campaign text sent")
    elif t.kind == "FOLLOWUP" and row.convo == "REPLIED":
        row.convo = "FOLLOWUP_SENT"
        row.followup_sent_at = now
        row.convo_detail = None
        service._event(row, "followup", None, "Approved follow-up sent — waiting for the company they're renewing")
    elif t.kind == "MANUAL":
        service._event(row, "manual", None, "Text sent by hand")
    elif t.kind == "RETEXT":
        service._event(row, "retext", None, "Re-text sent (no reply to the earlier text)")
    elif t.kind == "REMINDER":
        row.reminder_sent_at = now
        service._event(row, "reminder", None, "Reminder text sent")
    elif t.kind == "AUTH_MAIN":
        service._event(row, "auth_main", None, "Told them HealthSherpa's text is coming (sent before the link)")
    elif t.kind == "EMAIL_ASK":
        service._event(row, "email_ask", None, f"Asked them to confirm {row.hs_email} (HealthSherpa has a different mobile)")
    elif t.kind == "EMAIL_NOTE":
        service._event(row, "email_note", None, f"Told them to check {row.hs_email} for the HealthSherpa link")


SPAM_WINDOW = 20      # look at the last 20 texts sent…
SPAM_PAUSE_MIN = 5    # …and pause when 5+ of them were refused as spam (40002/40003)


def _failed(db: Session, t: HsCampaignText, row: Optional[HsAuthRequest], code: Optional[str], message: str) -> None:
    t.status = "FAILED"
    t.error = f"{code}: {message}" if code else message
    action, why = vc.failure_action(code, t.from_number)
    if action == "dnc":
        from app.sms_queue.services import queue_service as qs

        qs.add_to_dnc(db, str(t.tenant_id), t.phone_number, "OPTED_OUT")
        t.status = "SKIPPED"
        if row is not None:
            _to_dnc(db, row, "They texted STOP to us earlier (carrier refused the text)")
        return
    if row is not None and t.kind == "BLAST":
        row.convo, row.convo_detail = "BLAST_FAILED", t.error
    elif row is not None:
        row.convo_detail = f"{t.kind.title()} text failed: {t.error}"
    c = db.query(HsTextCampaign).filter(HsTextCampaign.id == t.campaign_id).first()
    if c is None or c.status != "RUNNING":
        return
    db.flush()
    if action == "pause" and t.error and t.error.split(":")[0] in vc.SPAM_CODES:
        # One refused text isn't a blocked campaign (owner, 2026-11-15: "if messages
        # are going, no need to show carriers blocking"). Pause only when it's a
        # pattern: SPAM_PAUSE_MIN of the last SPAM_WINDOW texts flagged as spam.
        recent = [e for (e,) in db.query(HsCampaignText.error).filter(
            HsCampaignText.campaign_id == c.id, HsCampaignText.direction == "OUT", HsCampaignText.sent_at.isnot(None),
        ).order_by(HsCampaignText.sent_at.desc()).limit(SPAM_WINDOW).all()]
        flagged = sum(1 for e in recent if e and e.split(":")[0] in vc.SPAM_CODES)
        if flagged >= SPAM_PAUSE_MIN:
            c.status, c.pause_reason = "PAUSED", (
                f"Carriers flagged {flagged} of the last {len(recent)} texts as spam — paused to protect our numbers. "
                "Press “Change message”, pick another approved text, then Save & resume.")
        return
    if action == "pause":
        c.status, c.pause_reason = "PAUSED", why   # number not approved for texting (10DLC)
        return
    last = [s for (s,) in db.query(HsCampaignText.status).filter(
        HsCampaignText.campaign_id == c.id, HsCampaignText.direction == "OUT", HsCampaignText.sent_at.isnot(None),
    ).order_by(HsCampaignText.sent_at.desc()).limit(vc.FAIL_STREAK).all()]
    if len(last) == vc.FAIL_STREAK and all(s == "FAILED" for s in last):
        c.status, c.pause_reason = "PAUSED", f"{vc.FAIL_STREAK} texts in a row failed — paused. Last error: {t.error}"


def on_status(db: Session, st: dict) -> bool:
    """A delivery report (Telnyx webhook or Engage Cloud poll, already normalized).
    True when it was one of ours."""
    t = db.query(HsCampaignText).filter(HsCampaignText.provider_message_id == st["id"]).first()
    if t is None:
        return False
    if st["status"] == "delivered":
        t.status = "DELIVERED"
        t.delivered_at = t.delivered_at or _now()
    elif st["status"] == "failed" and t.status not in ("DELIVERED", "FAILED", "SKIPPED"):
        row = db.query(HsAuthRequest).filter(HsAuthRequest.id == t.request_id).first()
        _failed(db, t, row, st.get("error_code"), st.get("error") or "Not delivered")
    db.commit()
    return True


# ---- Replies --------------------------------------------------------------------------

_QUESTION_START = re.compile(
    r"^(who|what|whats|what's|why|how|is|are|am|can|could|do|does|did|where|when|which|will|would|should|wym|huh)\b", re.I)
_BOT_WORDS = re.compile(r"\b(real person|human|a bot|robot|autorespon|auto respon|automated|scam)\b", re.I)
# Short thank-yous / acks after they were queued: nothing for a person to answer.
_ACKS = {"ok", "okay", "k", "kk", "thanks", "thank you", "thx", "ty", "yes", "yep", "yeah", "done", "great",
         "cool", "got it", "perfect", "sure", "👍", "ok thanks", "ok thank you"}


def looks_like_question(text: Optional[str]) -> bool:
    """A question isn't an answer: "Is this a real person?", "who is this", "how much".
    Those wait for a person instead of queuing a HealthSherpa job."""
    t = (text or "").strip()
    return bool(t) and ("?" in t or bool(_QUESTION_START.match(t)) or bool(_BOT_WORDS.search(t)))


# Replies that say "not so fast" without being a plain no (plain no / STOP /
# scam -> Do-Not-Call is decided earlier by replies.classify). These PAUSE the
# automation for a person (owner's rule: pause only when they don't want to
# move forward; any other question is answered later while automation runs).
_HESITANT = re.compile(
    r"how did you get (my|this)|who gave you|where did you get (my|this)|why do you (need|want)"
    r"|what do you need (it|this|that|my)|is this (legit|real|legal|safe)|is this a joke"
    r"|not (sure|right now|now|today|yet|ready)|maybe (later|tomorrow|next)|\blater\b|call me (later|back|tomorrow)"
    r"|i'?m busy|im busy|\bbusy\b|let me think|i'?ll think|need to think|think about it"
    r"|don'?t want|do not want|dont want|didn'?t (sign up|ask|request)|never (signed up|asked|applied)"
    r"|already (have|got|covered|enrolled|renewed|signed|did)|i'?m covered|im covered|have (an|my own) agent|my agent"
    r"|talk to my (wife|husband|spouse|son|daughter)|ask my (wife|husband|spouse|son|daughter)",
    re.I)


def looks_hesitant(text: Optional[str]) -> bool:
    return bool(_HESITANT.search((text or "").replace("’", "'")))


def company_from(text: Optional[str]) -> Optional[str]:
    """The answer part of a reply: "Oscar, is this free?" -> "Oscar". A reply
    that is only a question -> None (the closer asks them later)."""
    parts = [p.strip() for p in re.split(r"[?!.;,\n]+", text or "") if p.strip()]
    keep = [p for p in parts if not looks_like_question(p) and not _is_ack(p)]
    out = ", ".join(keep).strip()
    return out[:200] or None


def _is_ack(text: Optional[str]) -> bool:
    return re.sub(r"[.!\s]+$", "", (text or "").strip().lower()) in _ACKS

def owner_text(db: Session, tenant_id, phone: str) -> Optional[HsCampaignText]:
    """The HealthSherpa text this reply answers — or None when the number's
    NEWEST text from us was the dialer's (a dialer campaign / inbox text), or
    we never texted it in the last REPLY_WINDOW. Newest sender wins."""
    since = _now() - REPLY_WINDOW
    hs = (db.query(HsCampaignText)
          .filter(HsCampaignText.tenant_id == tenant_id, HsCampaignText.phone_number == phone,
                  HsCampaignText.direction == "OUT", HsCampaignText.sent_at >= since,
                  HsCampaignText.status.in_(("SENDING", "SENT", "DELIVERED")))
          .order_by(HsCampaignText.sent_at.desc()).first())
    if hs is None:
        return None
    dialer_campaign = db.query(func.max(TextCampaignRecipient.sent_at)).filter(
        TextCampaignRecipient.tenant_id == tenant_id, TextCampaignRecipient.phone_number == phone).scalar()
    dialer_single = db.query(func.max(SmsMessage.created_at)).filter(
        SmsMessage.tenant_id == tenant_id, SmsMessage.phone_number == phone,
        SmsMessage.direction == "OUTBOUND").scalar()
    newest_dialer = max([d for d in (dialer_campaign, dialer_single) if d is not None], default=None)
    if newest_dialer is not None and newest_dialer > hs.sent_at:
        return None
    return hs


def _to_dnc(db: Session, row: HsAuthRequest, why: str) -> None:
    now = _now()
    row.convo, row.convo_detail = "DNC", why
    row.updated_at = now
    _cancel_queued(db, row)
    if row.status in service.ACTIVE:
        service._set_status(row, "CANCELLED", "Client opted out by text — stopped.", "opted_out")
    elif row.status in ("PENDING", "TEXTING"):
        service._set_status(row, "CANCELLED", "Client opted out by text.", "opted_out")
    else:
        service._event(row, "opted_out", None, why)


def on_inbound(db: Session, tenant_id, phone: str, to_raw: Optional[str], text: Optional[str],
               message_id: Optional[str], kind: str) -> Optional[dict]:
    """A text to our numbers, BEFORE the dialer sees it (service.on_inbound_sms).
    None = not a HealthSherpa conversation (the dialer handles it as always).
    Otherwise it is handled here completely and the dialer never runs."""
    last = owner_text(db, tenant_id, phone)
    if last is None:
        return None
    if message_id and db.query(HsCampaignText.id).filter(HsCampaignText.provider_message_id == message_id,
                                                         HsCampaignText.direction == "IN").first():
        return {"ok": True, "result": "duplicate"}
    row = db.query(HsAuthRequest).filter(HsAuthRequest.id == last.request_id).first()
    c = db.query(HsTextCampaign).filter(HsTextCampaign.id == last.campaign_id).first()
    if row is None or c is None:
        return None
    now = _now()
    body = (text or "")[:1600]
    db.add(HsCampaignText(tenant_id=tenant_id, campaign_id=c.id, request_id=row.id, phone_number=phone,
                          direction="IN", kind="REPLY", body=body, status="RECEIVED", reply_kind=kind,
                          provider_message_id=message_id, sent_at=now))
    row.last_text_at = now
    row.updated_at = now

    from app.sms_queue.services import queue_service as qs

    send_now = False
    question = looks_like_question(body)
    # Waiting for "is <email> still current?" (or skipped for no answer — a late YES counts).
    awaiting_email = bool(row.hs_email) and row.email_confirmed_at is None and (
        row.status == "EMAIL_CHECK" or (row.status == "NEEDS_REVIEW" and row.step == "email_unconfirmed"))
    # A plain "no" here means "that email isn't current", not "stop texting me".
    email_no = awaiting_email and kind == replies.NEGATIVE and not replies.NEGATIVE_PHRASES.search(body.lower())
    if kind in replies.NEGATIVE_KINDS and not email_no:
        # Exactly the dialer's rule: every negative goes on Do-Not-Call forever.
        qs.add_to_dnc(db, tenant_id, phone, replies.DNC_REASON[kind])
        _to_dnc(db, row, f"Opted out by text: “{body[:120]}”")
        row.needs_reply = False
        result = "hs_dnc"
    elif row.convo == "DNC" or qs.is_dnc(db, tenant_id, phone):
        service._event(row, "reply", None, f"Text saved (number is on Do-Not-Call): “{body[:200]}”")
        result = "hs_saved_dnc"
    elif c.deleted_at is not None or row.deleted_at is not None:
        # Campaign removed: keep the text (and keep it away from the dialer), send nothing.
        service._event(row, "reply", None, f"Text saved (campaign removed — nothing sent): “{body[:200]}”")
        result = "hs_saved_removed"
    elif awaiting_email:
        result = _email_answer(db, row, c, body, kind, email_no, question, to_raw, last)
        send_now = result == "hs_email_confirmed"
    elif row.convo in ("BLAST_SENT", "BLAST_FAILED") and looks_hesitant(body):
        # "How did you get my number?" — not a yes yet: no follow-up, a person answers.
        row.needs_reply = True
        service._event(row, "hesitant", None, f"Hesitant: “{body[:200]}” — paused for a person to reply")
        result = "hs_hesitant"
    elif row.convo in ("BLAST_SENT", "BLAST_FAILED"):
        row.yes_text, row.yes_at = body, now
        row.convo, row.convo_detail = "REPLIED", None
        to = replies.normalize_phone(to_raw) or last.from_number
        db.add(HsCampaignText(tenant_id=tenant_id, campaign_id=c.id, request_id=row.id, phone_number=phone,
                              direction="OUT", kind="FOLLOWUP", body=vc.render(followup_of(c), row.first_name),
                              from_number=to, status="QUEUED"))
        service._event(row, "replied", None, f"Replied “{body[:200]}” — sending the follow-up")
        if question:
            row.needs_reply = True  # the follow-up still goes; a person may want to answer too
        send_now = True
        result = "hs_followup"
    elif row.convo in ("FOLLOWUP_SENT", "NO_ANSWER") and looks_hesitant(body):
        # They don't want to move forward (yet): PAUSE — a person replies first.
        row.needs_reply = True
        service._event(row, "hesitant", None, f"Hesitant: “{body[:200]}” — paused for a person to reply (not queued)")
        result = "hs_hesitant"
    elif row.convo in ("FOLLOWUP_SENT", "NO_ANSWER"):
        # Any other answer moves forward — even with a question in it ("Oscar,
        # is this free?"): HealthSherpa runs now, the question is flagged for later.
        late = row.convo == "NO_ANSWER"
        row.renewing_company, row.answered_at = company_from(body), now
        row.convo, row.convo_detail = "ANSWERED", None
        row.needs_reply = question
        service._set_status(row, "PENDING", "Queued for HealthSherpa (auto mode).", "answered")
        service._event(row, "answered", None,
                       f"{'Late answer' if late else 'Answered'}: “{body[:200]}” — queued for HealthSherpa"
                       + (" (their question is waiting for a reply)" if question else ""))
        result = "hs_answered"
    else:
        # Anything else (e.g. "I didn't get the link") — a person should read it,
        # unless it's just "ok" / "thanks".
        if question or not _is_ack(body):
            row.needs_reply = True
        service._event(row, "reply", None, f"Text: “{body[:200]}”")
        result = "hs_saved"
    db.commit()
    if send_now:
        tick(db, tenant_id)  # the follow-up goes now, not on the next beat
    return {"ok": True, "result": result, "kind": kind, "hs_request_id": str(row.id)}


def agent_full_name(db: Session, c: HsTextCampaign) -> str:
    u = db.query(User).filter(User.id == c.hs_agent_id).first() if c and c.hs_agent_id else None
    return f"{u.first_name or ''} {u.last_name or ''}".strip() if u else ""


def _reminder_body(db: Session, c: HsTextCampaign, r: HsAuthRequest) -> str:
    """The reminder as-is (no STOP line added — spec), {agent_name} filled in."""
    return auth_texts.build(c.reminder_text or REMINDER_DRAFT, agent_full_name(db, c))


def pre_link(db: Session, row: HsAuthRequest) -> dict:
    """The extension is about to press "Text link": send our MAIN text now, and
    tell it how long to wait so ours arrives first. Campaign clients only; once
    per run; never for an email run (the text says "another TEXT")."""
    if row.campaign_id is None or (row.send_by or "text") == "email" or row.status not in service.ACTIVE:
        return {"main_sent": False, "wait_s": 0}
    c = db.query(HsTextCampaign).filter(HsTextCampaign.id == row.campaign_id).first()
    tid = str(row.tenant_id)
    already = db.query(HsCampaignText).filter(
        HsCampaignText.request_id == row.id, HsCampaignText.kind == "AUTH_MAIN",
        HsCampaignText.created_at >= (row.started_at or _now())).first()
    if already is None:
        db.add(HsCampaignText(
            tenant_id=row.tenant_id, campaign_id=c.id, request_id=row.id, phone_number=e164(row.phone),
            direction="OUT", kind="AUTH_MAIN", status="QUEUED", from_number=_last_from(db, row.id),
            body=auth_texts.build(auth_texts.AUTH_MAIN_TEXT, agent_full_name(db, c))))
        db.commit()
        tick(db, tid)  # goes now (a reply conversation: any hour)
    t = (db.query(HsCampaignText).filter(HsCampaignText.request_id == row.id, HsCampaignText.kind == "AUTH_MAIN")
         .order_by(HsCampaignText.created_at.desc()).first())
    sent = t is not None and t.status in ("SENDING", "SENT", "DELIVERED")
    return {"main_sent": sent, "wait_s": pre_link_wait() if sent else 0}


def _first(name: Optional[str]) -> str:
    return (str(name or "").strip().split(" ")[0] or "there").capitalize()


def _email_answer(db: Session, row: HsAuthRequest, c: HsTextCampaign, body: str, kind: str, email_no: bool,
                  question: bool, to_raw: Optional[str], last) -> str:
    """Their answer to "is <email> still your current email?"."""
    now = _now()
    given = [e.lower() for e in EMAIL_RE.findall(body)]
    ours = (row.hs_email or "").lower()
    if given and ours not in given:
        # A different email: changing it in HealthSherpa is a long manual process.
        row.needs_reply = True
        service._set_status(row, "NEEDS_REVIEW",
                            f"Gave a different email ({given[0]}) than HealthSherpa has ({row.hs_email}) — "
                            "skipped; a person must update the contact info in HealthSherpa.", "email_different")
        return "hs_email_different"
    if email_no or (EMAIL_NO.search(body) and not given):
        service._set_status(row, "NEEDS_REVIEW", f"Said {row.hs_email} isn't their current email — skipped.", "email_no")
        return "hs_email_no"
    if kind == replies.YES or given or EMAIL_YES.search(body):
        agent = db.query(User).filter(User.id == c.hs_agent_id).first()
        agent_name = (f"{agent.first_name or ''} {agent.last_name or ''}".strip() if agent else "") or "your agent"
        row.email_confirmed_at = now
        row.send_by = "email"
        row.needs_reply = question
        db.add(HsCampaignText(
            tenant_id=row.tenant_id, campaign_id=c.id, request_id=row.id, phone_number=row_phone(row),
            direction="OUT", kind="EMAIL_NOTE", status="QUEUED",
            from_number=replies.normalize_phone(to_raw) or last.from_number,
            body=vc.render(EMAIL_NOTE_TEXT.format(first=_first(row.first_name), email=row.hs_email, agent=agent_name),
                           row.first_name)))
        service._set_status(row, "PENDING", f"Confirmed {row.hs_email} — queued to send the HealthSherpa link by EMAIL.",
                            "email_confirmed")
        return "hs_email_confirmed"
    # Something else ("who is this?") — keep waiting; a person may want to answer.
    row.needs_reply = True
    service._event(row, "reply", None, f"Text while confirming their email: “{body[:200]}”")
    return "hs_saved"


def row_phone(row: HsAuthRequest) -> str:
    return e164(row.phone)


# ---- Auto mode (the agent's portal tab asks for the next job) ---------------------------

def consent_note(row: HsAuthRequest) -> str:
    return (f"Consent by text (no agent tick): replied “{(row.yes_text or '')[:200]}” at {_et(row.yes_at)}; "
            f"answered “{(row.renewing_company or '')[:200]}” at {_et(row.answered_at)}.")


def beat(db: Session, tenant_id, user: User, *, on: bool = True, ext_version: Optional[str] = None,
         hidden: Optional[bool] = None, reason: Optional[str] = None) -> None:
    """Remember the agent's auto-mode tab was just seen (for the status panel)."""
    hb = db.get(HsAutoHeartbeat, user.id)
    if hb is None:
        hb = HsAutoHeartbeat(user_id=user.id, tenant_id=tenant_id)
        db.add(hb)
    hb.auto_on, hb.seen_at = bool(on), _now()
    if ext_version is not None:
        hb.ext_version = str(ext_version)[:20] or None
    if hidden is not None:
        hb.tab_hidden = bool(hidden)
    hb.reason = (reason or None) if on else "off"


def next_job(db: Session, tenant_id, user: User, ext_version: Optional[str] = None,
             hidden: Optional[bool] = None) -> dict:
    out = _next_job(db, tenant_id, user)
    beat(db, tenant_id, user, ext_version=ext_version, hidden=hidden,
         reason="started" if out.get("job") else out.get("reason"))
    db.commit()
    return out


def _next_job(db: Session, tenant_id, user: User) -> dict:
    """Start the next answered client for THIS agent, or say why not. The
    server still enforces the daily limit and one client at a time."""
    tick(db, tenant_id)
    service.sweep_stale(db, tenant_id)
    # Two auto tabs for one agent must never both start a job.
    db.execute(sql_text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"hs-auto:{user.id}"})
    mine = (db.query(HsAuthRequest)
            .filter(HsAuthRequest.tenant_id == tenant_id, HsAuthRequest.started_by == user.id,
                    HsAuthRequest.status.in_(service.ACTIVE), HsAuthRequest.deleted_at.is_(None)).first())
    if mine:
        db.commit()
        return {"job": None, "reason": "running", "running_id": str(mine.id)}
    waiting = (db.query(HsAuthRequest, HsTextCampaign)
               .join(HsTextCampaign, HsTextCampaign.id == HsAuthRequest.campaign_id)
               .filter(HsAuthRequest.tenant_id == tenant_id, HsAuthRequest.status == "PENDING",
                       HsAuthRequest.convo == "ANSWERED", HsAuthRequest.deleted_at.is_(None),
                       HsTextCampaign.hs_agent_id == user.id)
               .order_by(HsAuthRequest.answered_at.asc()).limit(50).all())
    if not waiting:
        db.commit()
        return {"job": None, "reason": "idle", "waiting": 0}
    u = service.usage(db, tenant_id, user.id)
    if u["left"] <= 0:
        db.commit()
        return {"job": None, "reason": "limit", "waiting": len(waiting), "usage": u}
    # Any hour: every queued client answered our follow-up minutes ago, and
    # speed is what gets the link authorized (it only lives 15 minutes).
    r, c = waiting[0]
    out = service.start(db, tenant_id, user, str(r.id), auto=True,
                        resends=1 if c.resend_on_expiry else 0, consent=consent_note(r),
                        link_wait=c.expire_minutes)
    out["waiting"] = len(waiting) - 1
    return out


def release(db: Session, tenant_id, user: User, request_id: str) -> dict:
    """The extension never took the job (not installed / busy): put the client
    back in the queue and give the daily slot back."""
    row = service.get_request(db, tenant_id, user, request_id)
    if row.campaign_id is None or row.status != "IN_PROGRESS" or str(row.started_by) != str(user.id) \
            or row.step != "start" or not row.started_at or row.started_at < _now() - timedelta(minutes=2):
        raise CampaignError("This job can't be put back.", 409)
    run = (db.query(HsAuthRun).filter(HsAuthRun.request_id == row.id, HsAuthRun.user_id == user.id)
           .order_by(HsAuthRun.created_at.desc()).first())
    if run is not None:
        db.delete(run)
    row.runs = max(0, (row.runs or 1) - 1)
    row.job_token_hash = None
    service._set_status(row, "PENDING", "The extension didn't take it — back in the queue.", "released")
    db.commit()
    return {"ok": True}


# ---- Read models ----------------------------------------------------------------------

def _stage_conditions():
    """One "stage" per client = text conversation + HealthSherpa status, for
    the table's filter chips and the export."""
    R = HsAuthRequest
    waiting = R.needs_reply.is_(True)
    not_waiting = R.needs_reply.is_(False)
    raw = {
        "QUEUED": ("Not texted yet", R.convo == "QUEUED"),
        "TEXTED": ("Texted — no reply", R.convo == "BLAST_SENT"),
        "ASKED": ("Asked company", R.convo.in_(("REPLIED", "FOLLOWUP_SENT"))),
        "NO_ANSWER": ("No answer yet", R.convo == "NO_ANSWER"),
        "HS_QUEUED": ("Queued for HealthSherpa", and_(R.convo == "ANSWERED", R.status == "PENDING")),
        "HS_RUNNING": ("Running in HealthSherpa", and_(R.convo == "ANSWERED", R.status == "IN_PROGRESS")),
        "LINK_SENT": ("Link sent", and_(R.convo == "ANSWERED", R.status == "LINK_SENT")),
        "AUTHORIZED": ("Authorized", R.status == "AUTHORIZED"),
        "UNCONFIRMED": ("Check in HealthSherpa", and_(R.convo == "ANSWERED", R.status == "UNCONFIRMED")),
        "EMAIL_CHECK": ("Confirming email", and_(R.convo == "ANSWERED", R.status == "EMAIL_CHECK")),
        "EXPIRED": ("Expired", and_(R.convo == "ANSWERED", R.status == "EXPIRED")),
        "HS_REVIEW": ("Needs a look", and_(R.convo == "ANSWERED",
                                           R.status.in_(("NOT_FOUND", "NEEDS_REVIEW", "FAILED", "CANCELLED", "INVALID")))),
        "DNC": ("Opted out (DNC)", R.convo == "DNC"),
        "NOT_SENT": ("Not sent", R.convo.in_(("SKIPPED", "BLAST_FAILED", "CANCELLED"))),
        "INVALID": ("Fix data", R.convo == "INVALID"),
    }
    # "Needs reply" wins over every stage but Opted out, so each client counts once.
    out = {"NEEDS_REPLY": ("Needs reply", and_(waiting, R.convo != "DNC"))}
    for k, (label, cond) in raw.items():
        out[k] = (label, cond if k == "DNC" else and_(cond, not_waiting))
    return out


def stage_of(r: HsAuthRequest) -> str:
    if r.convo == "DNC":
        return "DNC"
    if r.needs_reply:
        return "NEEDS_REPLY"
    if r.status == "AUTHORIZED":
        return "AUTHORIZED"
    cv = r.convo
    if cv == "ANSWERED":
        return {"PENDING": "HS_QUEUED", "IN_PROGRESS": "HS_RUNNING", "LINK_SENT": "LINK_SENT",
                "EXPIRED": "EXPIRED", "UNCONFIRMED": "UNCONFIRMED", "EMAIL_CHECK": "EMAIL_CHECK"}.get(r.status, "HS_REVIEW")
    return {"QUEUED": "QUEUED", "BLAST_SENT": "TEXTED", "REPLIED": "ASKED", "FOLLOWUP_SENT": "ASKED",
            "NO_ANSWER": "NO_ANSWER", "DNC": "DNC", "INVALID": "INVALID"}.get(cv or "", "NOT_SENT")


def _counts(db: Session, ids: list) -> dict:
    R = HsAuthRequest
    out = {i: {} for i in ids}
    if not ids:
        return out
    cols = [
        func.count(R.id).label("total"),
        func.count(R.id).filter(R.convo == "QUEUED").label("queued"),
        func.count(R.id).filter(R.convo.notin_(NOT_TEXTED)).label("sent"),
        func.count(R.id).filter(R.yes_at.isnot(None)).label("positive"),
        func.count(R.id).filter(R.answered_at.isnot(None)).label("answered"),
        func.count(R.id).filter(R.convo == "NO_ANSWER").label("no_answer"),
        func.count(R.id).filter(R.link_sent_at.isnot(None)).label("link_sent"),
        func.count(R.id).filter(R.status == "AUTHORIZED").label("authorized"),
        func.count(R.id).filter(and_(R.convo == "ANSWERED", R.status == "EXPIRED")).label("expired"),
        func.count(R.id).filter(and_(R.convo == "ANSWERED", R.status == "UNCONFIRMED")).label("unconfirmed"),
        func.count(R.id).filter(R.convo == "DNC").label("dnc"),
        func.count(R.id).filter(R.convo == "INVALID").label("invalid"),
        func.count(R.id).filter(R.convo.in_(("SKIPPED", "BLAST_FAILED"))).label("failed"),
        func.count(R.id).filter(and_(*_retext_conditions(_now()))).label("retext_ready"),
    ]
    for row in db.query(R.campaign_id, *cols).filter(R.campaign_id.in_(ids), R.deleted_at.is_(None)).group_by(R.campaign_id):
        out[row[0]] = {k: int(v) for k, v in row._asdict().items() if k != "campaign_id"}
    replied = dict(db.query(HsCampaignText.campaign_id, func.count(func.distinct(HsCampaignText.request_id)))
                   .filter(HsCampaignText.campaign_id.in_(ids), HsCampaignText.direction == "IN")
                   .group_by(HsCampaignText.campaign_id).all())
    retexted = dict(db.query(HsCampaignText.campaign_id, func.count(func.distinct(HsCampaignText.request_id)))
                    .filter(HsCampaignText.campaign_id.in_(ids), HsCampaignText.kind == "RETEXT",
                            HsCampaignText.status.notin_(("QUEUED", "CANCELLED", "SKIPPED")))
                    .group_by(HsCampaignText.campaign_id).all())
    retext_queued = dict(db.query(HsCampaignText.campaign_id, func.count(HsCampaignText.id))
                         .filter(HsCampaignText.campaign_id.in_(ids), HsCampaignText.kind == "RETEXT",
                                 HsCampaignText.status == "QUEUED")
                         .group_by(HsCampaignText.campaign_id).all())
    for i in ids:
        out[i]["replied"] = int(replied.get(i, 0))
        out[i]["retexted"] = int(retexted.get(i, 0))
        out[i]["retext_queued"] = int(retext_queued.get(i, 0))
    return out


def campaign_dict(c: HsTextCampaign, counts: dict, names: dict) -> dict:
    return {
        "id": str(c.id), "name": c.name, "template": c.template, "status": c.status,
        "pause_reason": c.pause_reason, "file_name": c.file_name,
        "hs_agent_id": str(c.hs_agent_id), "hs_agent_name": names.get(c.hs_agent_id),
        "rows_in_file": c.rows_in_file, "skipped_invalid": c.skipped_invalid,
        "skipped_no_phone": c.skipped_no_phone, "skipped_duplicate": c.skipped_duplicate,
        "skipped_dnc": c.skipped_dnc,
        "answer_wait_minutes": c.answer_wait_minutes, "reminder_enabled": c.reminder_enabled,
        "reminder_text": c.reminder_text, "reminder_minutes": c.reminder_minutes,
        "expire_minutes": c.expire_minutes, "resend_on_expiry": c.resend_on_expiry,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "started_at": c.started_at.isoformat() if c.started_at else None,
        "archived_at": c.archived_at.isoformat() if c.archived_at else None,
        "finished_at": c.finished_at.isoformat() if c.finished_at else None,
        "followup_text": followup_of(c), "followup_custom": bool((c.followup_text or "").strip()),
        "counts": counts or {},
        "preview": vc.render(c.template, "Jane"),
    }


def overview(db: Session, tenant_id, user: User) -> dict:
    camps = (db.query(HsTextCampaign).filter(HsTextCampaign.tenant_id == tenant_id, HsTextCampaign.deleted_at.is_(None))
             .order_by(HsTextCampaign.created_at.desc()).limit(100).all())
    counts = _counts(db, [c.id for c in camps])
    names = service._names(db, {c.hs_agent_id for c in camps})
    mine_waiting = (db.query(func.count(HsAuthRequest.id))
                    .join(HsTextCampaign, HsTextCampaign.id == HsAuthRequest.campaign_id)
                    .filter(HsAuthRequest.tenant_id == tenant_id, HsAuthRequest.status == "PENDING",
                            HsAuthRequest.convo == "ANSWERED", HsAuthRequest.deleted_at.is_(None),
                            HsTextCampaign.hs_agent_id == user.id).scalar()) or 0
    return {
        "campaigns": [campaign_dict(c, counts.get(c.id), names) for c in camps],
        "can_manage": can_manage(user),
        "is_hs_agent": any(str(c.hs_agent_id) == str(user.id) for c in camps),
        "my_queue": int(mine_waiting),
        "usage": service.usage(db, tenant_id, user.id),
        "followup_text": FOLLOWUP_TEXT,
        "blast_default": BLAST_DEFAULT,
        "me": str(user.id),
        "reminder_draft": REMINDER_DRAFT,
        "stages": {k: v[0] for k, v in _stage_conditions().items()},
        "needs_reply": int(db.query(func.count(HsAuthRequest.id)).filter(
            HsAuthRequest.tenant_id == tenant_id, HsAuthRequest.campaign_id.isnot(None),
            HsAuthRequest.deleted_at.is_(None), HsAuthRequest.needs_reply.is_(True),
            HsAuthRequest.convo != "DNC").scalar() or 0),
        "sent_today": vc.sent_today(db, tenant_id),
        "daily_cap": vc.daily_cap(),
        "state_numbers": vc.numbers_by_state(vc.senders(db, tenant_id)),
        "texting_provider": sms_gateway.active(db, tenant_id),
        "retext_max": RETEXT_MAX,
        "simulating": telnyx.simulating(),
    }


# ---- Automation status: the "full picture" panel on the campaign page -----------------

AUTO_ALIVE = timedelta(seconds=150)    # a hidden tab's 5-s poll can slow to once a minute
STUCK_AFTER = timedelta(minutes=3)     # a running job with no report for this long
REVIEW = ("NOT_FOUND", "NEEDS_REVIEW", "FAILED", "CANCELLED", "INVALID")


def _next_open(s, now: datetime, state: Optional[str]) -> Optional[datetime]:
    """When texting hours next open for this state (15-minute steps, 2 days ahead)."""
    t = now.replace(second=0, microsecond=0)
    t = t - timedelta(minutes=t.minute % 15)
    for i in range(1, 4 * 48 + 1):
        c = t + timedelta(minutes=15 * i)
        if vc.in_hours(s, c, state):
            return c
    return None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def automation_status(db: Session, tenant_id, user: User) -> dict:
    """Everything an admin needs to see whether the automation is working,
    what it's waiting for and what's blocking it — one call, polled by the page."""
    now = _now()
    R = HsAuthRequest
    issues: list[dict] = []

    def issue(level: str, code: str, title: str, detail: str = "", **extra):
        issues.append({"level": level, "code": code, "title": title, "detail": detail, **extra})

    camps = (db.query(HsTextCampaign).filter(HsTextCampaign.tenant_id == tenant_id, HsTextCampaign.deleted_at.is_(None),
                                             HsTextCampaign.status != "DRAFT").all())
    base = db.query(R).filter(R.tenant_id == tenant_id, R.campaign_id.isnot(None), R.deleted_at.is_(None))

    # Live pipeline (one stage per client, same as the table's chips).
    conds = _stage_conditions()
    row = base.with_entities(*[func.count(R.id).filter(cond).label(k) for k, (_l, cond) in conds.items()]).one()
    pipeline = {k: int(v or 0) for k, v in row._asdict().items()}
    pipeline["YES"] = int(base.filter(R.yes_at.isnot(None)).count())

    # Today (midnight Eastern).
    day = service._today_start_utc()
    t = base.with_entities(
        func.count(R.id).filter(R.link_sent_at >= day).label("links_sent"),
        func.count(R.id).filter(R.authorized_at >= day).label("authorized"),
        func.count(R.id).filter(R.answered_at >= day).label("answered"),
        func.count(R.id).filter(and_(R.convo == "DNC", R.updated_at >= day)).label("opted_out"),
        func.count(R.id).filter(and_(R.status.in_(REVIEW), R.convo == "ANSWERED", R.updated_at >= day)).label("stopped"),
    ).one()
    today = {k: int(v or 0) for k, v in t._asdict().items()}
    today["replies"] = int(db.query(func.count(func.distinct(HsCampaignText.request_id))).filter(
        HsCampaignText.tenant_id == tenant_id, HsCampaignText.direction == "IN",
        HsCampaignText.created_at >= day).scalar() or 0)
    today["texts_sent"] = vc.sent_today(db, tenant_id)
    today["daily_cap"] = vc.daily_cap()

    # Texting hours (only the blast + re-texts wait for them).
    s = vc.hours_settings(db, tenant_id)
    start_h = int(getattr(s, "window_start_hour", None) or 8)
    end_h = int(getattr(s, "window_end_hour", None) or 20)
    # Not texted yet (the blast is sent straight from these rows) + queued re-texts.
    waiting_rows = (db.query(R.state, HsTextCampaign.status, func.count(R.id))
                    .join(HsTextCampaign, HsTextCampaign.id == R.campaign_id)
                    .filter(R.tenant_id == tenant_id, R.deleted_at.is_(None), R.convo == "QUEUED",
                            HsTextCampaign.status.in_(("RUNNING", "PAUSED")))
                    .group_by(R.state, HsTextCampaign.status).all())
    waiting_rows += (db.query(R.state, HsTextCampaign.status, func.count(HsCampaignText.id))
                     .join(R, R.id == HsCampaignText.request_id)
                     .join(HsTextCampaign, HsTextCampaign.id == HsCampaignText.campaign_id)
                     .filter(HsCampaignText.tenant_id == tenant_id, HsCampaignText.status == "QUEUED",
                             HsCampaignText.kind == "RETEXT")
                     .group_by(R.state, HsTextCampaign.status).all())
    states: dict[str, dict] = {}
    paused_texts = 0
    for st, cstatus, n in waiting_rows:
        if cstatus == "PAUSED":
            paused_texts += int(n)
            continue
        key = (st or "").upper() or "??"
        d = states.setdefault(key, {"state": key, "waiting": 0})
        d["waiting"] += int(n)
    for key, d in states.items():
        st = None if key == "??" else key
        d["open"] = vc.in_hours(s, now, st)
        d["opens_at"] = None if d["open"] else _iso(_next_open(s, now, st))
    hours = {
        "start_hour": start_h, "end_hour": end_h, "ignored": s is None,
        "states": sorted(states.values(), key=lambda d: (d["open"], d["opens_at"] or "", d["state"])),
        "waiting_open": sum(d["waiting"] for d in states.values() if d["open"]),
        "waiting_closed": sum(d["waiting"] for d in states.values() if not d["open"]),
        "paused": paused_texts,
        # Is it daytime for the main US zones right now? (for the clock line)
        "eastern_open": vc.in_hours(s, now, "NY"), "pacific_open": vc.in_hours(s, now, "CA"),
    }
    if hours["waiting_closed"]:
        nxt = min((d["opens_at"] for d in states.values() if not d["open"] and d["opens_at"]), default=None)
        closed = ", ".join(d["state"] for d in hours["states"] if not d["open"])
        issue("info", "HOURS", f"{hours['waiting_closed']} campaign text(s) waiting for texting hours "
              f"({start_h % 12 or 12} am – {end_h % 12 or 12} pm client time)",
              f"Outside hours now for: {closed}. They go out by themselves when hours open. "
              "Replies, follow-ups and HealthSherpa links are NOT held — they go any hour.", opens_at=nxt)

    # Campaigns / numbers / carrier cap.
    for c in camps:
        if c.status == "PAUSED":
            reason = c.pause_reason or "Paused by a manager."
            issue("error" if c.pause_reason else "warn", "PAUSED", f"“{c.name}” is paused", reason,
                  campaign_id=str(c.id))
    if any(c.status == "RUNNING" for c in camps) and not vc.senders(db, tenant_id):
        issue("error", "NO_NUMBERS", "No sending numbers",
              sms_gateway.not_ready(db, tenant_id) or "No texting numbers are set up — nothing can be texted.")
    if today["texts_sent"] >= today["daily_cap"] > 0:
        issue("warn", "CAP", "Daily text cap reached",
              f"{today['texts_sent']} of {today['daily_cap']} texts sent today — campaign texts wait until tomorrow.")

    # The HealthSherpa agent(s): auto mode, login, running client.
    agents = []
    agent_ids = {c.hs_agent_id for c in camps}
    names = service._names(db, agent_ids)
    for aid in agent_ids:
        name = names.get(aid) or "the HealthSherpa agent"
        queue = int(db.query(func.count(R.id)).join(HsTextCampaign, HsTextCampaign.id == R.campaign_id)
                    .filter(R.tenant_id == tenant_id, R.status == "PENDING", R.convo == "ANSWERED",
                            R.deleted_at.is_(None), HsTextCampaign.hs_agent_id == aid).scalar() or 0)
        hb = db.get(HsAutoHeartbeat, aid)
        alive = bool(hb and hb.auto_on and hb.seen_at and hb.seen_at >= now - AUTO_ALIVE)
        run = (db.query(R).filter(R.tenant_id == tenant_id, R.started_by == aid, R.status.in_(service.ACTIVE),
                                  R.deleted_at.is_(None)).order_by(R.started_at.desc()).first())
        u = service.usage(db, tenant_id, aid)
        running = None
        if run is not None:
            last = run.last_report_at or run.started_at
            running = {
                "id": str(run.id), "name": f"{run.first_name} {run.last_name}".strip(), "status": run.status,
                "step": run.step, "detail": run.status_detail, "started_at": _iso(run.started_at),
                "link_sent_at": _iso(run.link_sent_at), "last_report_at": _iso(last),
                "login": run.step == "login",
            }
            if running["login"]:
                issue("error", "LOGIN", f"HealthSherpa login needed on {name}'s computer",
                      f"{running['name']} is waiting. Log in to HealthSherpa in the Chrome tab the extension "
                      "opened (email, password and the code) — it carries on by itself. If nobody logs in "
                      "within 15 minutes this client stops as “Needs a look”.",
                      request_id=running["id"], since=_iso(last), agent=name)
            elif last and last < now - STUCK_AFTER and run.status == "IN_PROGRESS":
                issue("warn", "STUCK", f"The extension hasn't reported for {int((now - last).total_seconds() // 60)} min",
                      f"{running['name']} is at step “{run.step or 'start'}”. {name}'s computer may be asleep "
                      "or Chrome closed.", request_id=running["id"])
        if queue and not alive:
            if hb is None:
                why = "Auto mode has never been turned on."
            elif not hb.auto_on:
                why = f"Auto mode was turned off at {_et(hb.seen_at)}."
            else:
                why = (f"Their HealthSherpa page was last seen at {_et(hb.seen_at)} — the tab is closed, "
                       "the computer is asleep or Chrome is closed.")
            issue("error", "AUTO_OFF", f"{queue} client(s) waiting, but auto mode isn't running for {name}",
                  why + " Open the HealthSherpa page on that computer and turn Auto mode on.")
        elif not alive and any(c.hs_agent_id == aid and (c.status in ("RUNNING", "PAUSED") or (
                c.finished_at and c.finished_at >= now - timedelta(days=3))) for c in camps):
            # Replies keep coming for days after the blast is done.
            issue("warn", "AUTO_IDLE", f"Auto mode is off for {name}",
                  "Nobody is waiting right now, but it must be on (page open, HealthSherpa logged in) "
                  "when clients answer — links only live 15 minutes.")
        if queue and u["left"] <= 0:
            issue("warn", "LIMIT", f"{name} reached today's HealthSherpa limit ({u['limit']})",
                  f"{queue} client(s) wait until midnight Eastern.")
        agents.append({
            "id": str(aid), "name": name, "queue": queue, "alive": alive,
            "auto_on": bool(hb and hb.auto_on), "seen_at": _iso(hb.seen_at if hb else None),
            "ext_version": hb.ext_version if hb else None, "tab_hidden": hb.tab_hidden if hb else None,
            "reason": hb.reason if hb else None, "usage": u, "running": running,
        })

    if pipeline.get("NEEDS_REPLY"):
        issue("warn", "NEEDS_REPLY", f"{pipeline['NEEDS_REPLY']} client(s) need a reply from a person",
              "They asked something or hesitated — open “Needs reply” and answer them.")

    # Recent stops (last 24 h) with the reason, newest first.
    recent = (base.filter(R.status.in_(REVIEW), R.convo == "ANSWERED", R.updated_at >= now - timedelta(hours=24))
              .order_by(R.updated_at.desc()).limit(10).all())
    if recent:
        issue("warn", "ERRORS", f"{len(recent)} HealthSherpa run(s) stopped in the last 24 h",
              "See “Recent problems” below — open a client for the full steps.")
    if telnyx.simulating():
        issue("info", "SIM", "Test mode", "No real texts are sent (simulator).")

    order = {"error": 0, "warn": 1, "info": 2}
    issues.sort(key=lambda i: order.get(i["level"], 3))
    level = "error" if any(i["level"] == "error" for i in issues) else \
        "warn" if any(i["level"] == "warn" for i in issues) else "ok"
    return {
        "now": _iso(now), "level": level, "issues": issues, "pipeline": pipeline, "today": today,
        "hours": hours, "agents": sorted(agents, key=lambda a: a["name"]),
        "recent_problems": [{
            "id": str(r.id), "name": f"{r.first_name} {r.last_name}".strip(), "status": r.status,
            "detail": r.status_detail, "step": r.step, "at": _iso(r.updated_at),
        } for r in recent],
        "campaigns": {"running": sum(c.status == "RUNNING" for c in camps),
                      "paused": sum(c.status == "PAUSED" for c in camps)},
    }


def _client_query(db: Session, tenant_id, *, campaign: Optional[str], stage: Optional[str], q: Optional[str]):
    R = HsAuthRequest
    base = db.query(R).filter(R.tenant_id == tenant_id, R.campaign_id.isnot(None), R.deleted_at.is_(None))
    if campaign:
        base = base.filter(R.campaign_id == campaign)
    if q and q.strip():
        like = f"%{q.strip()}%"
        digits = re.sub(r"\D", "", q)
        conds = [R.first_name.ilike(like), R.last_name.ilike(like), (R.first_name + " " + R.last_name).ilike(like),
                 R.hs_app_id.ilike(like), R.renewing_company.ilike(like)]
        if len(digits) >= 3:
            conds.append(R.phone.ilike(f"%{digits}%"))
        base = base.filter(or_(*conds))
    conds = _stage_conditions()
    if stage == "YES":
        # Not a stage: everyone who replied positively, wherever they are now (status panel chip).
        return base, base.filter(R.yes_at.isnot(None))
    rows_q = base.filter(conds[stage][1]) if stage and stage in conds else base
    return base, rows_q


def _stage_counts(db: Session, base) -> dict:
    cols = [func.count(HsAuthRequest.id).filter(cond).label(key) for key, (_l, cond) in _stage_conditions().items()]
    row = base.with_entities(func.count(HsAuthRequest.id).label("ALL"), *cols).one()
    return {k: int(v or 0) for k, v in row._asdict().items()}


def client_dict(r: HsAuthRequest, camps: dict, names: dict, *, last_texts: dict | None = None) -> dict:
    d = service.serialize(r, names)
    c = camps.get(r.campaign_id)
    d.update({
        "campaign_id": str(r.campaign_id) if r.campaign_id else None,
        "campaign_name": c.name if c else None,
        "convo": r.convo, "convo_detail": r.convo_detail, "stage": stage_of(r),
        "yes_text": r.yes_text, "yes_at": r.yes_at.isoformat() if r.yes_at else None,
        "followup_sent_at": r.followup_sent_at.isoformat() if r.followup_sent_at else None,
        "renewing_company": r.renewing_company,
        "answered_at": r.answered_at.isoformat() if r.answered_at else None,
        "reminder_sent_at": r.reminder_sent_at.isoformat() if r.reminder_sent_at else None,
        "last_text_at": r.last_text_at.isoformat() if r.last_text_at else None,
        "needs_reply": bool(r.needs_reply),
        "hs_email": r.hs_email, "send_by": r.send_by or "text",
        "email_asked_at": r.email_asked_at.isoformat() if r.email_asked_at else None,
        "email_confirmed_at": r.email_confirmed_at.isoformat() if r.email_confirmed_at else None,
    })
    if last_texts is not None:
        t = last_texts.get(r.id)
        d["last_text"] = ({"direction": t.direction, "kind": t.kind, "body": t.body,
                           "at": (t.sent_at or t.created_at).isoformat()} if t else None)
    return d


def clients(db: Session, tenant_id, *, campaign: Optional[str], stage: Optional[str], q: Optional[str],
            limit: int, offset: int) -> dict:
    base, rows_q = _client_query(db, tenant_id, campaign=campaign, stage=stage, q=q)
    total = rows_q.count()
    rows = (rows_q.order_by(func.coalesce(HsAuthRequest.last_text_at, HsAuthRequest.created_at).desc(),
                            HsAuthRequest.row_number).limit(limit).offset(offset).all())
    camps = {c.id: c for c in db.query(HsTextCampaign).filter(HsTextCampaign.id.in_({r.campaign_id for r in rows})).all()} if rows else {}
    names = service._names(db, {r.assigned_to for r in rows} | {r.started_by for r in rows})
    last = {}
    if rows:
        sub = (db.query(HsCampaignText.request_id, func.max(HsCampaignText.created_at).label("m"))
               .filter(HsCampaignText.request_id.in_([r.id for r in rows]),
                       HsCampaignText.status.notin_(("QUEUED", "CANCELLED")))
               .group_by(HsCampaignText.request_id).subquery())
        for t in db.query(HsCampaignText).join(sub, and_(HsCampaignText.request_id == sub.c.request_id,
                                                          HsCampaignText.created_at == sub.c.m)).all():
            last[t.request_id] = t
    return {
        "rows": [client_dict(r, camps, names, last_texts=last) for r in rows],
        "total": total,
        "counts": _stage_counts(db, base),
    }


def text_dict(t: HsCampaignText, names: Optional[dict] = None) -> dict:
    return {
        "sent_by_name": (names or {}).get(t.sent_by) if t.sent_by else None,
        "id": str(t.id), "direction": t.direction, "kind": t.kind, "body": t.body, "status": t.status,
        "reply_kind": t.reply_kind, "from_number": t.from_number, "error": t.error,
        "at": (t.sent_at or t.created_at).isoformat() if (t.sent_at or t.created_at) else None,
        "delivered_at": t.delivered_at.isoformat() if t.delivered_at else None,
    }


def client_detail(db: Session, tenant_id, request_id: str) -> dict:
    try:
        rid = uuid.UUID(str(request_id))
    except (ValueError, TypeError):
        raise CampaignError("Client not found", 404)
    r = db.query(HsAuthRequest).filter(HsAuthRequest.id == rid, HsAuthRequest.tenant_id == tenant_id,
                                       HsAuthRequest.campaign_id.isnot(None)).first()
    if r is None:
        raise CampaignError("Client not found", 404)
    camps = {c.id: c for c in db.query(HsTextCampaign).filter(HsTextCampaign.id == r.campaign_id).all()}
    names = service._names(db, {r.assigned_to, r.started_by})
    d = client_dict(r, camps, names)
    d["events"] = r.events or []
    texts = (db.query(HsCampaignText).filter(HsCampaignText.request_id == r.id)
             .order_by(func.coalesce(HsCampaignText.sent_at, HsCampaignText.created_at)).all())
    senders = service._names(db, {t.sent_by for t in texts})
    d["texts"] = [text_dict(t, senders) for t in texts]
    # For the message box: can we text them, and is it a normal hour for them?
    from app.sms_queue.services import queue_service as qs

    d["can_text"] = r.convo not in ("DNC", "QUEUED", "INVALID") and bool(r.phone) \
        and not qs.is_dnc(db, tenant_id, e164(r.phone))
    # Replying to someone who texted us is fine any hour; warn only when they never replied.
    replied = any(t.direction == "IN" for t in texts)
    d["texting_hours_ok"] = replied or vc.in_hours(vc.hours_settings(db, tenant_id), _now(), r.state)
    d["from_number"] = _last_from(db, r.id)
    return d


MANUAL_MAX = 480


def can_text(user: User, c: HsTextCampaign) -> bool:
    return can_manage(user) or str(c.hs_agent_id) == str(user.id)


def send_manual(db: Session, tenant_id, user: User, request_id: str, body: str) -> dict:
    """A text a PERSON typed in the client's window (answer a question, give
    instructions). Same safe sender as everything else: the number the client
    already knows, Do-Not-Call blocked, counted in the daily cap. Any hour —
    it's a one-to-one reply. Their next reply is handled by the flow as usual."""
    detail = client_detail(db, tenant_id, request_id)  # 404s for us
    r = db.query(HsAuthRequest).filter(HsAuthRequest.id == detail["id"]).first()
    c = db.query(HsTextCampaign).filter(HsTextCampaign.id == r.campaign_id).first()
    if not can_text(user, c):
        raise CampaignError("Only admins, head managers or this campaign's HealthSherpa agent can text clients.", 403)
    text = (body or "").strip()
    if not text:
        raise CampaignError("Write the message first")
    if len(text) > MANUAL_MAX:
        raise CampaignError(f"Keep it under {MANUAL_MAX} characters")
    if not detail["can_text"]:
        raise CampaignError("This client can't be texted (opted out, or never texted by this campaign).", 409)
    if vc.daily_cap() - vc.sent_today(db, tenant_id) <= 0:
        raise CampaignError("Today's texting limit is reached — it resets at midnight Eastern.", 429)
    db.add(HsCampaignText(tenant_id=tenant_id, campaign_id=c.id, request_id=r.id, phone_number=e164(r.phone),
                          direction="OUT", kind="MANUAL", body=text, status="QUEUED",
                          from_number=detail["from_number"], sent_by=user.id))
    r.needs_reply = False
    r.updated_at = _now()
    db.commit()
    tick(db, tenant_id)  # goes now unless that number just sent (then within seconds)
    return client_detail(db, tenant_id, request_id)


def unconfirmed_note(minutes: int) -> str:
    return (f"Link sent — not authorized within {minutes} min, so auto mode moved on. "
            "The link still works until HealthSherpa's 15 minutes: check this client in HealthSherpa "
            "and press “Mark authorized” if they finished.")


def mark_authorized(db: Session, tenant_id, user: User, request_id: str) -> dict:
    """A person checked HealthSherpa and the client DID authorize (late, after
    auto mode moved on). Only from Not confirmed / Expired / Needs a look."""
    detail = client_detail(db, tenant_id, request_id)
    r = db.query(HsAuthRequest).filter(HsAuthRequest.id == detail["id"]).first()
    c = db.query(HsTextCampaign).filter(HsTextCampaign.id == r.campaign_id).first()
    if not can_text(user, c):
        raise CampaignError("Only admins, head managers or this campaign's HealthSherpa agent can do that.", 403)
    if r.status not in MARK_AUTH_FROM:
        raise CampaignError("Only a client that's Not confirmed, Expired or Needs a look can be marked authorized.", 409)
    who = f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email
    service._set_status(r, "AUTHORIZED", f"Marked authorized by {who} (checked in HealthSherpa).", "marked_authorized")
    _cancel_queued(db, r, ("REMINDER",))
    db.commit()
    return client_detail(db, tenant_id, request_id)


def mark_handled(db: Session, tenant_id, user: User, request_id: str) -> dict:
    detail = client_detail(db, tenant_id, request_id)
    r = db.query(HsAuthRequest).filter(HsAuthRequest.id == detail["id"]).first()
    c = db.query(HsTextCampaign).filter(HsTextCampaign.id == r.campaign_id).first()
    if not can_text(user, c):
        raise CampaignError("Only admins, head managers or this campaign's HealthSherpa agent can do that.", 403)
    r.needs_reply = False
    service._event(r, "handled", None, "Marked as handled — no reply needed")
    db.commit()
    return client_detail(db, tenant_id, request_id)


EXPORT_COLUMNS = [
    "First name", "Last name", "Phone", "DOB", "State", "Campaign", "Stage", "Text detail",
    "Their reply", "Replied at (ET)", "Company they're renewing", "Answered at (ET)",
    "HealthSherpa status", "HealthSherpa detail", "App ID", "Link sent at (ET)", "Reminder sent at (ET)",
    "Authorized at (ET)", "Agent", "All texts",
]
EXPORT_MAX = 20_000


def export_csv(db: Session, tenant_id, *, campaign: Optional[str], stage: Optional[str], q: Optional[str]) -> str:
    """Everything the closer needs, one row per client. UTF-8 with a BOM so
    Excel opens it with the right characters."""
    _base, rows_q = _client_query(db, tenant_id, campaign=campaign, stage=stage, q=q)
    rows = rows_q.order_by(HsAuthRequest.campaign_id, HsAuthRequest.row_number).limit(EXPORT_MAX).all()
    camps = {c.id: c for c in db.query(HsTextCampaign).filter(HsTextCampaign.tenant_id == tenant_id).all()}
    names = service._names(db, {r.assigned_to for r in rows})
    labels = {k: v[0] for k, v in _stage_conditions().items()}
    texts: dict = {}
    ids = [r.id for r in rows]
    for i in range(0, len(ids), 1000):
        for t in (db.query(HsCampaignText).filter(HsCampaignText.request_id.in_(ids[i:i + 1000]),
                                                  HsCampaignText.status.notin_(("QUEUED", "CANCELLED")))
                  .order_by(func.coalesce(HsCampaignText.sent_at, HsCampaignText.created_at))):
            who = "Client" if t.direction == "IN" else {"BLAST": "Campaign", "FOLLOWUP": "Follow-up",
                                                         "REMINDER": "Reminder", "RETEXT": "Re-text", "AUTH_MAIN": "Before the link", "EMAIL_ASK": "Email check", "EMAIL_NOTE": "Check your email",
                                                         "MANUAL": "Us (typed)"}.get(t.kind, "Us")
            texts.setdefault(t.request_id, []).append(f"[{_et(t.sent_at or t.created_at)}] {who}: {t.body or ''}")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_COLUMNS)
    for r in rows:
        c = camps.get(r.campaign_id)
        st = service.STATUS_LABELS.get(r.status, r.status) if r.convo == "ANSWERED" or r.status == "AUTHORIZED" else ""
        w.writerow([
            r.first_name, r.last_name,
            f"({r.phone[:3]}) {r.phone[3:6]}-{r.phone[6:]}" if r.phone and len(r.phone) == 10 else (r.phone or ""),
            r.dob.strftime("%m/%d/%Y") if r.dob else "", r.state or "", c.name if c else "",
            labels.get(stage_of(r), ""), r.convo_detail or "",
            r.yes_text or "", _et(r.yes_at), r.renewing_company or "", _et(r.answered_at),
            st, (r.status_detail or "") if st else "", r.hs_app_id or "", _et(r.link_sent_at),
            _et(r.reminder_sent_at), _et(r.authorized_at), names.get(r.assigned_to, "") if r.assigned_to else "",
            "\n".join(texts.get(r.id, [])),
        ])
    return "﻿" + buf.getvalue()


# ---- Simulator (local testing only) ------------------------------------------------------

def sim_age(db: Session, tenant_id, request_id: str, minutes: float) -> dict:
    """Move this client's conversation clocks back by `minutes`, so the 10-min
    answer wait / 5-min reminder / 10-min link wait can be tested in seconds.
    Only while the Telnyx simulator is on — never in production."""
    if not telnyx.simulating():
        raise CampaignError("simulator is off", 404)
    r = db.query(HsAuthRequest).filter(HsAuthRequest.id == request_id, HsAuthRequest.tenant_id == tenant_id).first()
    if r is None:
        raise CampaignError("Client not found", 404)
    d = timedelta(minutes=float(minutes))
    for col in ("yes_at", "followup_sent_at", "link_sent_at", "answered_at", "last_text_at"):
        v = getattr(r, col)
        if v is not None:
            setattr(r, col, v - d)
    db.commit()
    tick(db, tenant_id)
    return {"ok": True}
