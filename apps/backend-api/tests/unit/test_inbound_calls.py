"""Inbound calls (Auto Dialer) — who a client calling our number reaches.

Against the local Postgres (rolled back), the real routing code
(app/voice_dialer/inbound.py), with Telnyx replaced by a recorder:
closed hours, owner free / busy / away, nobody free, nobody taking calls,
Do-Not-Call, a held caller served when an agent frees up, press 1 = callback.
"""
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.voice_dialer import inbound, service


def _db_or_skip():
    try:
        from sqlalchemy import text
        from app.core.database import engine

        conn = engine.connect()
        conn.execute(text("select 1 from voice_client_owners limit 1"))
        conn.rollback()
        return conn
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres with the dialer tables not available: {exc}")


@pytest.fixture
def env(monkeypatch):
    from sqlalchemy.orm import Session

    from app.models.tenant import Tenant
    from app.models.user import User

    conn = _db_or_skip()
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")

    transfers, hangups = [], []
    monkeypatch.setattr(service.telnyx, "transfer", lambda leg, script: transfers.append(leg) or True)
    monkeypatch.setattr(service.telnyx, "hangup", lambda leg: hangups.append(leg) or True)

    tenant = Tenant(name="inbound-call-test")
    db.add(tenant)
    db.flush()
    tid = str(tenant.id)

    def agent(name, *, ready=True, status="AVAILABLE", line=True, role="agent"):
        from app.models.sms import SmsQueueAgent

        u = User(tenant_id=tenant.id, email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@t.test", password_hash="x",
                 first_name=name, last_name="T", role=role, status="active")
        db.add(u)
        db.flush()
        a = SmsQueueAgent(tenant_id=tenant.id, user_id=u.id, status=status, voice_ready=ready,
                          voice_leg_uuid=("leg-" + name) if line else None,
                          voice_line_at=datetime.now(timezone.utc) if line else None,
                          last_active_at=datetime.now(timezone.utc))
        db.add(a)
        db.flush()
        return u, a

    s = service.get_settings(db, tid)
    s.hours_enabled = False
    db.flush()
    ns = SimpleNamespace(db=db, tenant=tid, agent=agent, settings=s, transfers=transfers, hangups=hangups)
    try:
        yield ns
    finally:
        db.close()
        trans.rollback()
        conn.close()


PHONE = "+13055550777"


def _call(e, phone=PHONE):
    script, events = inbound.on_call(e.db, e.tenant, phone, "+15610000001", "leg-caller-" + uuid.uuid4().hex[:6])
    from app.models.sms import VoiceCallAttempt

    att = (e.db.query(VoiceCallAttempt).filter(VoiceCallAttempt.tenant_id == e.tenant, VoiceCallAttempt.phone_number == phone)
           .order_by(VoiceCallAttempt.created_at.desc()).first())
    return script, events, att


def _said(script) -> str:
    return " ".join(str(step.get("text", "")) for step in script).lower()


def test_closed_hours_play_the_closed_message(env):
    env.settings.hours_enabled = True
    env.settings.open_days = ""  # closed every day
    env.agent("Amy")
    script, events, att = _call(env)
    assert att.status == "MISSED" and att.error == "closed"
    assert events == [] and script


def test_owner_free_gets_the_call(env):
    amy, _ = env.agent("Amy")
    bob, _ = env.agent("Bob")
    inbound.set_owner(env.db, env.tenant, PHONE, bob.id, source="admin")
    env.db.commit()
    script, events, att = _call(env)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(bob.id)
    assert any(e["event"] == "voice:connected" and e["to"] == "user" and e["id"] == str(bob.id) for e in events)
    assert "leg-Bob" in env.transfers and script  # Bob's line joins, the caller's script bridges


