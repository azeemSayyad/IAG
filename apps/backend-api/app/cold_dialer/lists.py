"""Cold calling — upload a CSV, list the lists, pause / resume / remove, the
recycle queue, and the page's overview numbers.

A row is skipped when: no usable US phone, the number is on Do-Not-Call, it is
already on another live cold list (one person, one dialing plan), or it looks like
a Medicare lead (CMS bans cold calling for Medicare Advantage / Part D).

A list dials only while its national Do-Not-Call check is at most 31 days old
(FTC rule): the manager enters the date it was checked, on upload or later.
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.cold_dialer import engine, schedule
from app.compliance.sold import sold_numbers
from app.models.cold_dialer import ColdLead, ColdList
from app.models.sms import SmsDoNotCall, SmsLead, VoiceCallAttempt
from app.sms_queue.services import pool_ingest
from app.voice_dialer import replies, rules

MAX_ROWS = 20000
LIVE = ("READY", "DIALING", "CALLBACK")
MEDICARE = re.compile(r"\b(medicare|mapd|medigap|part\s*d)\b", re.I)
NOT_SET = {"", "no", "n", "false", "0", "none", "n/a", "na", "-", "not eligible"}


def is_medicare(row: dict) -> bool:
    """A Medicare lead: any cell says Medicare / MAPD / Medigap / Part D, or a
    Medicare column (e.g. "Medicare ID", "Medicare eligible") has a real value."""
    for h, raw in row.items():
        v = pool_ingest._clean_value(raw)
        if h and MEDICARE.search(str(h)) and v.lower() not in NOT_SET:
            return True
        if v and MEDICARE.search(v):
            return True
    return False


def parse_day(value) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise ValueError("DNC check date must look like 2026-11-24.")


def _check_dnc_day(day: date | None) -> date | None:
    if day is None:
        return None
    today = engine.today_et()
    if day > today:
        raise ValueError("The DNC check date can't be in the future.")
    if not schedule.dnc_fresh(day, today):
        raise ValueError(f"That DNC check is over {schedule.DNC_SCRUB_DAYS} days old — check the list again first.")
    return day


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d) -> str | None:
    return d.isoformat() if d else None


# ---- upload ----------------------------------------------------------------------------

def clean_agent_ids(db: Session, tenant_id: str, ids) -> list[str] | None:
    """Users of this tenant from `ids` (any order, duplicates dropped). Empty /
    None = every Power Dialer agent (returned as None)."""
    from app.models.user import User

    want = []
    for x in ids or []:
        try:
            u = str(uuid.UUID(str(x)))
        except ValueError:
            raise ValueError("Unknown agent.")
        if u not in want:
            want.append(u)
    if not want:
        return None
    found = {str(u) for (u,) in db.query(User.id).filter(User.tenant_id == tenant_id, User.id.in_(want)).all()}
    if len(found) != len(want):
        raise ValueError("Unknown agent.")
    return want


def set_agents(db: Session, tenant_id: str, list_id: str, ids) -> dict:
    """Who takes this list's calls (Stan, 2026-11-30). Applies at once: the next
    dial and the next answered call follow it."""
    lst = _get(db, tenant_id, list_id)
    lst.agent_ids = clean_agent_ids(db, tenant_id, ids)
    db.commit()
    return list_dict(db, lst)


def _agent_names(db: Session, ids: set[str]) -> dict[str, str]:
    from app.models.user import User

    if not ids:
        return {}
    return {str(u.id): (f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email)
            for u in db.query(User).filter(User.id.in_(list(ids))).all()}


def upload(db: Session, tenant_id: str, content: str, name: str, user_id: str | None,
           dnc_checked_on: date | str | None = None, agent_ids=None, medicare_ok: bool = False) -> dict:
    checked = _check_dnc_day(parse_day(dnc_checked_on))
    agents = clean_agent_ids(db, tenant_id, agent_ids)
    headers, rows = pool_ingest.parse_csv(content)
    if not headers:
        raise ValueError("The file has no header row.")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"Up to {MAX_ROWS:,} rows per upload.")
    mapping = pool_ingest.map_headers(headers)
    core, extra = mapping["core"], mapping["extra"]
    if "phone" not in core:
        raise ValueError("No phone column found — the file needs a Phone / Mobile / Cell column.")

    dnc = {d for (d,) in db.query(SmsDoNotCall.phone_number).filter(SmsDoNotCall.tenant_id == tenant_id).all()}
    dnc_last10 = {replies.last10(d) for d in dnc}
    live = {
        p for (p,) in db.query(ColdLead.phone_number)
        .join(ColdList, ColdList.id == ColdLead.list_id)
        .filter(ColdLead.tenant_id == tenant_id, ColdLead.status.in_(LIVE + ("RECYCLED",)),
                ColdList.deleted_at.is_(None))
        .all()
    }
    lst = ColdList(tenant_id=tenant_id, name=(name or "list.csv").strip()[:255], uploaded_by=user_id,
                   total_rows=len(rows), dnc_checked_on=checked, agent_ids=agents,
                   medicare_ok=bool(medicare_ok))
    db.add(lst)
    db.flush()

    def val(row, field):
        h = core.get(field)
        return pool_ingest._clean_value(row.get(h)) if h else ""

    sold = sold_numbers(db, tenant_id, [val(r, "phone") for r in rows])
    history = _history(db, tenant_id, [replies.normalize_phone(val(r, "phone")) for r in rows])
    now = engine._now()
    seen: set[str] = set()
    imported = dup = dnc_n = bad = medicare = sold_n = continued = talked = 0
    for i, row in enumerate(rows, start=1):
        phone = replies.normalize_phone(val(row, "phone"))
        if not phone:
            bad += 1
            continue
        if phone in seen or phone in live:
            dup += 1
            continue
        if replies.last10(phone) in dnc_last10:
            dnc_n += 1
            continue
        if replies.last10(phone) in sold:           # already a client: never cold called
            sold_n += 1
            continue
        if is_medicare(row) and not medicare_ok:   # CMS: only with permission to contact
            medicare += 1
            continue
        seen.add(phone)
        first, last = val(row, "first_name"), val(row, "last_name")
        if not (first or last) and val(row, "full_name"):
            parts = val(row, "full_name").split()
            first, last = parts[0], " ".join(parts[1:])
        state_raw = val(row, "state")
        fields = [[h, pool_ingest._clean_value(row.get(h))] for h in extra if pool_ingest._clean_value(row.get(h))]
        address = pool_ingest._compose_address(val(row, "address"), val(row, "city"), state_raw, val(row, "zip_code"))
        lead = ColdLead(
            tenant_id=tenant_id, list_id=lst.id, row_no=i, phone_number=phone,
            first_name=first[:120] or None, last_name=last[:120] or None,
            state=rules.state_code(state_raw), details={"fields": fields, "address": address},
            status="READY", set_dials=0, hours_tried=0, days_tried=0, total_dials=0,
        )
        kind = carry_over(lead, history.get(phone), now)
        if kind == "talked":                       # talked to an agent lately: not again yet
            talked += 1
            continue
        continued += kind == "continued"
        db.add(lead)
        imported += 1
        if imported % 500 == 0:
            db.flush()
    lst.imported, lst.skipped_duplicates, lst.skipped_dnc, lst.skipped_invalid = imported, dup, dnc_n, bad
    lst.skipped_medicare = medicare
    lst.skipped_sold = sold_n
    lst.continued, lst.skipped_talked = continued, talked
    if not imported:
        db.rollback()
        raise ValueError(f"No leads were added from {len(rows)} rows ({dup} duplicates, {dnc_n} on Do-Not-Call, "
                         f"{sold_n} already sold, {talked} talked to an agent in the last {schedule.TALKED_DAYS} days, {medicare} Medicare, {bad} without a usable phone).")
    db.commit()
    return list_dict(db, lst)


# ---- one history per phone number (Stan, 2026-12-06) -------------------------------------
# Deleting a list and uploading it again used to start everyone over: called twice the
# same day, the FL/OK 3-in-24h limit bypassed. A number called before now continues
# its plan on the new list (the engine also counts the 24 h limit and the caller ID
# per phone number).

def _history(db: Session, tenant_id: str, phones) -> dict:
    """phone -> the newest earlier cold lead with that number (any list, removed too)."""
    phones = sorted({p for p in phones if p})
    out: dict = {}
    for i in range(0, len(phones), 1000):
        for lead in (
            db.query(ColdLead)
            .filter(ColdLead.tenant_id == tenant_id, ColdLead.phone_number.in_(phones[i:i + 1000]))
            .order_by(ColdLead.phone_number, ColdLead.created_at.desc())
            .distinct(ColdLead.phone_number)
            .all()
        ):
            out[lead.phone_number] = lead
    return out


def carry_over(new: ColdLead, old: ColdLead | None, now: datetime) -> str:
    """Give a new list row the person's earlier plan. Returns
    "new" (never dialed, or talked to an agent over TALKED_DAYS ago: a fresh plan),
    "talked" (talked to an agent within TALKED_DAYS: don't add them), or
    "continued" (hours tried, days, today's attempt and caller ID carried over)."""
    if old is None:
        return "new"
    if old.reached_at is not None:
        if now - old.reached_at < timedelta(days=schedule.TALKED_DAYS):
            return "talked"
        return "new"
    if not (old.total_dials or old.hours_tried):
        return "new"
    for f in ("hours_tried", "days_tried", "total_dials", "last_result", "last_dial_at",
              "set_date", "set_hour", "set_from", "set_dials", "day_sets"):
        setattr(new, f, getattr(old, f))
    if new.set_dials:
        engine.finish_set(new, now)            # an attempt cut short counts: next one tomorrow
    elif schedule.all_hours_tried(new.hours_tried or 0):
        new.status = "RECYCLED"
        new.recycled_at = old.recycled_at or now
    return "continued"


def restore(db: Session, tenant_id: str, list_id: str) -> dict:
    """Undo remove: the list comes back paused, each person where they were — except
    anyone uploaded again since (their newer row carries their plan on)."""
    lst = (db.query(ColdList)
           .filter(ColdList.id == list_id, ColdList.tenant_id == tenant_id, ColdList.deleted_at.isnot(None))
           .first())
    if lst is None:
        raise LookupError("List not found")
    removed = db.query(ColdLead).filter(ColdLead.list_id == lst.id, ColdLead.status == "REMOVED").all()
    newer = {
        p for (p,) in db.query(ColdLead.phone_number)
        .join(ColdList, ColdList.id == ColdLead.list_id)
        .filter(ColdLead.tenant_id == tenant_id, ColdLead.list_id != lst.id,
                ColdLead.phone_number.in_([l.phone_number for l in removed] or [""]),
                ColdLead.created_at > lst.created_at, ColdLead.status != "REMOVED",
                ColdList.deleted_at.is_(None))
        .all()
    }
    back = 0
    for lead in removed:
        if lead.phone_number in newer:
            continue
        lead.status = "RECYCLED" if schedule.all_hours_tried(lead.hours_tried or 0) else "READY"
        lead.next_dial_at = None
        back += 1
    lst.deleted_at = None
    lst.status = "PAUSED"
    db.commit()
    return {**list_dict(db, lst), "restored": back, "kept_removed": len(removed) - back}


def dial_again(db: Session, tenant_id: str, list_id: str) -> dict:
    """Stan, 2026-12-06: start the WHOLE list over — only once every person on it has
    been called at least once. Talked to an agent within TALKED_DAYS, opted out and
    sold stay out; "once a day" and the FL/OK limit still hold (set_date and the
    per-phone 24 h count are kept)."""
    lst = _get(db, tenant_id, list_id)
    never = never_dialed(db, [lst.id]).get(str(lst.id), 0)
    if never:
        raise ValueError(f"{never:,} people on this list haven't been called yet — it can be dialed again once everyone has.")
    cutoff = engine._now() - timedelta(days=schedule.TALKED_DAYS)
    n = (
        db.query(ColdLead)
        .filter(ColdLead.list_id == lst.id,
                (ColdLead.status.in_(("READY", "CALLBACK", "RECYCLED")))
                | ((ColdLead.status == "REACHED") & (ColdLead.reached_at < cutoff)))
        .update({"status": "READY", "hours_tried": 0, "days_tried": 0, "set_dials": 0, "set_hour": None,
                 "next_dial_at": None, "recycled_at": None, "reached_at": None, "callback_choice": None},
                synchronize_session=False)
    )
    lst.status = "RUNNING"
    db.commit()
    return {**list_dict(db, lst), "restarted": n}


def never_dialed(db: Session, list_ids: list) -> dict:
    """{list_id: people still waiting for their very first call}."""
    if not list_ids:
        return {}
    return {str(lid): n for lid, n in (
        db.query(ColdLead.list_id, func.count(ColdLead.id))
        .filter(ColdLead.list_id.in_(list_ids), ColdLead.status.in_(("READY", "CALLBACK", "DIALING")),
                func.coalesce(ColdLead.total_dials, 0) == 0)
        .group_by(ColdLead.list_id).all())}


def removed_lists(db: Session, tenant_id: str, days: int = 30) -> list[dict]:
    """Lists removed in the last `days` days, for Undo remove."""
    since = engine._now() - timedelta(days=days)
    return [{"id": str(l.id), "name": l.name, "imported": l.imported, "removed_at": _iso(l.deleted_at),
             "created_at": _iso(l.created_at)}
            for l in db.query(ColdList).filter(ColdList.tenant_id == tenant_id, ColdList.deleted_at >= since)
            .order_by(ColdList.deleted_at.desc()).all()]


# ---- lists -----------------------------------------------------------------------------

def _counts(db: Session, list_ids: list) -> dict:
    out: dict = {}
    if not list_ids:
        return out
    for lid, status, n in (
        db.query(ColdLead.list_id, ColdLead.status, func.count(ColdLead.id))
        .filter(ColdLead.list_id.in_(list_ids))
        .group_by(ColdLead.list_id, ColdLead.status)
        .all()
    ):
        out.setdefault(str(lid), {})[status] = n
    # Still to dial but not yet due (today's try done, or a later hour of their day):
    # how many and when the first one is due. The page must not say "Dialing" then.
    for lid, n, first in (
        db.query(ColdLead.list_id, func.count(ColdLead.id), func.min(ColdLead.next_dial_at))
        .filter(ColdLead.list_id.in_(list_ids), ColdLead.status.in_(("READY", "CALLBACK")),
                ColdLead.next_dial_at > engine._now())
        .group_by(ColdLead.list_id)
        .all()
    ):
        out.setdefault(str(lid), {}).update({"_later": n, "_next": first})
    for lid, n in never_dialed(db, list_ids).items():
        out.setdefault(lid, {})["_never"] = n
    return out


def list_dict(db: Session, lst: ColdList, counts: dict | None = None, abandon: dict | None = None,
              names: dict | None = None, taking: set | None = None) -> dict:
    who = engine.list_agent_set(lst)
    if names is None:
        names = _agent_names(db, who or set())
    if taking is None:
        taking = set(engine.agent_capacity(db, lst.tenant_id)["agents"])
    c = (counts if counts is not None else _counts(db, [lst.id])).get(str(lst.id), {})
    answered, abandoned = (abandon if abandon is not None else engine.list_abandon(db, lst.tenant_id, [lst.id])).get(
        str(lst.id), (0, 0))
    return {
        "id": str(lst.id),
        "name": lst.name,
        "status": lst.status,
        "created_at": _iso(lst.created_at),
        "total_rows": lst.total_rows,
        "imported": lst.imported,
        "skipped": {"duplicates": lst.skipped_duplicates, "dnc": lst.skipped_dnc, "invalid": lst.skipped_invalid,
                    "medicare": lst.skipped_medicare or 0,
                    "sold": lst.skipped_sold or 0,
                    "talked": lst.skipped_talked or 0},
        "dnc_checked_on": _iso(lst.dnc_checked_on),
        "dnc_ok": schedule.dnc_fresh(lst.dnc_checked_on, engine.today_et()),
        "dnc_expires_on": _iso(lst.dnc_checked_on + timedelta(days=schedule.DNC_SCRUB_DAYS))
                          if lst.dnc_checked_on else None,
        "leads": {k: c.get(k, 0) for k in ("READY", "DIALING", "CALLBACK", "REACHED", "RECYCLED", "DNC", "REMOVED", "SOLD")},
        # READY + CALLBACK split: due now vs waiting for a later time (next_due_at = the first of those).
        "never_dialed": c.get("_never", 0),   # Dial again waits until this is 0
        "continued": lst.continued or 0,
        "due_now": c.get("READY", 0) + c.get("CALLBACK", 0) - c.get("_later", 0),
        "later": c.get("_later", 0),
        "next_due_at": _iso(c.get("_next")),
        "answered_30d": answered,
        "abandoned_30d": abandoned,
        "abandon_pct_30d": schedule.abandon_pct(answered, abandoned),
        # Agents who take this list's calls (None = every Power Dialer agent) and
        # how many of them are on the Dialer now (0 = the list waits).
        "agents": None if who is None else [{"user_id": u, "name": names.get(u, "Removed user")}
                                             for u in (lst.agent_ids or [])],
        "agents_online": len(taking) if who is None else len(who & taking),
        "medicare_ok": bool(lst.medicare_ok),
    }


def all_lists(db: Session, tenant_id: str) -> list[dict]:
    rows = (
        db.query(ColdList)
        .filter(ColdList.tenant_id == tenant_id, ColdList.deleted_at.is_(None))
        .order_by(ColdList.created_at.desc())
        .all()
    )
    ids = [r.id for r in rows]
    counts = _counts(db, ids)
    abandon = engine.list_abandon(db, tenant_id, ids) if ids else {}
    names = _agent_names(db, {str(u) for r in rows for u in (r.agent_ids or [])})
    taking = set(engine.agent_capacity(db, tenant_id)["agents"]) if rows else set()
    return [list_dict(db, r, counts, abandon, names, taking) for r in rows]


def _get(db: Session, tenant_id: str, list_id: str) -> ColdList:
    lst = (
        db.query(ColdList)
        .filter(ColdList.id == list_id, ColdList.tenant_id == tenant_id, ColdList.deleted_at.is_(None))
        .first()
    )
    if lst is None:
        raise LookupError("List not found")
    return lst


def set_status(db: Session, tenant_id: str, list_id: str, status: str) -> dict:
    lst = _get(db, tenant_id, list_id)
    lst.status = "PAUSED" if status == "PAUSED" else "RUNNING"
    db.commit()
    return list_dict(db, lst)


def mark_dnc_checked(db: Session, tenant_id: str, list_id: str, day) -> dict:
    """The manager checked this list against the national DNC registry on `day`
    (default today): it may dial for 31 days from then."""
    lst = _get(db, tenant_id, list_id)
    lst.dnc_checked_on = _check_dnc_day(parse_day(day) or engine.today_et())
    db.commit()
    return list_dict(db, lst)


def remove(db: Session, tenant_id: str, list_id: str) -> dict:
    """Stop dialing a list for good. Leads are kept (calls point at them);
    ringing calls finish on their own."""
    lst = _get(db, tenant_id, list_id)
    lst.deleted_at = engine._now()
    lst.status = "PAUSED"
    db.query(ColdLead).filter(ColdLead.list_id == lst.id, ColdLead.status.in_(("READY", "CALLBACK"))).update(
        {"status": "REMOVED", "next_dial_at": None}, synchronize_session=False)
    db.commit()
    return {"ok": True}


# ---- leads -----------------------------------------------------------------------------

RECORDING_WAIT = timedelta(minutes=10)   # a talked call without a recording yet shows "Saving…"


def _recordings(db: Session, lead_ids: list) -> dict:
    """{cold_lead_id: [talked calls, newest first]} with each call's recording state."""
    from app.models.user import User

    out: dict = {}
    if not lead_ids:
        return out
    rows = (
        db.query(VoiceCallAttempt, User.first_name, User.last_name)
        .outerjoin(User, User.id == VoiceCallAttempt.agent_user_id)
        .filter(VoiceCallAttempt.cold_lead_id.in_(lead_ids),
                (VoiceCallAttempt.recording_id.isnot(None)) | (VoiceCallAttempt.connected_at.isnot(None)))
        .order_by(VoiceCallAttempt.created_at.desc())
        .all()
    )
    now = _now()
    for a, fn, ln in rows:
        if a.recording_id:
            state = "stored"
        elif a.status == "CONNECTED":
            state = None                 # still talking
        elif a.ended_at and now - a.ended_at < RECORDING_WAIT:
            state = "pending"
        else:
            state = "failed"
        out.setdefault(str(a.cold_lead_id), []).append({
            "attempt_id": str(a.id), "at": _iso(a.connected_at or a.created_at), "recording": state,
            "agent_name": f"{fn or ''} {ln or ''}".strip() or None,
            "duration_seconds": a.duration_seconds, "direction": a.direction,
        })
    return out


def lead_dict(l: ColdLead, list_name: str | None = None, calls: list | None = None) -> dict:
    return {
        "id": str(l.id),
        "list_id": str(l.list_id),
        "list_name": list_name,
        "name": f"{l.first_name or ''} {l.last_name or ''}".strip() or None,
        "phone_number": l.phone_number,
        "state": l.state,
        "status": l.status,
        "set_dials": l.set_dials,
        "days_tried": l.days_tried,
        "hours_tried": schedule.hours_tried_list(l.hours_tried or 0),
        "total_dials": l.total_dials,
        "last_result": l.last_result,
        "last_dial_at": _iso(l.last_dial_at),
        "next_dial_at": _iso(l.next_dial_at),
        "reached_at": _iso(l.reached_at),
        "recycled_at": _iso(l.recycled_at),
        "callback_choice": l.callback_choice,
        "callback_consent_at": _iso(l.callback_consent_at),
        "calls": calls or [],              # talked calls + their recordings
    }


def leads(db: Session, tenant_id: str, status: str | None = None, list_id: str | None = None,
          limit: int = 100, offset: int = 0) -> dict:
    q = (
        db.query(ColdLead, ColdList.name)
        .join(ColdList, ColdList.id == ColdLead.list_id)
        .filter(ColdLead.tenant_id == tenant_id, ColdList.deleted_at.is_(None))
    )
    if status:
        q = q.filter(ColdLead.status == status)
    if list_id:
        q = q.filter(ColdLead.list_id == list_id)
    total = q.count()
    rows = (q.order_by(ColdLead.last_dial_at.desc().nullslast(), ColdLead.row_no.asc())
            .offset(max(0, offset)).limit(max(1, min(limit, 500))).all())
    calls = _recordings(db, [l.id for l, _ in rows])
    return {"total": total, "items": [lead_dict(l, n, calls.get(str(l.id))) for l, n in rows]}


def restart_recycled(db: Session, tenant_id: str, lead_ids: list[str] | None = None, list_id: str | None = None) -> int:
    """Recycle queue -> dial again from scratch (all hours untried)."""
    q = db.query(ColdLead).filter(ColdLead.tenant_id == tenant_id, ColdLead.status == "RECYCLED")
    if lead_ids:
        q = q.filter(ColdLead.id.in_(lead_ids))
    if list_id:
        q = q.filter(ColdLead.list_id == list_id)
    n = q.update({"status": "READY", "hours_tried": 0, "set_dials": 0, "set_date": None, "next_dial_at": None,
                  "recycled_at": None}, synchronize_session=False)
    db.commit()
    return n


# ---- overview ---------------------------------------------------------------------------

def overview(db: Session, tenant_id: str, period: str = "today", date_from: str | None = None,
             date_to: str | None = None) -> dict:
    from app.voice_dialer import service as vs

    s = engine.get_settings(db, tenant_id)
    waiting, inbound_waiting = engine.waiting_counts(db, tenant_id)
    staffed = engine.agents_taking_calls(db, tenant_id)
    cap = engine.agent_capacity(db, tenant_id, s)
    worst = engine.worst_abandon_pct(db, tenant_id)
    ratio = schedule.effective_ratio(s.lines_per_agent, worst, bool(s.auto_adjust))
    flying = engine.cold_in_flight(db, tenant_id)
    if period not in vs.PERIODS:
        period = "today"
    start, end = vs.period_bounds(period, date_from, date_to)

    def in_period(q):
        if start is not None:
            q = q.filter(VoiceCallAttempt.created_at >= start)
        if end is not None:
            q = q.filter(VoiceCallAttempt.created_at < end)
        return q

    by = dict(
        in_period(db.query(VoiceCallAttempt.status, func.count(VoiceCallAttempt.id)))
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.cold_lead_id.isnot(None),
                VoiceCallAttempt.direction == "outbound")
        .group_by(VoiceCallAttempt.status)
        .all()
    )
    humans = (
        in_period(db.query(func.count(VoiceCallAttempt.id)))
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.cold_lead_id.isnot(None),
                VoiceCallAttempt.direction == "outbound", VoiceCallAttempt.human_at.isnot(None))
        .scalar() or 0
    )
    waiting_rows = (
        db.query(VoiceCallAttempt)
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.status.in_(engine.WAITING))
        .order_by(*_queue_order())
        .all()
    )
    now = _now()
    numbers = number_health(db, s, now)
    why_idle = idle_reason(db, tenant_id, s, cap, ratio, waiting, inbound_waiting, flying, numbers, now)
    db.commit()
    return {
        "settings": engine.settings_dict(s),
        "available": telnyx_available(),
        "simulate": telnyx_simulating(),
        "rules": {"hour_start": schedule.HOUR_START, "hour_end": schedule.HOUR_END,
                  "dials_per_set": schedule.dials_per_day(s.dials_per_day), "queue_limit": schedule.QUEUE_LIMIT,
                  "max_lines": schedule.MAX_LINES, "hold_limit_seconds": schedule.HOLD_LIMIT_SECONDS,
                  "abandon_limit_pct": schedule.ABANDON_LIMIT_PCT, "dnc_scrub_days": schedule.DNC_SCRUB_DAYS,
                  "strict_24h_states": sorted(schedule.STRICT_24H_STATES),
                  "warmup_start": schedule.WARMUP_START, "warmup_days": schedule.WARMUP_DAYS},
        "live": {
            "agents_taking_calls": staffed,
            "waiting": waiting,
            "inbound_waiting": inbound_waiting,
            "ringing": len(flying),
            "ratio": ratio,
            "capacity": {k: cap[k] for k in ("free", "predial", "on_call", "wrapup")},
            "long_calls": cap["long_calls"],
            "lines_target": schedule.lines_target(cap["free"], ratio, waiting, inbound_waiting, s.max_lines, cap["predial"])
                            if s.enabled else 0,
            "worst_abandon_pct": worst,
            # Online agents the Power Dialer can use (put on Power Dialer / Both by an admin)
            "agents": [a for a in vs._agents_board(db, tenant_id) if a["mode"] in ("cold", "both")],
            # every caller ID at today's cap or resting -> the dialer can't place a call
            "numbers_full": bool(numbers) and not any(n["usable"] for n in numbers),
            # Why nothing is dialing although agents are free (None = dialing / nothing to say)
            "why_idle": why_idle,
            "calls": [{
                "id": str(a.id), "phone_number": a.phone_number, "status": a.status,
                "seconds": int((now - a.created_at).total_seconds()) if a.created_at else 0,
            } for a in flying],
            "queue": [{
                "id": str(a.id), "phone_number": a.phone_number,
                # rule 13's order: texting callers, then our callbacks, then dialer answers
                "kind": "dialer" if a.direction == "outbound" else ("callback" if a.cold_lead_id else "texting"),
                "seconds": int((now - (a.answered_at or a.created_at)).total_seconds()),
            } for a in waiting_rows],
        },
        "period": period,
        "today": {
            "dials": sum(by.values()),
            "answered": humans,
            "connected": by.get("CONNECTED", 0) + by.get("COMPLETED", 0),
            "voicemail": by.get("MACHINE", 0),
            "no_answer": by.get("NO_ANSWER", 0) + by.get("BUSY", 0),
            "abandoned": by.get("ABANDONED", 0) + by.get("AUTOMATION", 0),
            "cut_by_queue": by.get("CANCELLED", 0),
            "failed": by.get("FAILED", 0),
        },
        "lists": all_lists(db, tenant_id),
        "removed_lists": removed_lists(db, tenant_id),
        "numbers": numbers,
        "numbers_by_carrier": numbers_by_carrier(db, s, now),
    }


