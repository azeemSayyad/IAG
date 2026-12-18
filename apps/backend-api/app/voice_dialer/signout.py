"""Admin Log out + which systems an agent may use (Stan, 2026-12-10; migration 097).

Log out (Agents page, every row, always there; also the Auto Dialer's agents box):
- not on a call -> signed out of the WHOLE portal at once: taken offline (no pool
  leads, no calls, phone line closed, open break ended) and every sign-in they hold
  refused (users.signed_out_at, core.security.signed_out), so they sign in again.
- on a call -> nothing happens to the call (Stan: "we already have a hang up
  button"). The log out waits (sms_queue_agents.logout_pending_*) until the call is
  over AND its result is saved, then runs. `sweep` runs on every dialer tick, and
  saving a result ticks the dialer, so it fires within seconds.
  "Busy" = a live dialer call, a live call dialed by hand, or a lead still held
  (finishing a lead / working a pool lead) — the same states the Agents page shows.
- Force log out (Stan, 2026-12-15: "even if they're on a call") -> their live call(s)
  are hung up (dialer: `service.admin_hangup`, Dial drawer: `manual.end`) and they are
  signed out at once; a lead they held goes back to the pool (`qs.leave`), no result.

Leads / Dialer (sms_queue_agents.work_allowed): both (default) | sms | dialer, just
for today (until the next Eastern midnight) or until changed. Enforced on the
server: Join (pool) refused for Dialer-only, the Dialer switch refused for
Leads-only, and an agent idle in a system just turned off is taken offline so
Lead Manager asks again with the one card they have.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models.sms import SmsQueueAgent, VoiceCallAttempt
from app.models.user import User
from app.sms_queue.services import queue_service as qs

logger = logging.getLogger(__name__)

MESSAGE_MAX = 300
EASTERN = ZoneInfo("America/New_York")
WORK_LABEL = {"both": "Leads + Dialer", "sms": "Leads only", "dialer": "Dialer only"}


class SignoutError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _name(u: User | None) -> str:
    if u is None:
        return "An admin"
    return f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email


def _clean(text: str | None) -> str | None:
    return re.sub(r"\s+", " ", (text or "")).strip()[:MESSAGE_MAX] or None


def _target(db: Session, tenant_id, user_id) -> User:
    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        raise SignoutError("Not found", 404)
    u = db.query(User).filter(User.id == uid, User.tenant_id == tenant_id, User.deleted_at.is_(None)).first()
    if u is None:
        raise SignoutError("Not found", 404)
    return u


def busy(db: Session, tenant_id, user_id) -> str | None:
    """Why this person can't be logged out yet, or None: on a call, or the call is
    over but the result isn't saved (a lead still held)."""
    from app.voice_dialer import manual

    on_call = (
        db.query(VoiceCallAttempt.id)
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.agent_user_id == user_id,
                VoiceCallAttempt.status == "CONNECTED")
        .first()
    )
    if on_call is not None or manual.live_call(db, user_id) is not None:
        return "on_call"
    a = (db.query(SmsQueueAgent)
         .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.user_id == user_id).first())
    if a is not None and a.status not in ("OFFLINE", "NOT_WORKING") and (a.current_lead_id or a.status == "ON_CALL"):
        return "finishing"
    return None


def _evt(to, id_, event, data):
    return {"to": to, "id": str(id_) if id_ else None, "event": event, "data": data}


def _sign_out_now(db: Session, tenant_id, u: User, by: str, note: str | None) -> list[dict]:
    """Offline everywhere + every sign-in refused. Commits."""
    from app.voice_dialer import service

    _out, events = qs.leave(db, str(tenant_id), str(u.id))   # OFFLINE, voice off, offers back, break closed
    a = qs._get_or_create_agent(db, str(tenant_id), str(u.id))
    a.logout_pending_at = None
    a.logout_pending_by = None
    a.logout_message = None
    u.signed_out_at = _now()
    db.commit()
    try:
        events += service.drop_line(db, tenant_id, str(u.id))
        db.commit()
    except Exception as exc:   # the line may already be gone; the sign-out stands
        db.rollback()
        logger.warning("admin sign-out: closing %s's line failed: %s", u.id, exc)
    try:
        from app.notifications.service import create_notification

        create_notification(db, tenant_id, u.id, type="system",
                            title=re.sub(r"[<>&]", "", f"{by} logged you out of the portal")[:200],
                            body=re.sub(r"[<>&]", "", note or "Sign in again to keep working."),
                            link="/sms/#/queue", resource_type="sms_queue_agent", commit=True)
    except Exception as exc:
        db.rollback()
        logger.warning("admin sign-out: notification failed: %s", exc)
    data = {"by": by, "message": note}
    # The agent room reaches every tab of theirs (CLAUDE.md: "user" reaches one socket).
    events.append(_evt("agent", u.id, "auth:signed_out", data))
    events.append(_evt("agent", u.id, "voice:logged_out", {**data, "signed_out": True}))
    events.append(_evt("user", u.id, "voice:line", {"ready": False}))
    events.append(_evt("tenant", tenant_id, "sms:queue_updated", {"reason": "agent_signed_out"}))
    return events