def test_owner_busy_caller_holds_for_them(env):
    amy, _ = env.agent("Amy", status="ON_CALL")          # taking calls, on a call
    inbound.set_owner(env.db, env.tenant, PHONE, amy.id, source="admin")
    env.agent("Bob")                                       # free, but the owner wins while she's only busy
    env.db.commit()
    assert inbound.owner_state(env.db, env.tenant, amy.id) == "busy"
    script, events, att = _call(env)
    assert att.status == "HOLDING" and str(att.hold_for_user_id) == str(amy.id) and script


def test_owner_away_next_free_agent_takes_it(env):
    amy, _ = env.agent("Amy", ready=False)                # not taking calls
    bob, _ = env.agent("Bob")
    inbound.set_owner(env.db, env.tenant, PHONE, amy.id, source="admin")
    env.db.commit()
    _, _, att = _call(env)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(bob.id)
    # Whoever talked to them becomes the owner.
    assert str(inbound.owner_for(env.db, env.tenant, PHONE)) == str(bob.id)


def test_nobody_taking_calls_schedules_a_callback(env):
    env.agent("Amy", ready=False)
    script, _, att = _call(env)
    assert att.status != "HOLDING" and att.status != "CONNECTED"
    assert "call you back" in _said(script) or "call back" in _said(script)


def test_do_not_call_caller_is_not_connected(env):
    from app.sms_queue.services import queue_service as qs

    env.agent("Amy")
    qs.add_to_dnc(env.db, env.tenant, PHONE, "OPTED_OUT")
    env.db.commit()
    _, _, att = _call(env)
    assert att.status == "MISSED" and env.transfers == []


def test_held_caller_is_served_when_an_agent_frees_up(env):
    amy, a = env.agent("Amy", status="ON_CALL")
    env.db.commit()
    _, _, att = _call(env)
    assert att.status == "HOLDING" and att.hold_for_user_id is None  # nobody owns them, nobody free
    a.status = "AVAILABLE"
    env.db.commit()
    inbound.serve_holding(env.db, env.tenant, env.settings)
    env.db.refresh(att)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(amy.id)
    assert att.call_uuid in env.transfers  # the caller is transferred into the call


def test_press_1_on_hold_means_call_me_back(env):
    env.agent("Amy", status="ON_CALL")
    env.db.commit()
    _, _, att = _call(env)
    assert att.status == "HOLDING"
    script, _ = inbound.on_hold_input(env.db, att, "1")
    env.db.refresh(att)
    assert att.status != "HOLDING" and script


def test_auto_dialer_mode_never_offered_a_pool_lead(env):
    """One system at a time (owner, 2026-11-17): an agent in "Auto dialer" mode
    (voice_ready) is never offered a pool lead — even with the dialer OFF — and
    joining "SMS leads" switches them back to the pool."""
    from app.models.sms import SmsLead
    from app.sms_queue.services import queue_service as qs

    env.settings.enabled = False
    u, a = env.agent("Dina", ready=True, line=False)
    lead = SmsLead(tenant_id=env.tenant, phone_number="+13055550901", status="QUEUED", priority="HOT")
    env.db.add(lead)
    env.db.flush()

    qs._try_assign(env.db, env.tenant)
    assert lead.status == "QUEUED" and lead.assigned_agent_id is None

    qs.join(env.db, env.tenant, str(u.id))  # picks "SMS leads"
    assert a.voice_ready is False
    assert lead.status == "ASSIGNED" and str(lead.assigned_agent_id) == str(u.id)


def _lead_with(e, user, agent_row, phone=PHONE):
    """A lead the agent still holds: their call ended, the result isn't set yet."""
    from app.models.sms import SmsLead

    lead = SmsLead(tenant_id=e.tenant, phone_number=phone, customer_name="Callback Client", source="REPLY",
                   priority="HOT", status="IN_PROGRESS", assigned_agent_id=user.id, message_count=0)
    e.db.add(lead)
    e.db.flush()
    agent_row.status = "ON_CALL"
    agent_row.current_lead_id = lead.id
    e.db.commit()
    return lead


