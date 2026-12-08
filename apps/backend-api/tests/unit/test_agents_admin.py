"""Agents page (Stan, 2026-12-06): live status, stats for a period, presence, and
listening to an agent at any time. Local Postgres, rolled back; Telnyx replaced by
recorders (the simulator path must not crash either)."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.agents_admin import router as r
from app.agents_admin import service as svc
from app.voice_dialer import monitor, service as vs, telnyx


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture
def e(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.tenant import Tenant

    try:
        conn = engine.connect()
        conn.execute(text("select agent_user_id from voice_monitors limit 1"))
        conn.execute(text("select 1 from user_presence limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres with migration 087 not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")

    transfers, hangups, rung = [], [], []
    monkeypatch.setattr(telnyx, "transfer", lambda leg, script: transfers.append((leg, script)))
    monkeypatch.setattr(telnyx, "hangup", lambda leg: hangups.append(leg))
    monkeypatch.setattr(telnyx, "available", lambda: True)
    monkeypatch.setattr(telnyx, "simulating", lambda: False)
    monkeypatch.setattr(telnyx, "dial_browser", lambda user_id, **kw: rung.append(user_id) or f"leg-mgr-{len(rung)}")

    tenant = Tenant(name="agents-page-test")
    db.add(tenant)
    db.flush()
    tid = str(tenant.id)

    def user(name, role="agent", *, status=None, ready=False, line=False, mode="yes"):
        from app.models.sms import SmsQueueAgent
        from app.models.user import User

        u = User(tenant_id=tenant.id, email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@t.test", password_hash="x",
                 first_name=name, last_name="T", role=role, status="active")
        db.add(u)
        db.flush()
        if status:
            db.add(SmsQueueAgent(tenant_id=tenant.id, user_id=u.id, status=status, voice_ready=ready, voice_mode=mode,
                                 voice_leg_uuid=("leg-" + name) if line else None, last_active_at=_now()))
        db.commit()
        return u

    def call(agent, status="CONNECTED", ago=60, length=None, **kw):
        from app.models.sms import VoiceCallAttempt

        start = _now() - timedelta(seconds=ago)
        att = VoiceCallAttempt(tenant_id=tid, phone_number="+13055550100", status=status, agent_user_id=agent.id,
                               created_at=start, connected_at=start,
                               ended_at=start + timedelta(seconds=length) if length else None, **kw)
        db.add(att)
        db.commit()
        return att

    boss = user("Boss", "super_admin")
    ns = SimpleNamespace(db=db, tenant=tid, user=user, call=call, boss=boss,
                         transfers=transfers, hangups=hangups, rung=rung)
    try:
        yield ns
    finally:
        db.close()
        trans.rollback()
        conn.close()


def test_only_super_admin_sees_the_page():
    for route in r.router.routes:
        gated = any(d.call in (r._require_owner, r._file_user) for d in route.dependant.dependencies)
        assert gated == (route.path != "/presence"), route.path
    with pytest.raises(HTTPException):
        r._require_owner(SimpleNamespace(role="agent"))
    assert r._require_owner(SimpleNamespace(role="dev")).role == "dev"
    assert r._require_owner(SimpleNamespace(role="head")).role == "head"        # Head Manager too
    with pytest.raises(HTTPException):
        r._require_owner(SimpleNamespace(role="manager"))


def test_everyone_but_me_with_legacy_roles(e):
    e.user("Amy")
    e.user("Hal", "head")
    gone = e.user("Old")
    gone.status = "suspended"
    e.db.commit()
    rows = svc.listing(e.db, e.tenant, e.boss)["agents"]
    names = {a["name"]: a for a in rows}
    assert set(names) == {"Amy T", "Hal T"}                  # not me, not disabled users
    assert names["Hal T"]["legacy"] and not names["Amy T"]["legacy"]
    assert names["Amy T"]["live"]["state"] == "offline"


def test_live_states(e):
    from app.models.sms import ManualCall, SmsAgentBreak, SmsLead, SmsQueueAgent

    on_call = e.user("Cal", status="ON_CALL", ready=True, line=True)
    e.call(on_call, ago=90)
    lead = SmsLead(tenant_id=e.tenant, phone_number="+13055550101", customer_name="Client X", accepted_at=_now())
    e.db.add(lead)
    e.db.flush()
    fin = e.user("Fin", status="ON_CALL", ready=True, line=True)
    e.db.query(SmsQueueAgent).filter_by(user_id=fin.id).one().current_lead_id = lead.id
    e.call(fin, status="COMPLETED", ago=200, length=100)
    pool = e.user("Poe", status="ON_CALL")
    e.db.query(SmsQueueAgent).filter_by(user_id=pool.id).one().current_lead_id = lead.id
    brk = e.user("Bea", status="AWAY")
    e.db.add(SmsAgentBreak(tenant_id=e.tenant, user_id=brk.id, reason="Lunch", started_at=_now() - timedelta(minutes=5)))
    man = e.user("Man", status="AVAILABLE")
    e.db.add(ManualCall(tenant_id=e.tenant, user_id=man.id, phone_number="+13055550102", status="ANSWERED",
                        app_leg_uuid="leg-x", answered_at=_now()))
    wait = e.user("Wes", status="AVAILABLE", ready=True, line=True, mode="cold")
    e.db.commit()

    live = svc.live_states(e.db, e.tenant, [on_call, fin, pool, brk, man, wait])
    assert live[on_call.id]["state"] == "on_call" and live[on_call.id]["call"]["kind"] == "auto"
    assert live[fin.id]["state"] == "finishing" and live[fin.id]["client"] == "Client X"
    assert live[pool.id]["state"] == "working"
    assert live[brk.id]["state"] == "break" and live[brk.id]["reason"] == "Lunch"
    assert live[man.id]["state"] == "on_call" and live[man.id]["call"]["kind"] == "manual"
    assert live[wait.id]["state"] == "waiting" and "Power Dialer" in live[wait.id]["label"]


def test_stats_for_the_period(e):
    from app.models.agent import Agent
    from app.models.compliance import Deal
    from app.models.sms import ManualCall, SmsAgentBreak

    amy = e.user("Amy", status="AVAILABLE")
    e.call(amy, status="COMPLETED", ago=600, length=120, disposition="SALE")
    e.call(amy, status="COMPLETED", ago=3 * 86400, length=300)          # long before today
    e.db.add(ManualCall(tenant_id=e.tenant, user_id=amy.id, phone_number="+13055550103", status="COMPLETED",
                        answered_at=_now(), ended_at=_now(), duration_seconds=30))
    e.db.add(ManualCall(tenant_id=e.tenant, user_id=amy.id, phone_number="+13055550104", status="NO_ANSWER"))
    e.db.add(SmsAgentBreak(tenant_id=e.tenant, user_id=amy.id, reason="Lunch",
                           started_at=_now() - timedelta(minutes=20), ended_at=_now() - timedelta(minutes=10)))
    ag = Agent(tenant_id=e.tenant, user_id=amy.id)
    e.db.add(ag)
    e.db.flush()
    e.db.add(Deal(tenant_id=e.tenant, agent_id=ag.id, carrier="Oscar", carrier_key="oscar", state="FL"))
    e.db.commit()

    _, start, end = svc.bounds("today", None, None)
    if _now() - timedelta(minutes=20) < start:                        # just after midnight Eastern
        pytest.skip("too close to the start of the Eastern day")
    st = svc.stats(e.db, e.tenant, [amy.id], start, end)[amy.id]
    assert st["calls"] == 3 and st["dialer_calls"] == 1 and st["manual_calls"] == 2
    assert st["talked"] == 2 and st["talk_seconds"] == 150
    assert st["deals"] == 1
    assert st["breaks"] == 1 and 590 <= st["break_seconds"] <= 610
    week = svc.stats(e.db, e.tenant, [amy.id], *svc.period_bounds("custom", (_now() - timedelta(days=5)).date().isoformat(),
                                                                       _now().date().isoformat()))[amy.id]
    assert week["dialer_calls"] == 2


def test_detail_lists_calls_and_breaks(e):
    amy = e.user("Amy", status="AVAILABLE")
    att = e.call(amy, status="COMPLETED", ago=300, length=60, disposition="APPOINTMENT_SET")
    out = svc.detail(e.db, e.tenant, e.boss, str(amy.id))
    assert out["agent"]["name"] == "Amy T"
    assert out["calls"][0]["id"] == str(att.id) and out["calls"][0]["talk_seconds"] == 60
    assert svc.detail(e.db, e.tenant, e.boss, str(e.boss.id)) is None      # not myself
    assert svc.detail(e.db, e.tenant, e.boss, "not-a-uuid") is None


def test_presence_beat(e):
    from app.models.presence import UserPresence

    amy = e.user("Amy")
    svc.beat(e.db, amy, "/sms/#/queue", "SMS Workspace", True)
    svc.beat(e.db, amy, "/dashboard.html", "Dashboard", False)    # a background tab doesn't take over
    p = e.db.get(UserPresence, amy.id)
    assert p.page == "/sms/#/queue" and p.visible
    svc.beat(e.db, amy, "/dashboard.html", "Dashboard", True)
    e.db.refresh(p)
    assert p.page == "/dashboard.html"
    row = {a["name"]: a for a in svc.listing(e.db, e.tenant, e.boss)["agents"]}["Amy T"]
    assert row["presence"]["on_portal"] and row["presence"]["page"] == "/dashboard.html"


# ---- Listen at any time ------------------------------------------------------------

def test_listen_refused_without_a_line(e):
    amy = e.user("Amy", status="AVAILABLE")                 # SMS leads mode: no headset line
    with pytest.raises(monitor.MonitorError) as exc:
        monitor.start_agent(e.db, e.tenant, e.boss, amy.id)
    assert "No phone line" in str(exc.value) and exc.value.status == 409
    with pytest.raises(monitor.MonitorError):
        monitor.start_agent(e.db, e.tenant, e.boss, e.boss.id)


def test_listen_between_calls_then_follow_the_call(e):
    amy = e.user("Amy", status="AVAILABLE", ready=True, line=True)
    data, _ = monitor.start_agent(e.db, e.tenant, e.boss, amy.id)
    assert data["status"] == "RINGING" and e.rung == [e.boss.id]
    m = monitor.find(e.db, data["id"])

    # The browser picks up: into Amy's own room, muted, then ask again when it ends.
    script = monitor.on_answer(e.db, {"uuid": "leg-mgr-1"}, m.id)
    assert script[0]["name"] == vs.conversation_name(amy.id) and script[0]["muted"] and not script[0]["endOnExit"]
    assert script[1]["action"] == "redirect" and f"sv={m.id}" in script[1]["url"]
    assert m.status == "LIVE" and m.attempt_id is None
    assert monitor.monitor_dict(e.db, m)["where"] == "line"
    xml = telnyx.to_texml(script)
    assert "<Redirect" in xml and 'muted="true"' in xml

    # Amy takes a call: her room ends, the redirect asks us again -> the call's room.
    att = e.call(amy)
    script = monitor.on_answer(e.db, {"uuid": "leg-mgr-1"}, m.id)
    assert script[0]["name"] == vs.call_room(att) and m.attempt_id == att.id
    assert monitor.listeners(e.db, [att.id])[att.id][0]["user_id"] == str(e.boss.id)

    # The call ends: the session isn't closed, it's moved back to Amy's room.
    att.status = "COMPLETED"
    monitor.end_for_attempts(e.db, [att.id])
    e.db.commit()
    assert m.status == "LIVE" and m.attempt_id is None and m.room == vs.conversation_name(amy.id)
    assert e.transfers and e.transfers[-1][0] == "leg-mgr-1"
    assert e.transfers[-1][1][0]["name"] == vs.conversation_name(amy.id)
    assert not e.hangups


def test_sweep_follows_and_closes_when_the_line_drops(e):
    from app.models.sms import SmsQueueAgent

    amy = e.user("Amy", status="AVAILABLE", ready=True, line=True)
    data, _ = monitor.start_agent(e.db, e.tenant, e.boss, amy.id)
    m = monitor.find(e.db, data["id"])
    monitor.on_answer(e.db, {"uuid": "leg-mgr-1"}, m.id)

    att = e.call(amy)
    monitor.sweep(e.db, e.tenant)
    assert m.room == vs.call_room(att) and e.transfers[-1][1][0]["name"] == vs.call_room(att)

    att.status = "COMPLETED"
    e.db.query(SmsQueueAgent).filter_by(user_id=amy.id).one().voice_leg_uuid = None
    e.db.commit()
    monitor.sweep(e.db, e.tenant)
    assert m.status == "ENDED" and "leg-mgr-1" in e.hangups


def test_plain_listen_in_still_ends_with_the_call(e):
    amy = e.user("Amy", status="ON_CALL", ready=True, line=True)
    att = e.call(amy)
    data, _ = monitor.start(e.db, e.tenant, e.boss, str(att.id))
    m = monitor.find(e.db, data["id"])
    monitor.on_answer(e.db, {"uuid": "leg-mgr-1"}, m.id)
    att.status = "COMPLETED"
    monitor.end_for_attempts(e.db, [att.id])
    e.db.commit()
    assert m.status == "ENDED"


def test_listen_in_the_simulator(e, monkeypatch):
    monkeypatch.setattr(telnyx, "simulating", lambda: True)
    amy = e.user("Amy", status="AVAILABLE", ready=True, line=True)
    data, _ = monitor.start_agent(e.db, e.tenant, e.boss, amy.id)
    assert data["status"] == "LIVE" and data["simulated"] and data["where"] == "line"


def test_talked_counts_only_real_conversations(e):
    """Stan, 2026-12-06: 760 'talked' counted every call put through, voicemails too."""
    amy = e.user("Amy", status="AVAILABLE")
    e.call(amy, status="COMPLETED", ago=900, length=240)                         # conversation
    e.call(amy, status="MACHINE", ago=800, length=3)                             # detector hung up
    e.call(amy, status="COMPLETED", ago=700, length=25, disposition="VOICEMAIL")  # agent marked it
    e.call(amy, status="COMPLETED", ago=600, length=8)                           # hung up on hello
    _, start, end = svc.bounds("today", None, None)
    if _now() - timedelta(minutes=20) < start:
        pytest.skip("too close to the start of the Eastern day")
    st = svc.stats(e.db, e.tenant, [amy.id], start, end)[amy.id]
    assert st["calls"] == 4 and st["talked"] == 1 and st["voicemails"] == 2 and st["short_calls"] == 1
    assert st["talk_seconds"] == 248                                             # voicemails left out


def test_a_break_left_open_counts_two_hours_at_most(e):
    from app.models.sms import SmsAgentBreak

    amy = e.user("Amy", status="AWAY")
    e.db.add(SmsAgentBreak(tenant_id=e.tenant, user_id=amy.id, reason="Lunch",
                           started_at=_now() - timedelta(days=3)))               # never ended
    e.db.add(SmsAgentBreak(tenant_id=e.tenant, user_id=amy.id, reason="Break",
                           started_at=_now() - timedelta(days=2, hours=10),
                           ended_at=_now() - timedelta(days=2)))                  # ended 10 h later
    e.db.commit()
    start, end = svc.period_bounds("custom", (_now() - timedelta(days=6)).date().isoformat(), _now().date().isoformat())
    st = svc.stats(e.db, e.tenant, [amy.id], start, end)[amy.id]
    assert st["breaks"] == 2 and st["break_seconds"] == 4 * 3600
    d = svc.detail(e.db, e.tenant, e.boss, amy.id, "custom", (_now() - timedelta(days=6)).date().isoformat(), _now().date().isoformat())
    assert all(b["capped"] and b["seconds"] == 7200 for b in d["breaks"])


def test_break_left_open_never_shows_on_a_working_agent(e):
    """Stan, 2026-12-09: "On break · 18h" on the Agents page for agents taking calls —
    they had gone Offline on break, and the break row stayed open."""
    from app.models.sms import SmsAgentBreak
    from app.sms_queue.services import queue_service as qs

    amy = e.user("Amy", status="AVAILABLE", ready=True, line=True, mode="cold")
    e.db.add(SmsAgentBreak(tenant_id=e.tenant, user_id=amy.id, reason="Other",
                           started_at=_now() - timedelta(hours=18)))           # left open
    e.db.commit()
    assert svc.live_states(e.db, e.tenant, [amy])[amy.id]["state"] == "waiting"
    qs.reap_stale_agents(e.db, e.tenant)                                     # every dialer tick
    assert qs._open_break(e.db, e.tenant, str(amy.id)) is None


def test_going_offline_or_joining_ends_the_break(e):
    from app.sms_queue.services import queue_service as qs

    amy = e.user("Amy", status="AVAILABLE")
    qs.start_break(e.db, e.tenant, str(amy.id), "Lunch")
    assert svc.live_states(e.db, e.tenant, [amy])[amy.id]["state"] == "break"
    qs.leave(e.db, e.tenant, str(amy.id))
    assert qs._open_break(e.db, e.tenant, str(amy.id)) is None
    qs.start_break(e.db, e.tenant, str(amy.id), "Lunch")
    qs.join(e.db, e.tenant, str(amy.id))
    assert qs._open_break(e.db, e.tenant, str(amy.id)) is None


# ---- hiring documents (Stan, 2026-12-07) -------------------------------------------------

def test_documents_upload_list_download_remove(e, monkeypatch):
    from app.agents_admin import documents as docs
    from app.agents_admin import router as rt
    from app.calls.s3_storage import s3_storage

    monkeypatch.setattr(s3_storage, "configured", lambda: False)   # stored inline
    amy = e.user("Amy")
    out = docs.save(e.db, e.tenant, e.boss, amy.id, [("offer letter.pdf", "application/pdf", b"%PDF-1"),
                                                     ("license.png", "image/png", b"png")])
    assert sorted(d["filename"] for d in out["documents"]) == ["license.png", "offer letter.pdf"]
    first = next(d for d in out["documents"] if d["filename"] == "offer letter.pdf")
    resp = rt._file_response(docs.open_file(e.db, e.tenant, first["id"]), download=True)
    assert resp.body == b"%PDF-1" and "attachment" in resp.headers["content-disposition"]
    assert docs.remove(e.db, e.tenant, first["id"])
    assert [d["filename"] for d in docs.listing(e.db, e.tenant, amy.id)["documents"]] == ["license.png"]
    assert docs.open_file(e.db, e.tenant, first["id"]) is None             # removed: no longer served
    with pytest.raises(ValueError, match="over 25 MB"):
        docs.save(e.db, e.tenant, e.boss, amy.id, [("big.pdf", "application/pdf", b"x" * (docs.MAX_BYTES + 1))])
    with pytest.raises(ValueError, match="empty"):
        docs.save(e.db, e.tenant, e.boss, amy.id, [("blank.pdf", "application/pdf", b"")])


def test_documents_include_the_onboarding_files(e):
    from app.agents_admin import documents as docs
    from app.models.hiree import HireeOnboarding, OnboardingDocument

    amy = e.user("Amy")
    key = f"hiree-onboarding/{uuid.uuid4()}/w9.pdf"
    e.db.add(OnboardingDocument(key=key, filename="w9.pdf", content_type="application/pdf", byte_size=3,
                                storage="db", data=b"W-9"))
    e.db.add(HireeOnboarding(tenant_id=e.tenant, full_legal_name="Amy T", email="amy@x.test", w9_key=key,
                             created_agent_user_id=amy.id, status="approved"))
    e.db.commit()
    onb = docs.listing(e.db, e.tenant, amy.id)["onboarding"]
    assert [(o["field"], o["label"], o["filename"]) for o in onb] == [("w9_key", "Signed W-9", "w9.pdf")]
    assert docs.open_onboarding(e.db, e.tenant, amy.id, "w9_key")[1] == b"W-9"
    assert docs.open_onboarding(e.db, e.tenant, amy.id, "password") is None   # only the known fields


def test_document_files_only_for_owner_and_head(e):
    from app.agents_admin import router as rt

    for role in ("super_admin", "head", "dev"):
        assert rt._file_user(SimpleNamespace(role=role)).role == role
    for role in ("agent", "manager", "tenant_admin"):
        with pytest.raises(HTTPException):
            rt._file_user(SimpleNamespace(role=role))
