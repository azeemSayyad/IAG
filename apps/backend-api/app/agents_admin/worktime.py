"""Agent work time (Sales Dashboard, owner 2026-12-14).

Nothing recorded WHEN people were online — sms_queue_agents only holds the
current status. sample() runs every minute (Celery beat `agent-worktime-sample`)
and writes stretches into agent_work_sessions; online_seconds() sums them.
"Working" = signed in to Lead Manager or the dialer: status AVAILABLE, ON_CALL
or AWAY (a break; the dashboard shows break time separately)."""
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.presence import AgentWorkSession
from app.models.sms import SmsQueueAgent

WORKING = ("AVAILABLE", "ON_CALL", "AWAY")
# A stretch whose last sample is older than this is closed; the next one is new.
GAP = timedelta(minutes=3)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def sample(db: Session, now: datetime | None = None) -> int:
    """Extend (or open) a stretch for everyone working right now. Returns how many."""
    now = now or _now()
    rows = db.query(SmsQueueAgent.tenant_id, SmsQueueAgent.user_id).filter(
        SmsQueueAgent.status.in_(WORKING)).all()
    if not rows:
        return 0
    ids = [r.user_id for r in rows]
    open_ = {
        s.user_id: s for s in db.query(AgentWorkSession)
        .filter(AgentWorkSession.user_id.in_(ids), AgentWorkSession.last_at >= now - GAP)
        .order_by(AgentWorkSession.last_at.asc()).all()
    }
    for tid, uid in rows:
        s = open_.get(uid)
        if s is not None:
            s.last_at = now
        else:
            db.add(AgentWorkSession(tenant_id=tid, user_id=uid, started_at=now, last_at=now))
    db.commit()
    return len(rows)


def online_seconds(db: Session, tenant_id, ids: list, start, end) -> dict:
    """user id -> seconds signed in within [start, end) (None = open-ended)."""
    out = {i: 0 for i in ids}
    if not ids:
        return out
    q = db.query(AgentWorkSession).filter(AgentWorkSession.tenant_id == tenant_id,
                                          AgentWorkSession.user_id.in_(ids))
    if start is not None:
        q = q.filter(AgentWorkSession.last_at > start)
    if end is not None:
        q = q.filter(AgentWorkSession.started_at < end)
    for s in q.all():
        lo = max(s.started_at, start) if start is not None else s.started_at
        hi = min(s.last_at, end) if end is not None else s.last_at
        if hi > lo:
            out[s.user_id] += int((hi - lo).total_seconds())
    return out
