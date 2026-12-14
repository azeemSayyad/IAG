"""Announcement popups: new users skip old ones, Skip all. Local Postgres, rolled back."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.announcements import router as r
from app.models.announcement import Announcement


@pytest.fixture
def e():
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from announcements limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="announcements-test")
    db.add(tenant)
    db.flush()
    tid = str(tenant.id)
    now = datetime.now(timezone.utc)

    def user(role="agent", made=now - timedelta(days=30)):
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name="A", last_name="T", role=role, status="active", created_at=made)
        db.add(u)
        db.commit()
        return u

    boss = user("super_admin")

    def send(text_, at):
        a = Announcement(tenant_id=tid, body=text_, audience="agents", created_by=boss.id,
                         active=True, created_at=at)
        db.add(a)
        db.commit()
        return a

    try:
        yield db, tid, now, user, send
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _pending(db, tid, u):
    return [p["body"] for p in r.pending(db, tid, u)["pending"]]


def test_new_user_never_sees_older_announcements(e):
    db, tid, now, user, send = e
    old = send("old lunch", now - timedelta(days=5))
    veteran = user()
    newbie = user(made=now - timedelta(hours=1))
    send("new one", now)
    assert _pending(db, tid, veteran) == ["old lunch", "new one"]
    assert _pending(db, tid, newbie) == ["new one"]
    ids = {x["user_id"] for x in r.receipts(old.id, db, tid, user("super_admin"))["pending"]}
    assert str(veteran.id) in ids and str(newbie.id) not in ids   # not counted as "still waiting"


def test_skip_all_acks_everything_pending(e):
    db, tid, now, user, send = e
    agent = user()
    for i in range(3):
        send(f"n{i}", now - timedelta(hours=i + 1))
    assert len(_pending(db, tid, agent)) == 3
    assert r.ack_all(db, tid, agent) == {"ok": True, "acked": 3}
    assert _pending(db, tid, agent) == []
    assert r.ack_all(db, tid, agent) == {"ok": True, "acked": 0}
