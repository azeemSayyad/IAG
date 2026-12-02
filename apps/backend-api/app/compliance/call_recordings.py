"""Call recordings attach themselves to sales (Stan, 2026-12-02).

Every portal call is already recorded into `deal_recordings`. A sale gets the
recordings of every call with its phone number, so agents upload nothing:

- Log Sale (or an admin correcting the phone)  -> `attach_to_deal`
- a recording arriving after the sale was logged (they were still on the call)
  -> `attach_new_recording`

Both rebuild a deal's list from the calls themselves, so running them twice, or
in either order, gives the same answer. Files uploaded by hand are always kept.
A sale is never blocked: no matching call = no recording on the deal.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.database import INCLUDE_TRASHED
from app.models.agent import Agent
from app.models.compliance import Deal
from app.models.sms import ManualCall, VoiceCallAttempt
from app.voice_dialer.replies import last10

logger = logging.getLogger(__name__)

# The deal sheet's phone matches no call: the agent's own call counts if it was
# still on, or had ended at most this long before Log Sale.
BACKUP_WINDOW = timedelta(minutes=10)
# Results that mean "this call could be the sale" (None = not marked yet).
BACKUP_RESULTS = (None, "SALE")

# (table, when the person and the agent were connected, whose call it was)
_CALLS = (
    (VoiceCallAttempt, VoiceCallAttempt.connected_at, VoiceCallAttempt.agent_user_id),
    (ManualCall, ManualCall.answered_at, ManualCall.user_id),
)


def _started(call) -> datetime | None:
    return call.connected_at if isinstance(call, VoiceCallAttempt) else call.answered_at


def _deals(db: Session, tenant_id):
    """Trashed sales too: a restored one must have its recordings."""
    return db.query(Deal).execution_options(**{INCLUDE_TRASHED: True}).filter(Deal.tenant_id == tenant_id)


def _deal_phone():
    """deals.customer_phone is free text, "(555) 123-4567": its last 10 digits."""
    return func.right(func.regexp_replace(Deal.customer_phone, r"\D", "", "g"), 10)


def _household(db: Session, deal: Deal) -> list[Deal]:
    """Everyone logged in the same Log Sale: one call sold them all."""
    if not deal.application_id:
        return [deal]
    return _deals(db, deal.tenant_id).filter(Deal.application_id == deal.application_id).all()


def _calls_with(db: Session, tenant_id, phones: set[str], until: datetime) -> list:
    """Connected calls with these numbers that began before the sale was logged, newest first."""
    if not phones:
        return []
    stored_as = [prefix + p for p in phones for prefix in ("+1", "1", "")]
    found = []
    for table, started, _ in _CALLS:
        found += db.query(table).filter(
            table.tenant_id == tenant_id, table.phone_number.in_(stored_as), started <= until,
        ).all()
    return sorted(found, key=_started, reverse=True)


def _backup_call(db: Session, deal: Deal) -> list:
    """The number on the deal sheet isn't one we spoke to: the call the agent was
    on, or had just finished, when they logged it. Never a call another sale
    matches by phone, or one marked as something other than a sale."""
    user_id = db.query(Agent.user_id).filter(Agent.id == deal.agent_id).scalar()
    if not user_id:
        return []
    latest = []
    for table, started, owner in _CALLS:
        call = (db.query(table)
                .filter(table.tenant_id == deal.tenant_id, owner == user_id, started <= deal.created_at)
                .order_by(started.desc()).first())
        if call is not None:
            latest.append(call)
    if not latest:
        return []
    call = max(latest, key=_started)
    if call.ended_at is None:
        # Still on. A row that never got its hang-up event isn't a live call.
        if _started(call) < deal.created_at - timedelta(hours=4):
            return []
    elif call.ended_at < deal.created_at - BACKUP_WINDOW:
        return []
    if getattr(call, "disposition", None) not in BACKUP_RESULTS:
        return []
    other = _deals(db, deal.tenant_id).filter(
        Deal.id != deal.id, Deal.created_at >= _started(call), _deal_phone() == last10(call.phone_number))
    if deal.application_id:
        other = other.filter(or_(Deal.application_id.is_(None), Deal.application_id != deal.application_id))
    return [] if other.first() else [call]


def _is_call_recording(db: Session, ids: list[str]) -> set[str]:
    out: set[str] = set()
    for table, _, _ in _CALLS:
        out |= {str(r) for (r,) in db.query(table.recording_id).filter(table.recording_id.in_(ids))} if ids else set()
    return out


def _rebuild(db: Session, deal_ids: set) -> None:
    """Set each deal's recordings. Rows are locked (in id order) and re-read, so a
    Log Sale and a recording landing together can't overwrite each other."""
    if not deal_ids:
        return
    deals = (db.query(Deal).execution_options(**{INCLUDE_TRASHED: True})
             .filter(Deal.id.in_(deal_ids)).order_by(Deal.id)
             .populate_existing().with_for_update().all())
    for deal in deals:
        phones = {p for p in (last10(d.customer_phone) for d in _household(db, deal)) if len(p) == 10}
        calls = _calls_with(db, deal.tenant_id, phones, deal.created_at) or _backup_call(db, deal)
        now_on = [str(r) for r in dict.fromkeys([deal.recording_id, *(deal.recording_ids or [])]) if r]
        from_calls = _is_call_recording(db, now_on)
        uploaded = [r for r in now_on if r not in from_calls]
        ids = list(dict.fromkeys(uploaded + [str(c.recording_id) for c in calls if c.recording_id]))
        if ids != now_on:
            deal.recording_ids = ids or None
            deal.recording_id = ids[0] if ids else None
    db.commit()


def attach_to_deal(db: Session, deal: Deal) -> None:
    """Call AFTER the deal is committed. Never raises: the sale is already saved."""
    deal_id = deal.id
    try:
        _rebuild(db, {d.id for d in _household(db, deal)})
    except Exception:
        db.rollback()
        logger.exception("deal %s: attaching call recordings failed", deal_id)


def attach_new_recording(db: Session, call) -> None:
    """Call AFTER a call's recording is committed: sales logged during or after
    that call get it. Never raises: the recording is already saved."""
    call_id = call.id
    try:
        started = _started(call)
        if started is None:
            return
        matches = [_deal_phone() == last10(call.phone_number)]
        user_id = call.agent_user_id if isinstance(call, VoiceCallAttempt) else call.user_id
        if user_id:
            until = (call.ended_at or datetime.now(timezone.utc)) + BACKUP_WINDOW
            agents = db.query(Agent.id).filter(Agent.user_id == user_id)
            matches.append(Deal.agent_id.in_(agents) & (Deal.created_at <= until))
        deals = _deals(db, call.tenant_id).filter(Deal.created_at >= started, or_(*matches)).all()
        _rebuild(db, {d.id for deal in deals for d in _household(db, deal)})
    except Exception:
        db.rollback()
        logger.exception("call %s: attaching its recording to sales failed", call_id)
