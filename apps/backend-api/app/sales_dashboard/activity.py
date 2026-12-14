"""Sales Dashboard — team activity (owner, 2026-12-14): how long agents work, what
they do with that time, calls and sales. Numbers come from the same places as the
Agents page (agents_admin.service.stats) plus agents_admin.worktime for work time,
so the two pages always agree. Days and hours are Eastern."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, not_, or_
from sqlalchemy.orm import Session

from app.agents_admin import service as agents, worktime
from app.models.compliance import Deal
from app.models.sms import ManualCall, VoiceCallAttempt
from app.voice_dialer.service import period_bounds

ET = "America/New_York"
MAX_DAYS = 62     # a per-day trend only for ranges up to ~2 months


def _local(col):
    return func.timezone(ET, col)


def _range(q, col, start, end):
    if start is not None:
        q = q.filter(col >= start)
    if end is not None:
        q = q.filter(col < end)
    return q


def activity(db: Session, tenant_id, viewer, date_from: str | None, date_to: str | None) -> dict:
    start, end = period_bounds("custom", date_from, date_to)
    now = agents._now()
    users = agents._users(db, tenant_id, viewer.id)
    ids = [u.id for u in users]
    st = agents.stats(db, tenant_id, ids, start, end)
    online = worktime.online_seconds(db, tenant_id, ids, start, end)

    rows = []
    for u in users:
        s = st.get(u.id) or {}
        on = online.get(u.id, 0)
        busy = (s.get("calls") or 0) + (s.get("deals") or 0) + on
        if (u.role or "").lower() != "agent" and not busy:
            continue
        brk = min(s.get("break_seconds") or 0, on) if on else 0
        talk = s.get("talk_seconds") or 0
        wrap = s.get("finishing_seconds") or 0
        rows.append({
            "user_id": str(u.id), "name": agents.name_of(u),
            "online_seconds": on, "break_seconds": brk, "talk_seconds": talk, "finishing_seconds": wrap,
            # Signed in but not talking / finishing / on a break.
            "idle_seconds": max(0, on - brk - talk - wrap),
            "calls": s.get("calls") or 0, "talked": s.get("talked") or 0,
            "voicemails": s.get("voicemails") or 0, "short_calls": s.get("short_calls") or 0,
            "deals": s.get("deals") or 0, "appointments": s.get("appointments") or 0,
            "leads_worked": s.get("leads_worked") or 0,
        })
    rows.sort(key=lambda r: (-r["deals"], -r["online_seconds"], -r["calls"], r["name"].lower()))

    def total(k):
        return sum(r[k] for r in rows)

    totals = {k: total(k) for k in ("online_seconds", "break_seconds", "talk_seconds", "finishing_seconds",
                                    "idle_seconds", "calls", "talked", "voicemails", "short_calls",
                                    "deals", "appointments", "leads_worked")}
    totals["agents_working"] = sum(1 for r in rows if r["online_seconds"] or r["calls"])

    # ---- Dialer funnel (every dial, not only the ones that reached an agent) ----
    vm = or_(VoiceCallAttempt.status == "MACHINE",
             func.coalesce(VoiceCallAttempt.disposition, "") == "VOICEMAIL")
    secs = func.extract("epoch", func.coalesce(VoiceCallAttempt.ended_at, func.now()) - VoiceCallAttempt.connected_at)
    reached = VoiceCallAttempt.connected_at.isnot(None)
    q = db.query(
        func.count(VoiceCallAttempt.id),
        func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.answered_at.isnot(None)),
        func.count(VoiceCallAttempt.id).filter(vm),
        func.count(VoiceCallAttempt.id).filter(reached, not_(vm)),
        func.count(VoiceCallAttempt.id).filter(reached, not_(vm), secs >= agents.CONVERSATION_SECONDS),
    ).filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.direction == "outbound")
    dialed, answered, vms, to_agent, convo = _range(q, VoiceCallAttempt.created_at, start, end).one()
    funnel = {"dialed": dialed or 0, "answered": answered or 0, "voicemail": vms or 0,
              "to_agent": to_agent or 0, "conversations": convo or 0, "sales": totals["deals"]}

    # ---- By hour of the day (Eastern): calls and sales ----
    hours = [{"hour": h, "calls": 0, "deals": 0} for h in range(24)]
    hr = func.extract("hour", _local(VoiceCallAttempt.created_at))
    q = db.query(hr, func.count(VoiceCallAttempt.id)).filter(
        VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.agent_user_id.isnot(None))
    for h, n in _range(q, VoiceCallAttempt.created_at, start, end).group_by(hr).all():
        hours[int(h)]["calls"] += n
    hr = func.extract("hour", _local(ManualCall.created_at))
    q = db.query(hr, func.count(ManualCall.id)).filter(ManualCall.tenant_id == tenant_id)
    for h, n in _range(q, ManualCall.created_at, start, end).group_by(hr).all():
        hours[int(h)]["calls"] += n
    hr = func.extract("hour", _local(Deal.created_at))
    sale = func.count(func.distinct(func.coalesce(Deal.application_id, Deal.id)))
    q = db.query(hr, sale).filter(Deal.tenant_id == tenant_id, Deal.trashed_at.is_(None))
    for h, n in _range(q, Deal.created_at, start, end).group_by(hr).all():
        hours[int(h)]["deals"] += n

    # ---- Per day (only for ranges up to MAX_DAYS) ----
    days = None
    first = start or (db.query(func.min(Deal.created_at)).filter(Deal.tenant_id == tenant_id).scalar())
    last = end or now
    if first is not None and (last - first) <= timedelta(days=MAX_DAYS) and (last - first) > timedelta(days=1):
        by = {}
        day = func.date(_local(VoiceCallAttempt.created_at))
        q = db.query(day, func.count(VoiceCallAttempt.id)).filter(
            VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.agent_user_id.isnot(None))
        for d, n in _range(q, VoiceCallAttempt.created_at, start, end).group_by(day).all():
            by.setdefault(d.isoformat(), {"calls": 0, "deals": 0})["calls"] += n
        day = func.date(_local(ManualCall.created_at))
        q = db.query(day, func.count(ManualCall.id)).filter(ManualCall.tenant_id == tenant_id)
        for d, n in _range(q, ManualCall.created_at, start, end).group_by(day).all():
            by.setdefault(d.isoformat(), {"calls": 0, "deals": 0})["calls"] += n
        day = func.date(_local(Deal.created_at))
        q = db.query(day, sale).filter(Deal.tenant_id == tenant_id, Deal.trashed_at.is_(None))
        for d, n in _range(q, Deal.created_at, start, end).group_by(day).all():
            by.setdefault(d.isoformat(), {"calls": 0, "deals": 0})["deals"] += n
        from zoneinfo import ZoneInfo
        d0 = first.astimezone(ZoneInfo(ET)).date()
        d1 = (last - timedelta(seconds=1)).astimezone(ZoneInfo(ET)).date()
        days = []
        while d0 <= d1:
            k = d0.isoformat()
            days.append({"date": k, **by.get(k, {"calls": 0, "deals": 0})})
            d0 += timedelta(days=1)

    # Work time is recorded from the day the sampler started; say so on the page.
    since = db.query(func.min(worktime.AgentWorkSession.started_at)).filter(
        worktime.AgentWorkSession.tenant_id == tenant_id).scalar()
    return {
        "range": {"from": agents._iso(start), "to": agents._iso(end)},
        "totals": totals, "agents": rows, "funnel": funnel, "hours": hours, "days": days,
        "work_time_since": agents._iso(since),
    }