def _hang_up_calls(db: Session, tenant_id, user_id) -> tuple[int, list[dict]]:
    """Force log out: end every live call of theirs (dialer + Dial drawer)."""
    from app.voice_dialer import manual, service

    events: list[dict] = []
    n = 0
    live = (db.query(VoiceCallAttempt)
            .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.agent_user_id == user_id,
                    VoiceCallAttempt.status.in_(service.ADMIN_HANGUP_STATUSES))
            .all())
    for att in live:
        try:
            _out, ev = service.admin_hangup(db, tenant_id, str(att.id))
            events += ev
            n += 1
        except Exception as exc:   # already ended / carrier trouble: the sign-out still goes on
            db.rollback()
            logger.warning("force log out: hanging up %s failed: %s", att.id, exc)
    mc = manual.live_call(db, user_id)
    if mc is not None:
        try:
            events += manual.end(db, mc)
            db.commit()
            n += 1
        except Exception as exc:
            db.rollback()
            logger.warning("force log out: ending manual call %s failed: %s", mc.id, exc)
    return n, events


def request_logout(db: Session, tenant_id, admin: User, user_id, message: str | None = None,
                   force: bool = False) -> tuple[dict, list[dict]]:
    """The admin's Log out. Not busy -> signed out now. Busy -> waits for the call
    to end and its result to be saved (never cuts a call) — unless `force`: the
    call is hung up and they are signed out now."""
    u = _target(db, tenant_id, user_id)
    if str(u.id) == str(admin.id):
        raise SignoutError("Use your own Log out to sign yourself out")
    note = _clean(message)
    name = _name(u)
    why = busy(db, tenant_id, u.id)
    if why and force:
        cut, events = _hang_up_calls(db, tenant_id, u.id)
        events += _sign_out_now(db, tenant_id, u, _name(admin), note)
        msg = f"{name} is logged out" + (" and their call was hung up." if cut else ".")
        return {"ok": True, "pending": False, "forced": True, "name": name, "message": msg}, events
    if why:
        a = qs._get_or_create_agent(db, str(tenant_id), str(u.id))
        a.logout_pending_at = _now()
        a.logout_pending_by = admin.id
        a.logout_message = note
        db.commit()
        return ({"ok": True, "pending": True, "name": name,
                 "message": f"{name} will be logged out when this call is over and its result is saved."},
                [_evt("tenant", tenant_id, "sms:queue_updated", {"reason": "logout_pending"})])
    events = _sign_out_now(db, tenant_id, u, _name(admin), note)
    return {"ok": True, "pending": False, "name": name, "message": f"{name} is logged out."}, events


def cancel_logout(db: Session, tenant_id, user_id) -> dict:
    u = _target(db, tenant_id, user_id)
    a = (db.query(SmsQueueAgent)
         .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.user_id == u.id).first())
    if a is not None:
        a.logout_pending_at = None
        a.logout_pending_by = None
        a.logout_message = None
        db.commit()
    return {"ok": True}


def _end_of_today() -> datetime:
    """The next midnight, Eastern (the portal's day)."""
    day = _now().astimezone(EASTERN).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=EASTERN).astimezone(timezone.utc)