def test_calling_back_before_the_result_is_set_reaches_their_agent(env):
    # Seen live 2026-11-18: client dropped after 4 s, called straight back and
    # heard "all of our agents are busy" while their agent sat free on the line.
    amy, amy_row = env.agent("Amy")
    lead = _lead_with(env, amy, amy_row)
    script, events, att = _call(env)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(amy.id)
    assert att.sms_lead_id == lead.id
    assert "leg-Amy" in env.transfers and "busy" not in _said(script)
    assert any(e["event"] == "voice:connected" and e["id"] == str(amy.id) for e in events)


def test_calling_back_while_their_agent_is_offline_is_missed(env):
    amy, amy_row = env.agent("Amy", ready=False)
    env.agent("Bob")  # someone else free must NOT take a lead Amy still holds
    _lead_with(env, amy, amy_row)
    script, _, att = _call(env)
    assert att.status == "MISSED" and "still with an agent" in (att.error or "")
    assert env.transfers == [] and "busy" in _said(script)


def test_calling_back_while_their_agent_talks_to_someone_else_is_missed(env):
    from app.models.sms import VoiceCallAttempt

    amy, amy_row = env.agent("Amy")
    _lead_with(env, amy, amy_row)
    env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550999", direction="outbound",
                                status="CONNECTED", agent_user_id=amy.id))
    env.db.commit()
    _, _, att = _call(env)
    assert att.status == "MISSED" and env.transfers == []


def test_is_callback_marks_lead_popup(env):
    """Popup says CALL-BACK when they rang us, or we're calling back someone who
    answered an earlier call but never reached an agent (Stan, 2026-12-01)."""
    from datetime import timedelta

    from app.models.sms import SmsLead, VoiceCallAttempt

    db = env.db
    lead = SmsLead(tenant_id=env.tenant, phone_number=PHONE, customer_name="Cb Test", source="REPLY",
                   priority="HOT", status="IN_PROGRESS", message_count=0)
    db.add(lead)
    db.flush()
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)

    def att(**kw):
        a = VoiceCallAttempt(tenant_id=env.tenant, sms_lead_id=lead.id, phone_number=PHONE, **kw)
        db.add(a)
        db.flush()
        return a

    first = att(direction="outbound", status="CONNECTED", created_at=t0)
    assert service.is_callback(db, first) is False            # first call = not a call-back
    assert service.is_callback(db, att(direction="inbound", status="CONNECTED")) is True
    # voicemail earlier (no person) -> still not a call-back
    att(direction="outbound", status="COMPLETED", created_at=t0 + timedelta(minutes=1))
    assert service.is_callback(db, att(direction="outbound", status="CONNECTED",
                                       created_at=t0 + timedelta(minutes=2))) is False
    # a person answered but never reached an agent -> the next dial is a call-back
    att(direction="outbound", status="ABANDONED", human_at=t0, created_at=t0 + timedelta(minutes=3))
    assert service.is_callback(db, att(direction="outbound", status="CONNECTED",
                                       created_at=t0 + timedelta(minutes=4))) is True
    assert service.is_callback(db, None) is False


# ---------------------------------------------------------------- admin actions (Auto Dialer page)
# Stan, 2026-12-04: the admin can end a live call and log an agent out; Listen
# vanished on long calls because Live calls only looked at the 30 newest attempts.

def _admin(e):
    from app.models.user import User

    u = User(tenant_id=uuid.UUID(e.tenant), email=f"boss-{uuid.uuid4().hex[:6]}@t.test", password_hash="x",
             first_name="Stan", last_name="L", role="super_admin", status="active")
    e.db.add(u)
    e.db.flush()
    return u