def idle_reason(db: Session, tenant_id, s, cap: dict, ratio: float, waiting: int, inbound_waiting: int,
                flying: list, numbers: list, now: datetime) -> str | None:
    """The one thing stopping the Power Dialer right now, in plain words — the same
    gates engine._tick / _dial_some apply (Stan, 2026-12-10: "dialer isn't dialing")."""
    import copy

    from app.voice_dialer import carrier
    from app.voice_dialer import service as vs

    if not s.enabled:
        return None
    if not carrier.available():
        return f"Calling isn't set up ({carrier.LABELS[carrier.active_name()]})"
    if flying:
        return None
    if cap["free"] <= 0 and cap["predial"] <= 0:
        return None if cap["total"] else "No agent is taking Power Dialer calls"
    if inbound_waiting > 0:
        return "A caller is on hold — dialing waits until an agent takes them"
    if numbers and not any(n["usable"] for n in numbers):
        return "Every caller ID is at today's limit or resting"
    reserved = engine.reserve_for_yes(db, tenant_id, copy.deepcopy(cap))
    if reserved["free"] <= 0 and reserved["predial"] <= 0:
        due = (
            db.query(SmsLead.phone_number, SmsLead.customer_name)
            .filter(SmsLead.tenant_id == tenant_id, SmsLead.status == "READY_TO_CALL",
                    (SmsLead.next_dial_at.is_(None)) | (SmsLead.next_dial_at <= now))
            .limit(3).all()
        )
        who = ", ".join(f"{n or 'Unknown'} {p}" for p, n in due)
        return ("Agents are kept free for YES replies the Auto Dialer is calling"
                + (f" ({who})" if who else "") + " — Auto Dialer → Waiting to call")
    if schedule.lines_target(reserved["free"], ratio, waiting, inbound_waiting, s.max_lines, reserved["predial"]) <= 0:
        return None
    base = (
        db.query(ColdLead)
        .join(ColdList, ColdList.id == ColdLead.list_id)
        .filter(ColdLead.tenant_id == tenant_id, ColdLead.status.in_(("READY", "CALLBACK")),
                ColdList.status == "RUNNING", ColdList.deleted_at.is_(None))
    )
    if base.count() == 0:
        return "No list is running with people left to dial"
    today = engine.today_et(now)
    fresh = base.filter(ColdList.dnc_checked_on.isnot(None),
                        ColdList.dnc_checked_on >= today - timedelta(days=schedule.DNC_SCRUB_DAYS))
    if fresh.count() == 0:
        return "The running lists need a Do-Not-Call check (Update on the list)"
    if fresh.filter((ColdLead.next_dial_at.is_(None)) | (ColdLead.next_dial_at <= now)).count() == 0:
        nxt = fresh.with_entities(func.min(ColdLead.next_dial_at)).scalar()
        if nxt is not None:
            from zoneinfo import ZoneInfo

            at = nxt.astimezone(ZoneInfo("America/New_York")).strftime("%-I:%M %p ET")
            return (f"Nobody can be called right now — next at {at} "
                    "(9 am–8 pm in every time zone of their state, one attempt a day)")
    return None


