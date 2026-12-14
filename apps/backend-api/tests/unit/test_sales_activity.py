"""Sales Dashboard activity: work time stretches + the /activity numbers. Local Postgres, rolled back."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.agents_admin import worktime
from app.models.presence import AgentWorkSession


@pytest.fixture
def e():
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.sms import SmsQueueAgent
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from agent_work_sessions limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="activity-test")
    db.add(tenant)
    db.flush()

    def user(role="agent", status=None):
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name="A", last_name=uuid.uuid4().hex[:4], role=role, status="active")
        db.add(u)
        db.flush()
        if status:
            db.add(SmsQueueAgent(tenant_id=tenant.id, user_id=u.id, status=status))
        db.commit()
        return u

    try:
        yield db, tenant.id, user
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _mine(db, tid):
    return db.query(AgentWorkSession).filter(AgentWorkSession.tenant_id == tid).all()


def test_sample_extends_then_starts_new_after_gap(e):
    db, tid, user = e
    on, brk, off = user(status="AVAILABLE"), user(status="AWAY"), user(status="OFFLINE")
    t0 = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    for m in range(0, 11):                       # 10 minutes of samples
        worktime.sample(db, t0 + timedelta(minutes=m))
    rows = {s.user_id: s for s in _mine(db, tid)}
    assert set(rows) == {on.id, brk.id} and off.id not in rows   # a break still counts as signed in
    assert rows[on.id].last_at - rows[on.id].started_at == timedelta(minutes=10)
    worktime.sample(db, t0 + timedelta(minutes=30))              # came back after a gap
    assert len([s for s in _mine(db, tid) if s.user_id == on.id]) == 2
    secs = worktime.online_seconds(db, tid, [on.id], t0 + timedelta(minutes=5), None)
    assert secs[on.id] == 5 * 60                                 # only the part inside the range


def test_activity_lists_agents_with_work_time(e):
    from types import SimpleNamespace

    from app.sales_dashboard.activity import activity

    db, tid, user = e
    boss = user("super_admin")
    agent = user(status="AVAILABLE")
    user("super_admin")                                   # an idle admin is not listed
    now = datetime.now(timezone.utc)
    db.add(AgentWorkSession(tenant_id=tid, user_id=agent.id, started_at=now - timedelta(hours=2),
                            last_at=now - timedelta(minutes=1)))
    db.commit()
    today = now.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York")).date().isoformat()
    out = activity(db, tid, SimpleNamespace(id=boss.id), today, today)
    names = [r["user_id"] for r in out["agents"]]
    assert names == [str(agent.id)]
    row = out["agents"][0]
    assert row["online_seconds"] > 0 and row["idle_seconds"] == row["online_seconds"]
    assert out["totals"]["agents_working"] == 1
    assert len(out["hours"]) == 24 and out["funnel"]["dialed"] == 0