def test_a_long_call_stays_in_live_calls_after_many_newer_dials(env):
    from datetime import timedelta

    from app.models.sms import VoiceCallAttempt

    env.agent("Amy")
    _, _, att = _call(env)
    assert att.status == "CONNECTED"
    att.created_at = datetime.now(timezone.utc) - timedelta(minutes=20)   # a long call
    for i in range(40):                                                   # the Power Dialer kept dialing
        env.db.add(VoiceCallAttempt(tenant_id=uuid.UUID(env.tenant), phone_number=f"+1305555{i:04d}",
                                    status="NO_ANSWER"))
    env.db.commit()
    ov = service.overview(env.db, env.tenant)
    assert str(att.id) not in {r["id"] for r in ov["recent"]}            # the old list lost it…
    live = [r for r in ov["live"] if r["id"] == str(att.id)]
    assert live and live[0]["status"] == "CONNECTED"                      # …the live list keeps it
    assert all(r["status"] in service.LIVE_STATUSES for r in ov["live"])


def test_admin_hangup_ends_the_call_like_the_agents_hang_up(env, monkeypatch):
    monkeypatch.setattr(service.telnyx, "simulating", lambda: False)
    env.agent("Amy")
    _, _, att = _call(env)
    out, _ = service.admin_hangup(env.db, env.tenant, str(att.id))
    assert out == {"ok": True} and att.call_uuid in env.hangups
    # The carrier's "completed" event closes it, exactly as after the agent's own Hang up.
    assert att.status == "CONNECTED"
    with pytest.raises(ValueError, match="not_found"):
        service.admin_hangup(env.db, env.tenant, str(uuid.uuid4()))


def test_admin_hangup_closes_a_call_the_carrier_no_longer_has(env, monkeypatch):
    monkeypatch.setattr(service.telnyx, "simulating", lambda: False)

    def gone(leg):
        raise service.telnyx.TelnyxError("call not found")

    env.agent("Amy")
    _, _, att = _call(env)
    monkeypatch.setattr(service.telnyx, "hangup", gone)
    out, _ = service.admin_hangup(env.db, env.tenant, str(att.id))
    assert out["closed"] and att.status == "COMPLETED" and att.ended_at is not None
    with pytest.raises(ValueError, match="already ended"):
        service.admin_hangup(env.db, env.tenant, str(att.id))


def test_admin_logout_signs_the_agent_out_of_the_portal_with_a_message(env):
    """Stan, 2026-12-10: Log out = out of the WHOLE portal, they sign in again."""
    import time

    from app.core.security import create_access_token, decode_token, signed_out
    from app.models.notification import Notification
    from app.voice_dialer import signout

    amy, a = env.agent("Amy")
    boss = _admin(env)
    before = decode_token(create_access_token({"sub": str(amy.id)}))
    assert not signed_out(before, amy)
    out, events = signout.request_logout(env.db, env.tenant, boss, str(amy.id), "  Please take your\nbreak now  ")
    env.db.refresh(a)
    env.db.refresh(amy)
    assert out["ok"] and out["pending"] is False and a.status == "OFFLINE" and a.voice_ready is False
    assert "leg-Amy" in env.hangups and a.voice_leg_uuid is None          # their phone line closed
    assert amy.signed_out_at is not None and signed_out(before, amy)      # old sign-in refused
    assert signed_out({"sub": str(amy.id)}, amy)                           # a token from before 097 too
    time.sleep(0.01)
    assert not signed_out(decode_token(create_access_token({"sub": str(amy.id)})), amy)   # signing in again works
    told = [e for e in events if e["event"] == "auth:signed_out"]
    assert told and told[0]["id"] == str(amy.id) and told[0]["to"] == "agent"
    assert told[0]["data"] == {"by": "Stan L", "message": "Please take your break now"}
    n = env.db.query(Notification).filter(Notification.user_id == amy.id).one()
    assert "Stan L logged you out" in n.title and n.body == "Please take your break now"