def numbers_by_carrier(db: Session, s, now: datetime) -> dict:
    """"Our numbers" per calling carrier (the panel's SignalWire / Telnyx switch).
    Only the switched-on carrier's numbers are dialed; the other list is to look at."""
    from app.voice_dialer import carrier, signalwire
    from app.voice_dialer import service as vs

    out = {}
    for key, nums in ((carrier.SIGNALWIRE, signalwire.numbers()), (carrier.TELNYX, vs.telnyx_numbers())):
        out[key] = {"label": carrier.LABELS[key], "rows": number_health(db, s, now, fleet=nums) if nums else []}
    return {"active": carrier.active_name(), "carriers": out}


def number_health(db: Session, s, now: datetime, fleet: list[str] | None = None) -> list[dict]:
    """Each of our caller IDs: calls today vs its cap (warm-up), resting, and the
    live-answer rate of the last 2 days vs the 2 weeks before — a sudden drop is the
    first sign of a "Spam Likely" label (schedule.looks_flagged)."""
    from app.core.area_codes import state_of_number

    book = engine.NumberBook(db, s, now, fleet=fleet)
    if not book.fleet:
        return []
    recent0, base0 = now - timedelta(days=2), now - timedelta(days=16)
    human = VoiceCallAttempt.human_at.isnot(None)
    stats = {
        n: (int(a or 0), int(b or 0), int(c or 0), int(d or 0))
        for n, a, b, c, d in (
            db.query(
                VoiceCallAttempt.from_number,
                func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.created_at >= recent0),
                func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.created_at >= recent0, human),
                func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.created_at < recent0),
                func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.created_at < recent0, human),
            )
            .filter(VoiceCallAttempt.from_number.in_(book.fleet), VoiceCallAttempt.direction == "outbound",
                    VoiceCallAttempt.status != "CANCELLED", VoiceCallAttempt.created_at >= base0)
            .group_by(VoiceCallAttempt.from_number)
            .all()
        )
    }

    def rate(calls, humans):
        return round(humans / calls * 100, 1) if calls else None

    out = []
    for n in book.fleet:
        rc, rh, bc, bh = stats.get(n, (0, 0, 0, 0))
        days = book.days_active(n)
        until = book.rested.get(n)
        out.append({
            "number": n,
            "state": state_of_number(n),
            "calls_today": book.used.get(n, 0),
            "cap_today": book.cap(n),
            "warming_up": bool(s.warmup) and days < schedule.WARMUP_DAYS,
            "days_active": days,
            "rested_until": _iso(until),
            "usable": book.ok(n),
            "answer_rate_2d": rate(rc, rh),
            "answer_rate_before": rate(bc, bh),
            "calls_2d": rc,
            "possibly_flagged": schedule.looks_flagged(rc, rh, bc, bh),
        })
    return out


def _queue_order():
    from app.voice_dialer import inbound

    return inbound.queue_order()


def telnyx_available() -> bool:
    from app.voice_dialer import carrier

    return carrier.available()


def telnyx_simulating() -> bool:
    from app.voice_dialer import carrier

    return carrier.simulating()
