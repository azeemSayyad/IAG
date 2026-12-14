"""Meetings on Google Meet (Stan, 2026-12-03). Local Postgres, rolled back."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

from app.meetings import router as r
from app.models.meeting import Meeting
from app.models.notification import Notification

LINK = "https://meet.google.com/abc-defg-hij"


@pytest.mark.parametrize("raw", [LINK, "meet.google.com/abc-defg-hij", "http://meet.google.com/abc-defg-hij/?authuser=1"])
def test_link_ok(raw):
    assert r.clean_link(raw) == LINK


@pytest.mark.parametrize("raw", [
    "", "javascript:alert(1)", "https://evil.com/abc-defg-hij", "https://meet.google.com.evil.com/abc-defg-hij",
    "https://meet.google.com@evil.com/abc-defg-hij", "https://meet.google.com/", "https://meet.google.com/new",
    "https://zoom.us/j/123", "https://[bad/abc-defg-hij", "https://meet.google.com/abc-defg-hij/\"><script>",
])
def test_link_refused(raw):
    with pytest.raises(ValueError):
        r.clean_link(raw)


def test_only_super_admin_manages():
    for route in r.router.routes:
        gated = any(d.call is r._require_owner for d in route.dependant.dependencies)
        open_gets = ("/meetings", "/meetings/reminders", "/meetings/open", "/meetings/{meeting_id}/zoom-join")
        assert gated == (route.path not in open_gets or route.methods != {"GET"}), route.path
    with pytest.raises(HTTPException):
        r._require_owner(SimpleNamespace(role="agent"))
    for role in ("super_admin", "head", "dev"):              # Head Manager manages too (2026-12-14)
        assert r._require_owner(SimpleNamespace(role=role)).role == role


@pytest.fixture
def e():
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from meetings limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="meetings-test")
    db.add(tenant)
    db.flush()
    tid = str(tenant.id)

    def user(role="agent"):
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name="A", last_name="T", role=role, status="active")
        db.add(u)
        db.commit()
        return u

    boss, ann, bob = user("super_admin"), user(), user()

    def body(start=60, **kw):
        return r.MeetingIn(**{"title": "Training", "link": LINK,
                              "starts_at": datetime.now(timezone.utc) + timedelta(minutes=start), **kw})

    def make(start=60, **kw):
        out = r.create_meeting(body(max(start, 0), **kw), BackgroundTasks(), db, tid, boss)
        m = db.get(Meeting, uuid.UUID(out["id"]))
        m.starts_at = datetime.now(timezone.utc) + timedelta(minutes=start)
        db.commit()
        return m

    yield SimpleNamespace(
        db=db, tid=tid, boss=boss, ann=ann, bob=bob, user=user, body=body, make=make,
        listed=lambda u: r.list_meetings(db, tid, u), reminded=lambda u: r.reminders(db, tid, u),
        notes=lambda u: [n.title for n in db.query(Notification).filter(Notification.user_id == u.id)
                         .order_by(Notification.created_at)],
        put=lambda m, b: r.update_meeting(m.id, b, BackgroundTasks(), db, tid, boss),
    )
    db.close()
    trans.rollback()
    conn.close()


def test_everyone_and_picked(e):
    e.make(title="All hands")
    e.make(title="Just Ann", user_ids=[e.ann.id])
    titles = lambda u: {m["title"] for m in e.listed(u)["upcoming"]}
    assert titles(e.ann) == titles(e.boss) == {"All hands", "Just Ann"}
    assert titles(e.bob) == {"All hands"}
    assert titles(e.user()) == {"All hands"}             # hired later
    assert "people" not in e.listed(e.ann)["upcoming"][0]
    assert e.notes(e.bob) == ["New meeting: All hands"]
    assert e.notes(e.boss) == []                         # not told about own meeting


def test_other_company_sees_nothing(e):
    e.make()
    assert r.list_meetings(e.db, str(uuid.uuid4()), e.boss)["upcoming"] == []


def test_bad_input(e):
    for kw in ({"user_ids": []}, {"user_ids": [uuid.uuid4()]}, {"start": -60}):
        with pytest.raises(HTTPException) as x:
            r.create_meeting(e.body(**kw), BackgroundTasks(), e.db, e.tid, e.boss)
        assert x.value.status_code == 422
    for kw in ({"title": "  "}, {"link": "https://zoom.us/j/1"}, {"starts_at": datetime(2030, 1, 1)}):
        with pytest.raises(ValidationError):
            e.body(**kw)


def test_reminder_window(e):
    m = e.make(start=11)
    assert e.reminded(e.ann) == []
    for start, shown in ((9, True), (-30, True), (-61, False)):
        m.starts_at = datetime.now(timezone.utc) + timedelta(minutes=start)
        e.db.commit()
        assert bool(e.reminded(e.ann)) is shown, start


def test_moves_to_past_by_itself_or_by_hand(e):
    m = e.make(start=-80)                                # 20 min over: still joinable
    assert e.listed(e.ann)["upcoming"][0]["live"]
    m.starts_at -= timedelta(minutes=11)
    e.db.commit()
    assert e.listed(e.ann)["past"] and not e.listed(e.ann)["upcoming"]
    n = e.make(start=-5)
    r.mark_done(n.id, BackgroundTasks(), e.db, e.tid, e.boss)
    assert len(e.listed(e.ann)["past"]) == 2 and e.reminded(e.ann) == []
    with pytest.raises(HTTPException):
        e.put(n, e.body())
    with pytest.raises(HTTPException):                   # not started yet
        r.mark_done(e.make().id, BackgroundTasks(), e.db, e.tid, e.boss)


def test_edit_tells_the_right_people(e):
    m = e.make(user_ids=[e.ann.id])
    e.put(m, e.body(starts_at=m.starts_at, user_ids=[e.ann.id, e.bob.id]))
    assert e.notes(e.ann) == ["New meeting: Training"] and e.notes(e.bob) == ["New meeting: Training"]
    e.put(m, e.body(starts_at=m.starts_at, user_ids=[e.ann.id], link="https://meet.google.com/xxx-yyyy-zzz"))
    assert e.notes(e.ann)[-1] == "New meeting link: Training"
    assert e.notes(e.bob)[-1] == "You are no longer invited: Training"


def test_new_link_while_running(e):
    m = e.make(start=-55)                                # the free 60 minutes are nearly up
    e.put(m, e.body(starts_at=m.starts_at, link="https://meet.google.com/xxx-yyyy-zzz", minutes=120))
    assert e.reminded(e.ann)[0]["link"].endswith("xxx-yyyy-zzz")


def test_cancel(e):
    m = e.make(title="<b>Hi</b>")
    r.cancel_meeting(m.id, BackgroundTasks(), e.db, e.tid, e.boss)
    assert e.listed(e.boss)["upcoming"] == [] and e.notes(e.ann)[-1] == "Meeting cancelled: bHi/b"


def test_open_list_for_popup_and_badge(e):
    soon = e.make(start=5, title="Soon")
    e.make(start=120, title="Later", user_ids=[e.ann.id])
    opened = lambda u: {m["title"]: m for m in r.open_meetings(e.db, e.tid, u)}
    ann = opened(e.ann)
    assert set(ann) == {"Soon", "Later"} and set(opened(e.bob)) == {"Soon"}
    assert ann["Soon"]["remind"] and not ann["Later"]["remind"]
    assert ann["Soon"]["host"] == "A T" and ann["Soon"]["created_at"] and not ann["Soon"]["by_me"]
    assert opened(e.boss)["Soon"]["by_me"]               # creator gets no popup
    soon.ended_at = datetime.now(timezone.utc)            # done: off the badge
    e.db.commit()
    assert set(opened(e.ann)) == {"Later"}


@pytest.fixture
def fake_zoom(monkeypatch):
    calls = []
    monkeypatch.setattr(r.zoom, "ready", lambda: True)
    monkeypatch.setattr(r.zoom, "create", lambda t, st, mi: calls.append(("create", t, mi)) or
                        {"id": "81234567890", "password": "pw1", "join_url": "https://us05web.zoom.us/j/81234567890?pwd=x"})
    monkeypatch.setattr(r.zoom, "update", lambda i, t, st, mi: calls.append(("update", i, mi)))
    monkeypatch.setattr(r.zoom, "delete", lambda i: calls.append(("delete", i)))
    monkeypatch.setattr(r.zoom, "zak", lambda: "zak-token")
    monkeypatch.setattr(r.zoom.settings, "ZOOM_SDK_KEY", "sdkkey")
    monkeypatch.setattr(r.zoom.settings, "ZOOM_SDK_SECRET", "sdksecret")
    return calls


def test_zoom_body_needs_no_link():
    b = r.MeetingIn(title="T", provider="zoom", link="anything", starts_at=datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert b.link == ""
    with pytest.raises(ValidationError):                  # Meet still needs its link
        r.MeetingIn(title="T", starts_at=datetime(2030, 1, 1, tzinfo=timezone.utc))


def test_zoom_not_set_up(e, monkeypatch):
    monkeypatch.setattr(r.zoom, "ready", lambda: False)
    with pytest.raises(HTTPException) as x:
        r.create_meeting(e.body(provider="zoom"), BackgroundTasks(), e.db, e.tid, e.boss)
    assert x.value.status_code == 503
    assert e.listed(e.boss)["zoom_ready"] is False


def test_zoom_meeting(e, fake_zoom):
    import jwt
    m = e.make(provider="zoom", user_ids=[e.ann.id])
    assert m.zoom_meeting_id == "81234567890" and m.link.startswith("https://us05web.zoom.us/j/")
    row = e.listed(e.ann)["upcoming"][0]
    assert row["provider"] == "zoom" and row["join_url"] == f"/sms/#/meetings?join={m.id}"
    assert e.listed(e.boss)["zoom_ready"] and not e.listed(e.ann)["zoom_ready"]

    ann = r.zoom_join(m.id, e.db, e.tid, e.ann)
    assert ann["meeting_number"] == "81234567890" and ann["password"] == "pw1" and ann["zak"] == ""
    claims = jwt.decode(ann["signature"], "sdksecret", algorithms=["HS256"])
    assert claims["appKey"] == "sdkkey" and claims["mn"] == "81234567890" and claims["role"] == 0
    guest = r.zoom_join(m.id, e.db, e.tid, e.boss, guest=True)   # our Zoom host is busy elsewhere
    assert guest["zak"] == "" and jwt.decode(guest["signature"], "sdksecret", algorithms=["HS256"])["role"] == 0
    head = r.zoom_join(m.id, e.db, e.tid, e.user("head"))            # not invited, but a manager
    assert head["zak"] == "zak-token"
    assert e.listed(e.user("head"))["can_manage"]
    boss = r.zoom_join(m.id, e.db, e.tid, e.boss)
    assert boss["zak"] == "zak-token" and jwt.decode(boss["signature"], "sdksecret", algorithms=["HS256"])["role"] == 1
    with pytest.raises(HTTPException) as x:              # not invited
        r.zoom_join(m.id, e.db, e.tid, e.bob)
    assert x.value.status_code == 404

    e.put(m, e.body(provider="zoom", starts_at=m.starts_at, user_ids=[e.ann.id], minutes=30))
    assert fake_zoom[-1] == ("update", "81234567890", 30) and m.link.startswith("https://us05web")
    with pytest.raises(HTTPException) as x:              # no switching to Meet
        e.put(m, e.body(starts_at=m.starts_at, user_ids=[e.ann.id]))
    assert x.value.status_code == 422
    r.cancel_meeting(m.id, BackgroundTasks(), e.db, e.tid, e.boss)
    assert fake_zoom[-1] == ("delete", "81234567890")


def test_zoom_join_refused_when_over_or_meet(e, fake_zoom):
    meet = e.make()
    with pytest.raises(HTTPException):
        r.zoom_join(meet.id, e.db, e.tid, e.boss)
    z = e.make(provider="zoom", start=-200)
    with pytest.raises(HTTPException) as x:
        r.zoom_join(z.id, e.db, e.tid, e.ann)
    assert x.value.status_code == 409