def test_admin_logout_on_a_call_waits_for_the_call_and_its_result(env):
    from app.voice_dialer import signout

    amy, a = env.agent("Amy")
    boss = _admin(env)
    _, _, att = _call(env)
    assert str(att.agent_user_id) == str(amy.id)
    out, events = signout.request_logout(env.db, env.tenant, boss, str(amy.id), "")
    env.db.refresh(a)
    assert out["pending"] is True and a.logout_pending_at is not None and a.status != "OFFLINE"
    assert not [e for e in events if e["event"] == "auth:signed_out"]       # nobody cut off by surprise
    assert att.status == "CONNECTED" and att.call_uuid not in env.hangups
    signout.sweep(env.db, env.tenant)                                       # still on the call
    env.db.refresh(a)
    assert a.logout_pending_at is not None and amy.signed_out_at is None

    # Call over, result not saved yet (lead held / ON_CALL) -> still waiting.
    att.status = "COMPLETED"
    a.status = "ON_CALL"
    env.db.commit()
    signout.sweep(env.db, env.tenant)
    env.db.refresh(a)
    assert a.logout_pending_at is not None and amy.signed_out_at is None

    # Result saved -> signed out on the next sweep (dialer tick).
    a.status = "AVAILABLE"
    a.current_lead_id = None
    env.db.commit()
    events = signout.sweep(env.db, env.tenant)
    env.db.refresh(a)
    env.db.refresh(amy)
    assert a.logout_pending_at is None and a.status == "OFFLINE" and amy.signed_out_at is not None
    assert [e["data"]["by"] for e in events if e["event"] == "auth:signed_out"] == ["Stan L"]


def test_force_logout_hangs_up_the_call_and_signs_out_now(env):
    """Stan, 2026-12-15: a force log out works even mid-call."""
    from app.voice_dialer import signout

    amy, a = env.agent("Amy")
    boss = _admin(env)
    _, _, att = _call(env)
    signout.request_logout(env.db, env.tenant, boss, str(amy.id), "")          # a plain one waits first
    out, events = signout.request_logout(env.db, env.tenant, boss, str(amy.id), "Shift over", force=True)
    env.db.refresh(a)
    env.db.refresh(amy)
    assert out["pending"] is False and out["forced"] is True and "hung up" in out["message"]
    assert att.call_uuid in env.hangups                                       # the call was cut
    assert a.status == "OFFLINE" and a.logout_pending_at is None and amy.signed_out_at is not None
    assert [e["data"]["message"] for e in events if e["event"] == "auth:signed_out"] == ["Shift over"]


def test_admin_logout_cancel_and_refusals(env):
    from app.voice_dialer import signout

    amy, a = env.agent("Amy")
    boss = _admin(env)
    _call(env)
    signout.request_logout(env.db, env.tenant, boss, str(amy.id), None)
    signout.cancel_logout(env.db, env.tenant, str(amy.id))
    env.db.refresh(a)
    assert a.logout_pending_at is None
    with pytest.raises(signout.SignoutError, match="Not found"):
        signout.request_logout(env.db, env.tenant, boss, "not-a-uuid", None)
    with pytest.raises(signout.SignoutError, match="yourself"):
        signout.request_logout(env.db, env.tenant, boss, str(boss.id), None)


def test_leads_or_dialer_turned_off_per_agent(env):
    """Stan, 2026-12-10: an admin turns Leads or Dialer off for an agent (or keeps both),
    just for today or until changed."""
    from datetime import timedelta

    from app.sms_queue.services import queue_service as qs
    from app.voice_dialer import signout

    amy, a = env.agent("Amy")                       # on the Dialer, waiting, line open
    boss = _admin(env)
    out, _ = signout.set_work_allowed(env.db, env.tenant, boss, str(amy.id), "sms", today_only=True)
    env.db.refresh(a)
    assert out["allowed"] == "sms" and out["until"] and a.work_allowed_until > datetime.now(timezone.utc)
    assert a.status == "OFFLINE" and a.voice_ready is False                # idle on a system turned off
    with pytest.raises(PermissionError):
        service.set_ready(env.db, env.tenant, str(amy.id), True)
    qs.join(env.db, env.tenant, str(amy.id))                               # Leads still fine
    assert qs.get_status(env.db, env.tenant, str(amy.id))["work_allowed"] == "sms"

    # "Just today" is over -> both again.
    a.work_allowed_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    env.db.commit()
    assert qs.allowed_work(a) == "both"
    signout.sweep(env.db, env.tenant)
    env.db.refresh(a)
    assert a.work_allowed == "both" and a.work_allowed_until is None

    # Dialer only, until changed: Join (pool) refused.
    out, _ = signout.set_work_allowed(env.db, env.tenant, boss, str(amy.id), "dialer")
    assert out["until"] is None
    data, _ = qs.join(env.db, env.tenant, str(amy.id))
    assert data["blocked"] == "not_allowed"
    with pytest.raises(signout.SignoutError):
        signout.set_work_allowed(env.db, env.tenant, boss, str(amy.id), "nope")


