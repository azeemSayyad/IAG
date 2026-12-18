"""Agents page (Stan, 2026-12-06): every user, what they are doing right now, their
day, and where they are in the portal. Read-only — listening in is monitor.py.

Live status is always "now"; the stats follow the page's period (Eastern days, the
same periods as the Auto Dialer / Power Dialer pages: voice_dialer.service.period_bounds).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, not_, or_, true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.active_agents import active_user_clause
from app.models.agent import Agent
from app.models.cold_dialer import ColdLead
from app.models.compliance import Deal
from app.models.presence import UserPresence
from app.models.sms import (
    ManualCall,
    SmsAgentAction,
    SmsAgentBreak,
    SmsLead,
    SmsQueueAgent,
    VoiceCallAttempt,
    VoiceMonitor,
)
from app.models.user import User
from app.voice_dialer import manual, monitor
from app.voice_dialer.service import PERIODS, period_bounds

CURRENT_ROLES = ("agent", "super_admin", "dev")   # CLAUDE.md: only agent + super_admin are assigned now
ROLE_LABEL = {
    "agent": "Agent", "super_admin": "Super admin", "dev": "Developer", "lead": "Lead",
    "manager": "Manager", "head": "Head Manager", "tenant_admin": "Tenant admin", "admin": "Admin",
}
PRESENCE_FRESH = timedelta(minutes=2)   # older = "not on the portal"
WRAPUP_CAP = timedelta(minutes=30)      # a gap longer than this isn't "finishing the lead"
MODE_LABEL = {"yes": "Auto dialer", "cold": "Power Dialer", "both": "Auto + Power Dialer"}
CALL_LIMIT = 300


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def name_of(u: User) -> str:
    return f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email


def role_info(role: str | None) -> dict:
    r = (role or "").lower()
    return {"role": r, "role_label": ROLE_LABEL.get(r, r.replace("_", " ").title() or "—"),
            "legacy": r not in CURRENT_ROLES}


def bounds(period: str, date_from: str | None, date_to: str | None):
    period = period if period in PERIODS and period != "all" else "today"
    start, end = period_bounds(period, date_from, date_to)
    return period, start, end


def _users(db: Session, tenant_id, viewer_id) -> list[User]:
    return (
        db.query(User)
        # Developer accounts (role dev) are never listed here — like Settings → Users.
        .filter(User.tenant_id == tenant_id, active_user_clause(), User.id != viewer_id,
                func.coalesce(User.role, "") != "dev")
        .order_by(func.lower(func.coalesce(User.first_name, User.email)), func.lower(func.coalesce(User.last_name, "")))
        .all()
    )


# ---- Presence (apps/frontendall/presence.js) -----------------------------------------

def beat(db: Session, user: User, page: str | None, title: str | None, visible: bool) -> None:
    """Remember the page this user has open. A tab in the background doesn't
    overwrite a page seen in a visible tab within the freshness window."""
    now = _now()
    page = (page or "")[:300] or None
    title = (title or "")[:200] or None
    row = db.get(UserPresence, user.id)
    if row is None:
        db.execute(pg_insert(UserPresence).values(
            user_id=user.id, tenant_id=user.tenant_id, page=page, title=title, visible=visible, seen_at=now,
        ).on_conflict_do_nothing())
        db.commit()
        return
    if not visible and row.visible and row.page != page and row.seen_at > now - PRESENCE_FRESH:
        return   # another tab is the one in front
    row.page, row.title, row.visible, row.seen_at = page, title, visible, now
    db.commit()


def _presence(db: Session, ids: list) -> dict:
    now = _now()
    out = {}
    for p in db.query(UserPresence).filter(UserPresence.user_id.in_(ids)).all() if ids else []:
        out[p.user_id] = {
            "page": p.page, "title": p.title, "visible": p.visible, "seen_at": _iso(p.seen_at),
            "on_portal": p.seen_at > now - PRESENCE_FRESH,
        }
    return out


# ---- Live status (always "now") ---------------------------------------------------------

def _client_names(db: Session, attempts) -> tuple[dict, dict]:
    lead_ids = {a.sms_lead_id for a in attempts if a.sms_lead_id}
    cold_ids = {a.cold_lead_id for a in attempts if a.cold_lead_id}
    leads = dict(db.query(SmsLead.id, SmsLead.customer_name).filter(SmsLead.id.in_(lead_ids)).all()) if lead_ids else {}
    cold = {
        c.id: f"{c.first_name or ''} {c.last_name or ''}".strip() or None
        for c in db.query(ColdLead).filter(ColdLead.id.in_(cold_ids)).all()
    } if cold_ids else {}
    return leads, cold


def call_kind(att: VoiceCallAttempt) -> str:
    if att.direction == "inbound":
        return "inbound"
    return "power" if att.cold_lead_id else "auto"


KIND_LABEL = {"auto": "Auto dialer", "power": "Power Dialer", "inbound": "Inbound call", "manual": "Dialed by hand"}


def live_states(db: Session, tenant_id, users: list[User]) -> dict:
    """user id -> what they are doing right now.

    state: offline | waiting | break | on_call | dialing | finishing | working | listening
    The on-a-call / finishing split is the Power Dialer's own (cold_dialer.engine.agent_capacity):
    a CONNECTED call = on a call; a lead still held (current_lead_id) or status ON_CALL with no
    live call = hung up, choosing the disposition. An agent on SMS leads (no dialer) holding a
    lead is working a pool lead instead."""
    ids = [u.id for u in users]
    if not ids:
        return {}
    now = _now()
    agents = {a.user_id: a for a in db.query(SmsQueueAgent).filter(
        SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.user_id.in_(ids)).all()}
    calls: dict = {}
    for att in (db.query(VoiceCallAttempt)
                .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.status == "CONNECTED",
                        VoiceCallAttempt.agent_user_id.in_(ids))
                .order_by(VoiceCallAttempt.connected_at.asc()).all()):
        calls[att.agent_user_id] = att   # newest wins
    leads, cold = _client_names(db, list(calls.values()))
    manual_calls = {}
    for c in (db.query(ManualCall).filter(ManualCall.tenant_id == tenant_id, ManualCall.user_id.in_(ids),
                                          manual.live_clause(now))
              .order_by(ManualCall.created_at.asc()).all()):
        manual_calls[c.user_id] = c
    breaks = {b.user_id: b for b in db.query(SmsAgentBreak).filter(
        SmsAgentBreak.tenant_id == tenant_id, SmsAgentBreak.user_id.in_(ids), SmsAgentBreak.ended_at.is_(None)).all()}
    listening = {m.user_id: m for m in db.query(VoiceMonitor).filter(
        VoiceMonitor.tenant_id == tenant_id, VoiceMonitor.user_id.in_(ids), monitor.live_clause(now)).all()}
    held_ids = {a.current_lead_id for a in agents.values() if a.current_lead_id}
    held = {l.id: l for l in db.query(SmsLead).filter(SmsLead.id.in_(held_ids)).all()} if held_ids else {}
    names = {u.id: name_of(u) for u in users}

    out = {}
    for u in users:
        a = agents.get(u.id)
        line = bool(a and a.voice_leg_uuid)
        mode = (a.voice_mode if a else None) or "yes"
        base = {"line_open": line, "dialer": bool(a and a.voice_ready),
                "dialer_mode": MODE_LABEL.get(mode, mode) if a and a.voice_ready else None,
                "last_active_at": _iso(a.last_active_at) if a else None}
        att, mc = calls.get(u.id), manual_calls.get(u.id)
        if att is not None:
            kind = call_kind(att)
            since = att.connected_at or att.answered_at or att.created_at
            who = leads.get(att.sms_lead_id) or cold.get(att.cold_lead_id)
            out[u.id] = {**base, "state": "on_call", "label": "On a call", "since": _iso(since),
                         "call": {"attempt_id": str(att.id), "kind": kind, "kind_label": KIND_LABEL[kind],
                                  "client": who, "phone": att.phone_number}}
            continue
        if mc is not None:
            talking = mc.answered_at is not None
            out[u.id] = {**base, "state": "on_call" if talking else "dialing",
                         "label": "On a call" if talking else "Dialing", "since": _iso(mc.answered_at or mc.created_at),
                         "call": {"manual_call_id": str(mc.id), "kind": "manual", "kind_label": KIND_LABEL["manual"],
                                  "client": None, "phone": mc.phone_number}}
            continue
        m = listening.get(u.id)
        if m is not None:
            target = m.agent_user_id
            if target is None and m.attempt_id:
                target = db.query(VoiceCallAttempt.agent_user_id).filter(VoiceCallAttempt.id == m.attempt_id).scalar()
            out[u.id] = {**base, "state": "listening", "label": "Listening in", "since": _iso(m.created_at),
                         "listening_to": names.get(target) or "an agent"}
            continue
        if a is None or a.status in ("OFFLINE", "NOT_WORKING"):
            out[u.id] = {**base, "state": "offline", "label": "Offline", "since": None}
            continue
        # Only AWAY is a break: an open break row on an agent who is working again is a
        # leftover (the dialer never gives an AWAY agent a call) — Stan, 2026-12-09.
        b = breaks.get(u.id) if a.status == "AWAY" else None
        if a.status == "AWAY":
            out[u.id] = {**base, "state": "break", "label": "On break" if b else "Away",
                         "since": _iso(b.started_at if b else a.updated_at),
                         "reason": b.reason if b else None}
            continue
        if a.current_lead_id or a.status == "ON_CALL":
            lead = held.get(a.current_lead_id)
            client = lead.customer_name if lead else None
            if a.voice_ready:
                ended = (db.query(func.max(VoiceCallAttempt.ended_at))
                         .filter(VoiceCallAttempt.agent_user_id == u.id, VoiceCallAttempt.connected_at.isnot(None))
                         .scalar())
                out[u.id] = {**base, "state": "finishing", "label": "Finishing a lead",
                             "since": _iso(ended or (lead.accepted_at if lead else None)), "client": client}
            else:
                out[u.id] = {**base, "state": "working", "label": "Working a pool lead",
                             "since": _iso(lead.accepted_at if lead else None), "client": client}
            continue
        label = (f"Waiting for calls · {base['dialer_mode']}" if a.voice_ready else "Waiting for a lead")
        out[u.id] = {**base, "state": "waiting", "label": label, "since": None}
    return out


# ---- Stats for a period -----------------------------------------------------------------

def _between(col, start, end):
    conds = []
    if start is not None:
        conds.append(col >= start)
    if end is not None:
        conds.append(col < end)
    return and_(*conds) if conds else true()


def _talk_expr():
    return func.extract("epoch", VoiceCallAttempt.ended_at - VoiceCallAttempt.connected_at)


# "Talked" = a real conversation (Stan, 2026-12-06: 760 "talked" counted every call put
# through, voicemails included). A call that reached the agent is one of:
#   voicemail     - the detector hung it up after it reached them, or they marked it Voicemail
#   conversation  - not a voicemail, CONVERSATION_SECONDS or longer
#   short         - not a voicemail, shorter (hung up on the hello, wrong person...)
CONVERSATION_SECONDS = 30


def stats(db: Session, tenant_id, ids: list, start, end) -> dict:
    """user id -> numbers for the period."""
    now = _now()
    out = {i: {"calls": 0, "talked": 0, "voicemails": 0, "short_calls": 0, "talk_seconds": 0,
               "dialer_calls": 0, "manual_calls": 0,
               "deals": 0, "marked_sale": 0, "appointments": 0, "break_seconds": 0, "breaks": 0,
               "finishing_seconds": 0, "leads_worked": 0} for i in ids}
    if not ids:
        return out

    reached = VoiceCallAttempt.connected_at.isnot(None)
    # coalesce: a NULL disposition would make the NOT below NULL and drop real calls
    vm = or_(VoiceCallAttempt.status == "MACHINE", func.coalesce(VoiceCallAttempt.disposition, "") == "VOICEMAIL")
    secs = func.extract("epoch", func.coalesce(VoiceCallAttempt.ended_at, func.now()) - VoiceCallAttempt.connected_at)
    real = and_(reached, not_(vm))
    for uid, n, talked, vms, short, talk in (
        db.query(VoiceCallAttempt.agent_user_id, func.count(VoiceCallAttempt.id),
                 func.count(VoiceCallAttempt.id).filter(real, secs >= CONVERSATION_SECONDS),
                 func.count(VoiceCallAttempt.id).filter(reached, vm),
                 func.count(VoiceCallAttempt.id).filter(real, secs < CONVERSATION_SECONDS),
                 func.coalesce(func.sum(secs).filter(real), 0))
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.agent_user_id.in_(ids),
                _between(VoiceCallAttempt.created_at, start, end))
        .group_by(VoiceCallAttempt.agent_user_id).all()
    ):
        o = out[uid]
        o["dialer_calls"] += n
        o["calls"] += n
        o["talked"] += talked
        o["voicemails"] += vms
        o["short_calls"] += short
        o["talk_seconds"] += int(talk or 0)

    answered = ManualCall.answered_at.isnot(None)
    long_enough = func.coalesce(ManualCall.duration_seconds, 0) >= CONVERSATION_SECONDS
    for uid, n, talked, short, talk in (
        db.query(ManualCall.user_id, func.count(ManualCall.id),
                 func.count(ManualCall.id).filter(answered, long_enough),
                 func.count(ManualCall.id).filter(answered, not_(long_enough)),
                 func.coalesce(func.sum(func.coalesce(ManualCall.duration_seconds, 0)).filter(
                     ManualCall.answered_at.isnot(None)), 0))
        .filter(ManualCall.tenant_id == tenant_id, ManualCall.user_id.in_(ids),
                _between(ManualCall.created_at, start, end))
        .group_by(ManualCall.user_id).all()
    ):
        o = out[uid]
        o["manual_calls"] += n
        o["calls"] += n
        o["talked"] += talked
        o["short_calls"] += short
        o["talk_seconds"] += int(talk or 0)

    # Sales logged (one per application: a household is one sale), not in Trash.
    for uid, n in (
        db.query(Agent.user_id, func.count(func.distinct(func.coalesce(Deal.application_id, Deal.id))))
        .join(Deal, Deal.agent_id == Agent.id)
        .filter(Deal.tenant_id == tenant_id, Agent.user_id.in_(ids), Deal.trashed_at.is_(None),
                _between(Deal.created_at, start, end))
        .group_by(Agent.user_id).all()
    ):
        out[uid]["deals"] = n

    for uid, disp, n in (
        db.query(SmsLead.assigned_agent_id, SmsLead.disposition, func.count(SmsLead.id))
        .filter(SmsLead.tenant_id == tenant_id, SmsLead.assigned_agent_id.in_(ids),
                SmsLead.disposition.in_(("SALE", "APPOINTMENT_SET")),
                _between(SmsLead.dispositioned_at, start, end))
        .group_by(SmsLead.assigned_agent_id, SmsLead.disposition).all()
    ):
        out[uid]["marked_sale" if disp == "SALE" else "appointments"] += n

    for uid, n in (
        db.query(SmsAgentAction.user_id, func.count(func.distinct(SmsAgentAction.sms_lead_id)))
        .filter(SmsAgentAction.tenant_id == tenant_id, SmsAgentAction.user_id.in_(ids),
                SmsAgentAction.action == "KEEP", _between(SmsAgentAction.created_at, start, end))
        .group_by(SmsAgentAction.user_id).all()
    ):
        out[uid]["leads_worked"] = n

    for b in _breaks_q(db, tenant_id, ids, start, end).all():
        secs = _overlap(b.started_at, _break_end(b, now), start, end or now)
        out[b.user_id]["break_seconds"] += secs
        out[b.user_id]["breaks"] += 1

    # Finishing time: hung up -> disposition saved, per dialer call (approximate: the
    # lead's latest disposition, gaps over WRAPUP_CAP ignored).
    gap = func.extract("epoch", SmsLead.dispositioned_at - VoiceCallAttempt.ended_at)
    for uid, secs in (
        db.query(VoiceCallAttempt.agent_user_id, func.coalesce(func.sum(gap), 0))
        .join(SmsLead, SmsLead.id == VoiceCallAttempt.sms_lead_id)
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.agent_user_id.in_(ids),
                VoiceCallAttempt.connected_at.isnot(None), VoiceCallAttempt.ended_at.isnot(None),
                SmsLead.dispositioned_at >= VoiceCallAttempt.ended_at,
                SmsLead.dispositioned_at < VoiceCallAttempt.ended_at + WRAPUP_CAP,
                _between(VoiceCallAttempt.created_at, start, end))
        .group_by(VoiceCallAttempt.agent_user_id).all()
    ):
        out[uid]["finishing_seconds"] = int(secs or 0)
    return out


# A break counts for at most this long (Stan, 2026-12-06: a break started and never
# ended — or ended days later — showed 156 h of breaks in a week).
BREAK_CAP = timedelta(hours=2)


def _break_end(b, now: datetime) -> datetime:
    """When a break stops counting: its end (now if still open), at most BREAK_CAP in."""
    return min(b.ended_at or now, b.started_at + BREAK_CAP)


def _breaks_q(db: Session, tenant_id, ids, start, end):
    q = db.query(SmsAgentBreak).filter(SmsAgentBreak.tenant_id == tenant_id, SmsAgentBreak.user_id.in_(ids))
    if end is not None:
        q = q.filter(SmsAgentBreak.started_at < end)
    if start is not None:
        q = q.filter((SmsAgentBreak.ended_at.is_(None)) | (SmsAgentBreak.ended_at > start))
    return q


def _overlap(a: datetime, b: datetime, start, end) -> int:
    lo = max(a, start) if start is not None else a
    hi = min(b, end)
    return max(0, int((hi - lo).total_seconds()))


# ---- Page data ----------------------------------------------------------------------------

def _period_dict(period, start, end) -> dict:
    return {"key": period, "from": _iso(start), "to": _iso(end)}


def listing(db: Session, tenant_id, viewer, period="today", date_from=None, date_to=None) -> dict:
    period, start, end = bounds(period, date_from, date_to)
    users = _users(db, tenant_id, viewer.id)
    ids = [u.id for u in users]
    live = live_states(db, tenant_id, users)
    pres = _presence(db, ids)
    st = stats(db, tenant_id, ids, start, end)
    from app.voice_dialer import carrier, signout

    extra = signout.pending_map(db, tenant_id, ids)
    plain = {"logout_pending_at": None, "work": signout.work_dict(None), "can_transfer": False}

    return {
        "period": _period_dict(period, start, end),
        "listen_available": carrier.available(),
        "simulated": carrier.simulating(),
        "agents": [
            {"user_id": str(u.id), "name": name_of(u), "email": u.email, **role_info(u.role),
             "live": live.get(u.id), "presence": pres.get(u.id), "stats": st.get(u.id),
             **extra.get(u.id, plain)}
            for u in users
        ],
    }


def target_user(db: Session, tenant_id, user_id) -> User | None:
    """An active user of this tenant (the page's rows), or None."""
    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        return None
    return db.query(User).filter(User.id == uid, User.tenant_id == tenant_id, active_user_clause()).first()


def detail(db: Session, tenant_id, viewer, user_id, period="today", date_from=None, date_to=None) -> dict | None:
    u = target_user(db, tenant_id, user_id)
    if u is None or str(u.id) == str(viewer.id):
        return None
    period, start, end = bounds(period, date_from, date_to)
    now = _now()

    attempts = (
        db.query(VoiceCallAttempt)
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.agent_user_id == u.id,
                _between(VoiceCallAttempt.created_at, start, end))
        .order_by(VoiceCallAttempt.created_at.desc()).limit(CALL_LIMIT).all()
    )
    leads, cold = _client_names(db, attempts)
    calls = []
    for a in attempts:
        talk = None
        if a.connected_at:
            talk = int(((a.ended_at or now) - a.connected_at).total_seconds())
        kind = call_kind(a)
        calls.append({
            "id": str(a.id), "source": "dialer", "kind": kind, "kind_label": KIND_LABEL[kind],
            "at": _iso(a.connected_at or a.created_at), "client": leads.get(a.sms_lead_id) or cold.get(a.cold_lead_id),
            "phone": a.phone_number, "status": a.status, "result": a.disposition, "talk_seconds": talk,
            "recording": "stored" if a.recording_id else None, "live": a.status == "CONNECTED",
        })
    for c in (db.query(ManualCall)
              .filter(ManualCall.tenant_id == tenant_id, ManualCall.user_id == u.id,
                      _between(ManualCall.created_at, start, end))
              .order_by(ManualCall.created_at.desc()).limit(CALL_LIMIT).all()):
        d = manual.call_dict(c, with_recording=True)
        calls.append({
            "id": str(c.id), "source": "manual", "kind": "manual", "kind_label": KIND_LABEL["manual"],
            "at": _iso(c.created_at), "client": None, "phone": c.phone_number, "status": c.status, "result": None,
            "talk_seconds": c.duration_seconds if c.answered_at else None,
            "recording": d.get("recording"), "live": c.status in manual.IN_FLIGHT and c.ended_at is None,
        })
    calls.sort(key=lambda x: x["at"] or "", reverse=True)

    breaks = [
        {"reason": b.reason, "started_at": _iso(b.started_at), "ended_at": _iso(b.ended_at),
         "seconds": int((_break_end(b, now) - b.started_at).total_seconds()),
         # longer than BREAK_CAP: never ended ("left open") or ended much later — counted as BREAK_CAP
         "capped": (b.ended_at or now) - b.started_at > BREAK_CAP}
        for b in _breaks_q(db, tenant_id, [u.id], start, end).order_by(SmsAgentBreak.started_at.desc()).all()
    ]
    from app.voice_dialer import carrier, signout

    extra = signout.pending_map(db, tenant_id, [u.id]).get(u.id) or {
        "logout_pending_at": None, "work": signout.work_dict(None), "can_transfer": False}
    return {
        "period": _period_dict(period, start, end),
        "listen_available": carrier.available(),
        "agent": {"user_id": str(u.id), "name": name_of(u), "email": u.email, **role_info(u.role), **extra,
                  "live": live_states(db, tenant_id, [u]).get(u.id), "presence": _presence(db, [u.id]).get(u.id),
                  "stats": stats(db, tenant_id, [u.id], start, end)[u.id]},
        "calls": calls[:CALL_LIMIT],
        "breaks": breaks,
    }