def set_work_allowed(db: Session, tenant_id, admin: User, user_id, allowed: str,
                     today_only: bool = False) -> tuple[dict, list[dict]]:
    """Admin sets Leads + Dialer / Leads only / Dialer only, just for today or
    until changed. An agent idle in the system just turned off is taken offline
    (the sweep does it — never mid-lead or mid-call)."""
    if allowed not in qs.WORK_ALLOWED:
        raise SignoutError("Choose both, sms or dialer")
    u = _target(db, tenant_id, user_id)
    a = qs._get_or_create_agent(db, str(tenant_id), str(u.id))
    a.work_allowed = allowed
    a.work_allowed_until = _end_of_today() if (today_only and allowed != "both") else None
    a.work_allowed_set_by = admin.id
    a.work_allowed_set_at = _now()
    db.commit()
    events = [_evt("agent", u.id, "work:allowed", work_dict(a))]
    events += _enforce(db, tenant_id, [a])
    return work_dict(a), events


def work_dict(a: SmsQueueAgent | None, setter: str | None = None) -> dict:
    w = qs.allowed_work(a)
    return {
        "allowed": w,
        "label": WORK_LABEL[w],
        "until": a.work_allowed_until.isoformat() if a is not None and a.work_allowed_until and w != "both" else None,
        "set_by": setter,
        "set_at": a.work_allowed_set_at.isoformat() if a is not None and a.work_allowed_set_at else None,
    }


def _enforce(db: Session, tenant_id, agents: list[SmsQueueAgent]) -> list[dict]:
    """Agents idle (online, nothing held, no call) in a system an admin turned
    off -> offline, so Lead Manager asks again with the card they may use."""
    from app.voice_dialer import service

    events: list[dict] = []
    for a in agents:
        if a.status in ("OFFLINE", "NOT_WORKING"):
            continue
        w = qs.allowed_work(a)
        wrong = (w == "sms" and a.voice_ready) or (w == "dialer" and not a.voice_ready)
        if not wrong or busy(db, tenant_id, a.user_id):
            continue
        _out, ev = qs.leave(db, str(tenant_id), str(a.user_id))
        events += ev
        try:
            events += service.drop_line(db, tenant_id, str(a.user_id))
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("work allowed: closing %s's line failed: %s", a.user_id, exc)
        events.append(_evt("agent", a.user_id, "work:allowed", work_dict(a)))
        events.append(_evt("user", a.user_id, "voice:line", {"ready": False}))
    return events


def sweep(db: Session, tenant_id) -> list[dict]:
    """Every dialer tick: run waiting log outs whose call is over and result saved;
    take agents idle in a turned-off system offline; a "just today" choice that is
    over goes back to both."""
    events: list[dict] = []
    now = _now()
    expired = (db.query(SmsQueueAgent)
               .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.work_allowed != "both",
                       SmsQueueAgent.work_allowed_until.isnot(None), SmsQueueAgent.work_allowed_until <= now)
               .all())
    for a in expired:
        a.work_allowed = "both"
        a.work_allowed_until = None
        events.append(_evt("agent", a.user_id, "work:allowed", work_dict(a)))
    if expired:
        db.commit()

    restricted = (db.query(SmsQueueAgent)
                  .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.work_allowed != "both",
                          SmsQueueAgent.status.notin_(("OFFLINE", "NOT_WORKING")))
                  .all())
    events += _enforce(db, tenant_id, restricted)

    pending = (db.query(SmsQueueAgent)
               .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.logout_pending_at.isnot(None))
               .all())
    for a in pending:
        if busy(db, tenant_id, a.user_id):
            continue
        u = db.query(User).filter(User.id == a.user_id).first()
        if u is None:
            a.logout_pending_at = None
            db.commit()
            continue
        by = _name(db.query(User).filter(User.id == a.logout_pending_by).first() if a.logout_pending_by else None)
        events += _sign_out_now(db, tenant_id, u, by, a.logout_message)
    return events


def pending_map(db: Session, tenant_id, ids: list) -> dict:
    """user id -> {"logout_pending_at", "work": {...}} for the Agents page."""
    if not ids:
        return {}
    rows = (db.query(SmsQueueAgent)
            .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.user_id.in_(ids)).all())
    setters = {r.work_allowed_set_by for r in rows if r.work_allowed_set_by}
    names = {u.id: _name(u) for u in db.query(User).filter(User.id.in_(setters)).all()} if setters else {}
    out = {}
    for r in rows:
        out[r.user_id] = {
            "logout_pending_at": r.logout_pending_at.isoformat() if r.logout_pending_at else None,
            "work": work_dict(r, names.get(r.work_allowed_set_by)),
            "can_transfer": bool(r.can_transfer),
        }
    return out