# ---- Stan, 2026-12-05: live people cut off as voicemail / sold clients called -------------------

def test_auto_dialer_never_cuts_a_call_the_agent_is_on(env, monkeypatch):
    from datetime import timedelta

    from app.models.sms import VoiceCallAttempt

    monkeypatch.setattr(service.settings, "VOICE_MACHINE_DETECTION", True)
    amy, _ = env.agent("Amy", status="ON_CALL")
    now = datetime.now(timezone.utc)
    att = VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550902", direction="outbound",
                           status="CONNECTED", call_uuid="leg-cust-1", agent_user_id=amy.id,
                           answered_at=now - timedelta(seconds=6), connected_at=now - timedelta(seconds=5))
    env.db.add(att)
    env.db.flush()
    service.on_call_event(env.db, att, {"status": "machine", "uuid": "leg-cust-1"})
    assert att.status == "CONNECTED" and "leg-cust-1" not in env.hangups
    assert service.early_voicemail(att, now - timedelta(seconds=3))        # first 3 s: still dropped


def test_pool_never_offers_a_sold_number(env):
    from app.models.sms import SmsLead, VoiceCallAttempt
    from app.sms_queue.services import queue_service as qs

    sold = SmsLead(tenant_id=env.tenant, phone_number="+13055550903", status="QUEUED", priority="HOT")
    env.db.add(sold)
    env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550903", direction="outbound",
                                status="COMPLETED", disposition="SALE"))
    env.db.flush()
    assert qs._next_queued_lead(env.db, env.tenant) is None
    assert sold.status == "DISPOSITIONED" and sold.disposition == "ALREADY_SOLD"


# ---- Stan's voicemail PDF (2026-12-10): no call reaches an agent until "person" ----------------

def _auto_call(env, phone):
    from app.models.sms import SmsLead, VoiceCallAttempt

    lead = SmsLead(tenant_id=env.tenant, phone_number=phone, status="DIALING", priority="HOT")
    env.db.add(lead)
    env.db.flush()
    att = VoiceCallAttempt(tenant_id=env.tenant, sms_lead_id=lead.id, phone_number=phone,
                           direction="outbound", status="RINGING", call_uuid="leg-gate-" + phone[-4:])
    env.db.add(att)
    env.db.flush()
    return lead, att


def test_auto_dialer_gate_holds_until_a_person_is_confirmed(env, monkeypatch):
    from app.voice_dialer import webhooks

    monkeypatch.setattr(service.settings, "VOICE_HUMAN_GATE", True)
    amy, _ = env.agent("Amy")
    lead, att = _auto_call(env, "+13055550911")
    script, _ = webhooks.answer(env.db, {"uuid": att.call_uuid}, {"leg": "customer", "a": str(att.id)})
    assert [s["action"] for s in script] == ["pause", "redirect"] and "w=1" in script[1]["url"]
    assert att.status == "ANSWERED" and att.agent_user_id is None
    service.on_call_event(env.db, att, {"status": "human", "uuid": att.call_uuid})
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(amy.id)
    assert service.card_wait(att) == 0                                 # confirmed: card at once


