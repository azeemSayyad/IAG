"""Call recordings attach themselves to sales by phone number (Stan, 2026-12-02).
Local Postgres, rolled back; the real store_recording with a fake download."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.compliance.call_recordings import attach_to_deal
from app.models.compliance import Deal, DealRecording
from app.models.sms import ManualCall, VoiceCallAttempt
from app.voice_dialer import manual, service

NOW = datetime.now(timezone.utc)
PHONE, OTHER = "3055550777", "3055550888"


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


@pytest.fixture
def e(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.agent import Agent
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from manual_calls limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")

    def save(db, *, tenant_id, **_):
        rec = DealRecording(tenant_id=tenant_id, filename="call.mp3", data=b"x")
        db.add(rec)
        db.flush()
        return rec

    monkeypatch.setattr(service, "save_recording", save)

    tenant = Tenant(name="deal-recording-test")
    db.add(tenant)
    db.flush()

    def agent():
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name="A", last_name="T", role="agent", status="active")
        db.add(u)
        db.flush()
        a = Agent(tenant_id=tenant.id, user_id=u.id)
        db.add(a)
        db.flush()
        return SimpleNamespace(user=u.id, id=a.id)

    def call(who, phone=PHONE, start=30, end=20, by_hand=False, stored=True, **kw):
        common = dict(tenant_id=tenant.id, phone_number="+1" + phone, created_at=ago(start),
                      ended_at=None if end is None else ago(end), status="COMPLETED" if end is not None else "CONNECTED")
        row = (ManualCall(user_id=who.user, answered_at=ago(start), **common, **kw) if by_hand
               else VoiceCallAttempt(agent_user_id=who.user, connected_at=ago(start), **common, **kw))
        db.add(row)
        db.commit()
        if stored:
            store(row)
        return row

    def store(row):
        mod = manual if isinstance(row, ManualCall) else service
        assert mod.store_recording(db, row, {"recording_url": "x"})["ok"]

    def deal(who, phone="(305) 555-0777", at=0, **kw):
        d = Deal(tenant_id=tenant.id, agent_id=who.id, customer_phone=phone, carrier="X", carrier_key="x",
                 state="FL", created_at=ago(at), **kw)
        db.add(d)
        db.commit()
        attach_to_deal(db, d)
        return d

    def recs(d):
        db.refresh(d)
        assert (str(d.recording_id) if d.recording_id else None) == (d.recording_ids or [None])[0]
        return d.recording_ids or []

    try:
        yield SimpleNamespace(db=db, tenant=tenant.id, agent=agent, call=call, store=store, deal=deal, recs=recs)
    finally:
        db.close()
        trans.rollback()
        conn.close()


def ids(*calls):
    return [str(c.recording_id) for c in calls]


def test_logged_days_later_gets_every_call_with_that_number(e):
    a, b = e.agent(), e.agent()
    calls = [e.call(a, start=5000 - i * 100, end=4990 - i * 100, by_hand=i % 2 == 0) for i in range(5)]
    e.call(b, OTHER, start=4000, end=3990)
    by_b = e.call(b, start=100, end=90)          # another agent, same client
    assert e.recs(e.deal(a)) == ids(by_b, *reversed(calls))   # newest first, no limit of 4


@pytest.mark.parametrize("by_hand", [False, True])
def test_logged_during_the_call_attaches_after_hang_up(e, by_hand):
    a = e.agent()
    c = e.call(a, end=None, stored=False, by_hand=by_hand)
    d = e.deal(a, at=5)
    assert e.recs(d) == []
    c.ended_at = ago(1)
    e.db.commit()
    e.store(c)
    assert e.recs(d) == ids(c)


def test_calls_after_the_sale_are_not_attached(e):
    a = e.agent()
    c = e.call(a, start=100, end=90)
    d = e.deal(a, at=80)
    e.call(a, start=50, end=40)
    attach_to_deal(e.db, d)
    assert e.recs(d) == ids(c)


def test_household_shares_the_recordings(e):
    a, app_id = e.agent(), uuid.uuid4()
    c = e.call(a, OTHER, start=500, end=490)
    first = e.deal(a, at=1, application_id=app_id)
    second = e.deal(a, "305-555-0888", application_id=app_id)
    assert e.recs(first) == e.recs(second) == ids(c)


def test_different_number_uses_the_call_just_finished(e):
    a = e.agent()
    c = e.call(a, OTHER, start=30, end=5)
    assert e.recs(e.deal(a)) == ids(c)


def test_different_number_while_still_on_the_call(e):
    a = e.agent()
    c = e.call(a, OTHER, end=None, stored=False)
    d = e.deal(a, at=5)
    c.ended_at = ago(1)
    e.db.commit()
    e.store(c)
    assert e.recs(d) == ids(c)


def test_backup_never_takes_someone_elses_call(e):
    a, b = e.agent(), e.agent()
    e.call(a, OTHER, start=60, end=30)                                    # too long ago
    assert e.recs(e.deal(a)) == []
    e.call(b, OTHER, start=20, end=5, disposition="NOT_INTERESTED")       # not a sale
    assert e.recs(e.deal(b)) == []
    c = e.agent()
    own = e.call(c, OTHER, start=20, end=5)
    assert str(own.recording_id) in e.recs(e.deal(c, "3055550888", at=3))
    assert e.recs(e.deal(c, "3055550999")) == []                          # that call is another sale's


def test_uploads_are_kept_and_a_corrected_phone_rematches(e):
    a = e.agent()
    wrong, right = e.call(a, OTHER, start=900, end=890), e.call(a, start=800, end=790)
    up = DealRecording(tenant_id=e.tenant, filename="up.mp3", data=b"x")
    e.db.add(up)
    e.db.flush()
    d = e.deal(a, OTHER, recording_id=up.id, recording_ids=[str(up.id)])
    assert e.recs(d) == [str(up.id), *ids(wrong)]
    d.customer_phone = PHONE
    e.db.commit()
    attach_to_deal(e.db, d)
    assert e.recs(d) == [str(up.id), *ids(right)]


def test_no_call_no_phone_still_saves(e):
    a = e.agent()
    assert e.recs(e.deal(a)) == []
    assert e.recs(e.deal(a, None)) == []