def test_auto_dialer_gate_drops_no_verdict_and_unknown(env, monkeypatch):
    from datetime import timedelta

    from app.voice_dialer import webhooks

    monkeypatch.setattr(service.settings, "VOICE_HUMAN_GATE", True)
    env.agent("Amy")
    lead, att = _auto_call(env, "+13055550912")
    att.answered_at = datetime.now(timezone.utc) - timedelta(seconds=6)
    env.db.flush()
    script, _ = webhooks.answer(env.db, {"uuid": att.call_uuid}, {"leg": "customer", "a": str(att.id), "w": "1"})
    assert script == [] and att.status == "MACHINE" and att.agent_user_id is None
    assert att.error == "no person confirmed" and lead.status != "IN_PROGRESS"

    lead2, att2 = _auto_call(env, "+13055550913")
    service.on_call_event(env.db, att2, {"status": "unknown", "uuid": att2.call_uuid})
    assert att2.status == "MACHINE" and att2.agent_user_id is None and att2.call_uuid in env.hangups


# ---- One tab holds the line (2026-12-16) ---------------------------------------------
# Two tabs of one agent each opened the line and hung the other's up every ~4 s:
# calls reached the agent with no audio. The line now belongs to one tab.

def test_line_belongs_to_one_tab(env, monkeypatch):
    rung = []
    monkeypatch.setattr(service.carrier, "dial_browser", lambda uid, answer_url, event_url: rung.append(answer_url))
    u, a = env.agent("Tab", line=False)
    uid = str(u.id)

    # Tab A opens the line: rung with its tab id, the answer takes the line.
    service.open_line(env.db, env.tenant, uid, "tab-A")
    assert "t=tab-A" in rung[-1] and "x=1" not in rung[-1]
    service.on_agent_line(env.db, uid, "leg-1", tab="tab-A")
    assert a.voice_leg_uuid == "leg-1" and a.voice_line_tab == "tab-A"

    # Tab B is refused before anything rings, and A's line is left alone.
    with pytest.raises(ValueError, match=service.LINE_ELSEWHERE):
        service.open_line(env.db, env.tenant, uid, "tab-B")
    assert len(rung) == 1
    # A ring for B that reached us anyway (both opened at once) is refused too.
    script, _ = service.on_agent_line(env.db, uid, "leg-2", tab="tab-B")
    assert "another tab" in script[0]["text"]
    assert a.voice_leg_uuid == "leg-1" and "leg-1" not in env.hangups

    # Tab A reconnecting is fine (its old leg is hung up).
    service.on_agent_line(env.db, uid, "leg-3", tab="tab-A")
    assert a.voice_leg_uuid == "leg-3" and "leg-1" in env.hangups

    # "Use this tab" in B takes it over: A's leg is hung up, B holds the line.
    service.open_line(env.db, env.tenant, uid, "tab-B", take=True)
    assert "t=tab-B" in rung[-1] and "x=1" in rung[-1]
    service.on_agent_line(env.db, uid, "leg-4", tab="tab-B", take=True)
    assert a.voice_leg_uuid == "leg-4" and a.voice_line_tab == "tab-B" and "leg-3" in env.hangups

    # B's line ends: anyone may open it again.
    service.on_agent_line_ended(env.db, "leg-4")
    assert a.voice_line_tab is None
    service.open_line(env.db, env.tenant, uid, "tab-A")
    assert "t=tab-A" in rung[-1]


def test_line_without_tab_id_keeps_old_rule(env, monkeypatch):
    """A page from before this change sends no tab id: the newest still takes the line."""
    monkeypatch.setattr(service.carrier, "dial_browser", lambda *a, **k: None)
    u, a = env.agent("Old", line=False)
    uid = str(u.id)
    service.on_agent_line(env.db, uid, "leg-1", tab="tab-A")
    service.open_line(env.db, env.tenant, uid, None)            # no error
    service.on_agent_line(env.db, uid, "leg-2")
    assert a.voice_leg_uuid == "leg-2" and "leg-1" in env.hangups
    assert service.line_elsewhere(a, "tab-A") is False          # no tab recorded = nobody "elsewhere"
