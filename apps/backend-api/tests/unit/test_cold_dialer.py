"""Cold calling (app/cold_dialer) — the manager's "Dialer Logic" PDF, rule by rule.

Part 1: the pure rules (schedule.py), no database.
Part 2: the engine + call handling against the local Postgres (rolled back),
with Telnyx replaced by a recorder and the clock fixed at 10 am Eastern.
"""
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.cold_dialer import schedule

ET_10AM = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)   # Monday 10:00 am Eastern


# ---- Part 1: pure rules --------------------------------------------------------------------

def test_rule1_lines_per_agent_capped_at_5():
    assert schedule.lines_target(0, 2.0, 0) == 0               # nobody taking calls -> no dialing
    assert schedule.lines_target(1, 2.0, 0) == 2
    assert schedule.lines_target(2, 2.0, 0) == 4
    assert schedule.lines_target(3, 2.0, 0) == 5               # never more than 5
    assert schedule.lines_target(10, 5.0, 0) == 5


def test_rules_8_10_11_queue_controls_lines():
    assert schedule.lines_target(4, 2.0, waiting=1) == 1       # rule 10
    assert schedule.lines_target(4, 2.0, waiting=2) == 0       # rule 8
    assert schedule.lines_target(4, 2.0, waiting=3) == 0
    assert schedule.lines_target(4, 2.0, waiting=1, inbound_waiting=1) == 0   # rule 11


def test_rule9_ringing_counts_toward_two():
    assert schedule.ringing_allowed(0) is None
    assert schedule.ringing_allowed(1) == 1
    assert schedule.ringing_allowed(2) == 0


def test_rule1_auto_adjust_near_3_percent():
    assert schedule.effective_ratio(3.0, 1.0) == 3.0
    assert schedule.effective_ratio(3.0, 2.5) == 2.0           # halfway down
    assert schedule.effective_ratio(3.0, 3.0) == 1.0           # at the limit: 1 line per agent
    assert schedule.effective_ratio(3.0, 9.0, auto_adjust=False) == 3.0
    assert schedule.effective_ratio(99, 0) == 5.0


def test_rule17_hours_9_to_8_client_time():
    assert schedule.in_hours(ET_10AM.replace(hour=14, minute=30), "FL") is False   # 9:30 ET = 8:30 in FL's Central part
    assert schedule.in_hours(ET_10AM, "FL") is True
    assert schedule.in_hours(ET_10AM, "NY") is True
    assert schedule.in_hours(ET_10AM.replace(hour=13), "NY") is False   # 8 am Eastern
    assert schedule.in_hours(datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc), "NY") is False  # 8 pm


def test_rule4_and_19_one_set_per_day_new_hour():
    ok, _ = schedule.can_start_set(ET_10AM, "NY", None, 0)
    assert ok
    ok, when = schedule.can_start_set(ET_10AM, "NY", date(2026, 11, 23), 0)        # already today
    assert not ok and when == datetime(2026, 11, 24, 14, 0, tzinfo=timezone.utc)   # tomorrow 9 am ET
    ok, when = schedule.can_start_set(ET_10AM, "NY", date(2026, 11, 22), schedule.hour_bit(10))
    assert not ok and when == datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)   # 10 am tried -> 11 am
    ok, _ = schedule.can_start_set(ET_10AM, "NY", date(2026, 11, 22), schedule.hour_bit(9))
    assert ok


def test_rule20_every_hour_tried_means_recycle():
    assert len(schedule.HOURS) == 11                          # 9 am ... 7 pm (calls stop at 8 pm)
    mask = 0
    for h in schedule.HOURS[:-1]:
        mask |= schedule.hour_bit(h)
    assert not schedule.all_hours_tried(mask)
    assert schedule.all_hours_tried(mask | schedule.hour_bit(19))


# ---- Part 2: engine + calls (local Postgres) ---------------------------------------------------

def _db_or_skip():
    try:
        from sqlalchemy import text
        from app.core.database import engine

        conn = engine.connect()
        conn.execute(text("select 1 from cold_leads limit 1"))
        conn.rollback()
        return conn
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres with the cold tables not available: {exc}")


@pytest.fixture
def env(monkeypatch):
    from sqlalchemy.orm import Session

    from app.cold_dialer import calls, engine, lists
    from app.models.tenant import Tenant
    from app.models.user import User
    from app.voice_dialer import service as vs
    from app.voice_dialer import telnyx

    conn = _db_or_skip()
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")

    dialed, hangups, transfers = [], [], []
    clock = {"now": ET_10AM}
    monkeypatch.setattr(telnyx, "available", lambda: True)
    monkeypatch.setattr(telnyx, "simulating", lambda: False)
    monkeypatch.setattr(telnyx, "create_call", lambda **kw: dialed.append(kw["to"]) or f"call-{len(dialed)}")
    monkeypatch.setattr(telnyx, "hangup", lambda leg: hangups.append(leg) or True)
    monkeypatch.setattr(telnyx, "transfer", lambda leg, script: transfers.append(leg) or True)
    monkeypatch.setattr(vs, "_cps_slot", lambda t: True)
    monkeypatch.setattr(engine, "_max_per_tick", lambda: 10)
    real_caller_id = engine._caller_id
    monkeypatch.setattr(engine, "_caller_id", lambda db, t, **kw: "+15615550100")
    monkeypatch.setattr(engine, "_now", lambda: clock["now"])
    monkeypatch.setattr(calls, "_now", lambda: clock["now"])
    # Most tests below treat a pickup as a person (gate off = the fallback path);
    # the human-gate tests switch it on (env.gate()).
    from app.core.config import settings as _settings

    monkeypatch.setattr(_settings, "VOICE_HUMAN_GATE", False)
    from app.voice_dialer import inbound as _inb

    monkeypatch.setattr(_inb, "_now", lambda: clock["now"])
    # The queue-rule tests (holds, 2 waiting, races) use "ON_CALL" agents without a
    # real call just to make answers wait; they keep counting those agents as free.
    # The pre-dial / disposition tests switch this off (pacing["busy_counts"] = False).
    pacing = {"busy_counts": True}
    real_capacity = engine.agent_capacity

    def capacity(*a, **k):
        r = real_capacity(*a, **k)
        if pacing["busy_counts"]:
            r["free"] += r["wrapup"]
            r["wrapup"] = 0
        return r

    monkeypatch.setattr(engine, "agent_capacity", capacity)

    tenant = Tenant(name="cold-call-test")
    db.add(tenant)
    db.flush()
    tid = str(tenant.id)

    def agent(name, *, status="AVAILABLE", mode="cold"):
        from app.models.sms import SmsQueueAgent

        u = User(tenant_id=tenant.id, email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@t.test", password_hash="x",
                 first_name=name, last_name="T", role="agent", status="active")
        db.add(u)
        db.flush()
        a = SmsQueueAgent(tenant_id=tenant.id, user_id=u.id, status=status, voice_ready=True, voice_mode=mode,
                          voice_leg_uuid="leg-" + name, voice_line_at=clock["now"], last_active_at=clock["now"])
        db.add(a)
        db.flush()
        return u, a

    def upload(n=6, state="NY", dnc=ET_10AM.date()):
        rows = "\n".join(f"Person{i},Test,305555{1000 + i},{state}" for i in range(n))
        return lists.upload(db, tid, "First Name,Last Name,Phone,State\n" + rows, "test.csv", None,
                            dnc_checked_on=dnc)

    s = engine.get_settings(db, tid)
    s.enabled = True
    s.lines_per_agent = 2.0
    s.max_lines = 5                      # most tests check the PDF's ceiling of 5
    db.flush()
    ns = SimpleNamespace(db=db, tenant=tid, agent=agent, upload=upload, settings=s, dialed=dialed,
                         hangups=hangups, transfers=transfers, clock=clock, engine=engine, calls=calls,
                         real_caller_id=real_caller_id, pacing=pacing)
    try:
        yield ns
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _cold_atts(e, status=None):
    from app.models.sms import VoiceCallAttempt

    q = e.db.query(VoiceCallAttempt).filter(VoiceCallAttempt.tenant_id == e.tenant,
                                            VoiceCallAttempt.cold_lead_id.isnot(None))
    if status:
        q = q.filter(VoiceCallAttempt.status.in_(status if isinstance(status, tuple) else (status,)))
    return q.order_by(VoiceCallAttempt.created_at.asc()).all()


def _lead(e, att):
    from app.models.cold_dialer import ColdLead

    e.db.expire_all()
    return e.db.query(ColdLead).filter(ColdLead.id == att.cold_lead_id).first()


def _ev(e, att, status):
    return e.calls.on_event(e.db, att, {"status": status, "uuid": att.call_uuid})


def test_upload_skips_bad_duplicate_and_dnc(env):
    from app.sms_queue.services import queue_service as qs

    qs.add_to_dnc(env.db, env.tenant, "+13055551003", "OPTED_OUT")
    from app.cold_dialer import lists

    csv = ("Name,Phone,State\nAnn Lee,305-555-1001,NY\nBob Ray,3055551001,NY\nCy Doe,12,NY\n"
           "Di Fox,(305) 555-1003,Florida\nEd Kim,3055551004,florida\n")
    out = lists.upload(env.db, env.tenant, csv, "x.csv", None)
    assert out["imported"] == 2
    assert out["skipped"] == {"duplicates": 1, "dnc": 1, "invalid": 1, "medicare": 0, "sold": 0, "talked": 0}


def test_rule1_dials_agents_times_ratio(env):
    env.agent("Amy")
    env.upload(8)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 2                      # 1 agent x 2 lines
    env.agent("Bob")
    env.agent("Cy", status="ON_CALL")                # busy agents still count (predictive)
    env.engine.tick(env.db, env.tenant)
    assert len(_cold_atts(env, ("DIALING", "RINGING"))) == 5   # 3 x 2 = 6, capped at 5


def test_one_dial_per_attempt_again_3h_later_then_tomorrow(env):
    # Stan, 2026-12-11: no back-to-back redials — one dial, a 2nd try later the same day.
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env, ("DIALING",))[0]
    _ev(env, att, "timeout")
    lead = _lead(env, att)
    assert lead.status == "READY" and lead.set_dials == 0 and lead.days_tried == 1 and lead.day_sets == 1
    assert lead.next_dial_at == datetime(2026, 11, 23, 18, 0, tzinfo=timezone.utc)   # 1 pm ET, 3 h later
    env.clock["now"] += timedelta(minutes=5)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 1                          # never right back
    env.clock["now"] = lead.next_dial_at + timedelta(seconds=1)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 2
    att2 = _cold_atts(env, ("DIALING",))[0]
    assert att2.from_number == att.from_number           # the same caller ID
    _ev(env, att2, "timeout")
    lead = _lead(env, att2)
    assert schedule.hours_tried_list(lead.hours_tried) == [10, 13]
    assert lead.next_dial_at == datetime(2026, 11, 24, 14, 0, tzinfo=timezone.utc)   # tomorrow 9 am


def test_three_dials_setting_still_dials_in_a_row(env):
    env.settings.dials_per_day = 3
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    for n in range(3):
        env.engine.tick(env.db, env.tenant)
        att = _cold_atts(env, ("DIALING",))[0]
        _ev(env, att, "timeout")
        lead = _lead(env, att)
        if n < 2:
            assert lead.status == "READY" and lead.set_dials == n + 1
            env.clock["now"] += timedelta(seconds=schedule.REDIAL_GAP_SECONDS)
    assert len(env.dialed) == 3
    assert lead.set_dials == 0 and lead.days_tried == 1
    assert schedule.hours_tried_list(lead.hours_tried) == [10]
    assert lead.next_dial_at == datetime(2026, 11, 23, 18, 0, tzinfo=timezone.utc)   # 2nd attempt 3 h later
    env.clock["now"] += timedelta(minutes=5)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 3                      # nothing more for now


def test_rule19_next_day_uses_a_new_hour(env):
    env.agent("Amy")
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    lead = _lead(env, _cold_atts(env)[0])
    for att in _cold_atts(env, ("DIALING",)):
        _ev(env, att, "timeout")
    lead = _lead(env, _cold_atts(env)[0])
    lead.status, lead.set_dials, lead.set_date, lead.set_hour = "READY", 0, date(2026, 11, 22), None
    lead.hours_tried = schedule.hour_bit(10)
    lead.next_dial_at = None
    env.db.commit()
    n = len(env.dialed)
    env.engine.tick(env.db, env.tenant)              # 10 am again, but 10 am was tried
    assert len(env.dialed) == n
    env.clock["now"] += timedelta(hours=1)           # 11 am: a new hour
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == n + 1


def test_rule20_last_hour_tried_goes_to_recycle(env):
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    lead = _lead(env, _cold_atts(env)[0])
    lead.hours_tried = schedule.ALL_HOURS_MASK & ~schedule.hour_bit(10)
    lead.set_dials = 3
    env.db.commit()
    _ev(env, _cold_atts(env, ("DIALING",))[0], "timeout")
    lead = _lead(env, _cold_atts(env)[0])
    assert lead.status == "RECYCLED" and lead.recycled_at is not None
    from app.cold_dialer import lists

    assert lists.restart_recycled(env.db, env.tenant) == 1


def test_rule2_voicemail_hangs_up_and_redials(env):
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    _ev(env, att, "machine")
    assert att.status == "MACHINE" and att.call_uuid in env.hangups
    lead = _lead(env, att)
    assert lead.status == "READY" and lead.set_dials == 0 and lead.days_tried == 1   # tried again later


def test_rule5_answer_goes_straight_to_a_free_agent(env):
    amy, _ = env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    script, events = env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(amy.id)
    assert any(e["event"] == "voice:connected" for e in events)
    lead = _lead(env, att)
    assert lead.status == "REACHED"


def test_rules_6_8_9_queue_of_two_then_full(env):
    amy, _ = env.agent("Amy", status="ON_CALL")      # taking calls but busy
    env.agent("Bob", status="ON_CALL")
    env.upload(6)
    env.engine.tick(env.db, env.tenant)
    atts = _cold_atts(env, ("DIALING",))
    assert len(atts) == 4
    # 1st answer: nobody free -> hold message at once (rule 6); 1 waiting -> only 1 may still ring (rule 10)
    script, _ = env.calls.on_answer(env.db, atts[0], atts[0].call_uuid, waited=True)
    assert atts[0].status == "HOLDING" and "insurance alliance group" in script[0]["text"].lower()
    assert "press 9" in script[0]["text"].lower()
    assert len(_cold_atts(env, ("DIALING", "RINGING"))) == 1
    ringing = _cold_atts(env, ("DIALING", "RINGING"))[0]
    # 2nd answer: 2 waiting -> every other ringing line hung up (rule 9), no new dials (rule 8)
    env.calls.on_answer(env.db, ringing, ringing.call_uuid, waited=True)
    assert ringing.status == "HOLDING"
    n = len(env.dialed)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == n and not _cold_atts(env, ("DIALING", "RINGING"))
    # Cut lines don't use up the lead's dial — or its day: they're dialed again once the queue clears.
    cut = _cold_atts(env, ("CANCELLED",))
    assert cut and all(_lead(env, a).set_dials == 0 and _lead(env, a).set_date is None for a in cut)
    for w in _cold_atts(env, ("HOLDING",)):
        _ev(env, w, "completed")                  # both waiting callers hang up -> queue empty
    env.clock["now"] += timedelta(seconds=schedule.REDIAL_GAP_SECONDS + 1)
    env.engine.tick(env.db, env.tenant)
    redialed = {a.cold_lead_id for a in _cold_atts(env, ("DIALING",))}
    assert {a.cold_lead_id for a in cut} & redialed


def test_third_answer_in_a_race_is_never_queued(env):
    env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 3.0
    env.upload(3)
    env.engine.tick(env.db, env.tenant)
    a, b, c = _cold_atts(env, ("DIALING",))
    for x in (a, b):                 # two answered at the same instant: both waiting
        x.status, x.answered_at = "HOLDING", env.clock["now"]
    env.db.commit()
    script, _ = env.calls.on_answer(env.db, c, c.call_uuid, waited=True)   # the third got through before the hang-up
    assert c.status == "ABANDONED"
    assert "call you back" in script[0]["text"].lower() and "press 9" in script[0]["text"].lower()
    assert _lead(env, c).status == "CALLBACK"


def test_waiting_caller_hangs_up_is_abandoned_and_called_back_first(env):
    env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 1.0
    env.upload(2)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    _ev(env, att, "completed")
    assert att.status == "ABANDONED"
    assert _lead(env, att).status == "CALLBACK"
    from app.cold_dialer import lists

    ov = lists.overview(env.db, env.tenant)
    assert ov["lists"][0]["abandoned_30d"] == 1 and ov["lists"][0]["answered_30d"] == 1


def test_press_9_while_waiting_opts_out(env):
    env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    script, _ = env.calls.on_hold_input(env.db, att, "9")
    assert "removed" in script[0]["text"].lower()
    assert _lead(env, att).status == "DNC"
    from app.sms_queue.services import queue_service as qs

    assert qs.is_dnc(env.db, env.tenant, att.phone_number)


def test_waiting_caller_gets_the_next_free_agent(env):
    from app.voice_dialer import inbound, service as vs

    amy, a = env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    a.status = "AVAILABLE"
    env.db.commit()
    inbound.serve_holding(env.db, env.tenant, vs.get_settings(env.db, env.tenant))
    assert att.status == "CONNECTED" and _lead(env, att).status == "REACHED"


def test_agent_marks_voicemail_goes_back_to_the_plan(env):
    from app.models.sms import SmsLead
    from app.sms_queue.services import queue_service as qs

    amy, _ = env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    qs.disposition(env.db, env.tenant, str(amy.id), str(att.sms_lead_id), "VOICEMAIL")
    lead = _lead(env, att)
    assert lead.status == "READY" and lead.days_tried == 1 and lead.next_dial_at > env.clock["now"]
    assert env.db.query(SmsLead).filter(SmsLead.id == att.sms_lead_id).first().status == "COLD"


def _connected_call(env):
    amy, _ = env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "CONNECTED"
    return amy, att


def test_result_during_a_live_call_never_hangs_up(env):
    """Stan, 2026-12-18: a result tapped mid-call used to cut the customer off.
    It is refused while the call is live; saved once the call has ended."""
    from app.models.sms import SmsLead
    from app.sms_queue.services import queue_service as qs

    amy, att = _connected_call(env)
    out, _ = qs.disposition(env.db, env.tenant, str(amy.id), str(att.sms_lead_id), "NOT_INTERESTED")
    assert out == {"ok": False, "reason": "hang_up_first"}
    env.db.refresh(att)
    assert att.status == "CONNECTED" and att.call_uuid not in env.hangups
    assert env.db.query(SmsLead).filter(SmsLead.id == att.sms_lead_id).first().disposition is None

    _ev(env, att, "completed")                     # the customer hung up
    out, _ = qs.disposition(env.db, env.tenant, str(amy.id), str(att.sms_lead_id), "NOT_INTERESTED")
    assert out["ok"] is True
    env.db.refresh(att)
    assert att.disposition == "NOT_INTERESTED"


def test_result_after_the_agent_pressed_hang_up_goes_through(env):
    """The agent pressed Hang up but the carrier's "ended" event hasn't come (or was
    lost): the result still saves and closes the call — the agent is never stuck."""
    from app.sms_queue.services import queue_service as qs

    amy, att = _connected_call(env)
    out, _ = qs.disposition(env.db, env.tenant, str(amy.id), str(att.sms_lead_id), "ATTEMPTED", hung_up=True)
    assert out["ok"] is True
    env.db.refresh(att)
    assert att.status == "COMPLETED" and att.disposition == "ATTEMPTED"


def test_paused_list_and_switch_off_stop_dialing(env):
    env.agent("Amy")
    out = env.upload(2)
    from app.cold_dialer import lists

    lists.set_status(env.db, env.tenant, out["id"], "PAUSED")
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []
    lists.set_status(env.db, env.tenant, out["id"], "RUNNING")
    env.settings.enabled = False
    env.db.commit()
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []


def test_yes_dialer_ignores_cold_calls(env):
    from app.voice_dialer import service as vs

    env.agent("Amy")
    env.upload(2)
    env.engine.tick(env.db, env.tenant)
    assert _cold_atts(env) and vs._in_flight(env.db, env.tenant) == []


# ---- rule 7: five minutes on hold -> keypad call-back offer --------------------------------------

def _hold_one(env, n=1):
    env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 1.0
    env.upload(n)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "HOLDING"
    return att


def test_rule7_offer_after_5_minutes_and_pick_a_time(env):
    att = _hold_one(env)
    env.clock["now"] += timedelta(seconds=schedule.HOLD_LIMIT_SECONDS)
    script, _ = env.calls.on_hold_input(env.db, att, None)
    said = script[0]["text"].lower()
    assert "press 1" in said and "authorize" in said and "press 9" in said
    assert att.status == "AUTOMATION"
    assert env.engine.waiting_counts(env.db, env.tenant) == (0, 0)      # out of the queue: dialing may go on
    script = env.calls.on_callback_choice(env.db, att, "3", retry=False)
    assert "tomorrow morning" in script[0]["text"].lower()
    lead = _lead(env, att)
    assert lead.status == "CALLBACK" and lead.callback_choice == "TOMORROW_AM" and lead.callback_consent_at
    assert lead.next_dial_at == datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)   # 10 am Eastern tomorrow
    assert att.status == "ABANDONED"                                     # never reached an agent
    from app.cold_dialer import lists

    assert lists.overview(env.db, env.tenant)["lists"][0]["abandoned_30d"] == 1


def test_rule7_no_answer_twice_still_calls_back(env):
    att = _hold_one(env)
    env.clock["now"] += timedelta(seconds=schedule.HOLD_LIMIT_SECONDS + 20)
    env.engine.tick(env.db, env.tenant)          # the webhook never came back: housekeeping plays the offer
    assert att.call_uuid in env.transfers and att.status == "AUTOMATION"
    again = env.calls.on_callback_choice(env.db, att, "", retry=False)
    assert "did not get that" in again[0]["text"].lower()
    bye = env.calls.on_callback_choice(env.db, att, "", retry=True)
    assert "call you back" in bye[0]["text"].lower()
    lead = _lead(env, att)
    assert lead.status == "CALLBACK" and lead.callback_consent_at is None


def test_callback_dial_happens_before_new_sets(env):
    att = _hold_one(env, n=3)
    env.calls.on_callback_choice(env.db, att, None, retry=True)   # not reached; let it settle
    _ev(env, att, "completed")
    lead = _lead(env, att)
    assert lead.status == "CALLBACK"
    env.clock["now"] += timedelta(minutes=3)
    env.engine.tick(env.db, env.tenant)
    first = _cold_atts(env, ("DIALING",))[0]
    assert first.cold_lead_id == lead.id


# ---- rules 11-14: callbacks and who goes first ---------------------------------------------------

def _ring_us(env, phone):
    from app.voice_dialer import inbound

    script, events = inbound.on_call(env.db, env.tenant, phone, "+15615550100", "leg-in-" + uuid.uuid4().hex[:6])
    from app.models.sms import VoiceCallAttempt

    att = (env.db.query(VoiceCallAttempt)
           .filter(VoiceCallAttempt.tenant_id == env.tenant, VoiceCallAttempt.direction == "inbound",
                   VoiceCallAttempt.phone_number == phone)
           .order_by(VoiceCallAttempt.created_at.desc()).first())
    return script, att


def test_rules_11_12_missed_our_call_then_rings_back(env, monkeypatch):
    from app.voice_dialer import inbound

    monkeypatch.setattr(inbound, "is_open", lambda s, now=None: True)
    env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 1.0
    env.upload(3)
    env.engine.tick(env.db, env.tenant)
    out = _cold_atts(env)[0]
    _ev(env, out, "timeout")                      # they missed our call
    script, att = _ring_us(env, out.phone_number)
    assert att.status == "HOLDING" and att.cold_lead_id == out.cold_lead_id
    said = script[0]["text"]
    assert said.startswith("Thank you for calling Insurance Alliance Group")     # rule 12 wording
    n = len(env.dialed)
    env.clock["now"] += timedelta(seconds=10)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == n                   # rule 11: no dialing while a callback waits
    # Not counted in the list's answered/abandoned (it's their call, not ours).
    from app.cold_dialer import lists

    assert lists.overview(env.db, env.tenant)["lists"][0]["answered_30d"] == 0


def test_callback_reaches_an_agent_and_stops_the_plan(env, monkeypatch):
    from app.voice_dialer import inbound

    monkeypatch.setattr(inbound, "is_open", lambda s, now=None: True)
    amy, _ = env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    out = _cold_atts(env)[0]
    _ev(env, out, "timeout")
    env.settings.enabled = False                  # nothing new dialed meanwhile
    env.db.commit()
    _script, att = _ring_us(env, out.phone_number)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(amy.id)
    assert _lead(env, out).status == "REACHED"


def test_rules_13_14_queue_order(env):
    from app.models.sms import VoiceCallAttempt
    from app.voice_dialer import inbound

    env.upload(1)
    from app.models.cold_dialer import ColdLead

    cold = env.db.query(ColdLead).filter(ColdLead.tenant_id == env.tenant).first()
    t0 = env.clock["now"]
    rows = [  # oldest first: a dialer answer, then a callback, then a texting caller
        VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550001", direction="outbound",
                         status="HOLDING", cold_lead_id=cold.id, answered_at=t0),
        VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550002", direction="inbound",
                         status="HOLDING", cold_lead_id=cold.id, answered_at=t0 + timedelta(seconds=5)),
        VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550003", direction="inbound",
                         status="HOLDING", answered_at=t0 + timedelta(seconds=9)),
    ]
    env.db.add_all(rows)
    env.db.flush()
    order = [a.phone_number[-1] for a in inbound.holding(env.db, env.tenant)]
    assert order == ["3", "2", "1"]               # texting caller, then callback, then dialer answer



# ---- agents choose: Auto dialer (YES calls) or Cold calls ------------------------------------

def test_auto_dialer_agents_never_get_cold_calls(env):
    env.agent("Yoli", mode="yes")                 # chose Auto dialer
    env.upload(3)
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []                       # nobody chose Cold calls -> nothing dialed
    env.agent("Cora", status="ON_CALL")           # a cold agent, busy
    env.settings.lines_per_agent = 1.0
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "HOLDING"                # the free Auto dialer agent is NOT used


def test_power_dialer_agents_take_yes_calls_after_auto_and_both(env):
    """Stan, 2026-12-09: YES replies have priority over the Power Dialer — any dialer
    agent takes them, Auto-dialer-only agents first, then Both, then Power Dialer."""
    from app.voice_dialer import service as vs

    cora, _ = env.agent("Cora")                   # Power Dialer, longest idle
    bo, _ = env.agent("Bo", mode="both")
    yoli, _ = env.agent("Yoli", mode="yes")
    assert [str(a.user_id) for a in vs._ready_agents(env.db, env.tenant, "yes")] == \
        [str(yoli.id), str(bo.id), str(cora.id)]
    assert [str(a.user_id) for a in vs._ready_agents(env.db, env.tenant, "cold")] == \
        [str(cora.id), str(bo.id)]               # cold calls still never go to Yoli


def test_texting_caller_waiting_stops_cold_dialing(env):
    from app.models.sms import VoiceCallAttempt

    env.agent("Cora", status="ON_CALL")
    env.agent("Yoli", mode="yes", status="ON_CALL")
    env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550009", direction="inbound",
                                status="HOLDING", answered_at=env.clock["now"]))
    env.db.flush()
    assert env.engine.waiting_counts(env.db, env.tenant) == (1, 1)
    env.upload(2)
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []                        # the texting caller gets the next agent


# ---- rules 5-10, stricter checks -----------------------------------------------------------------

PDF_HOLD_MESSAGE = (
    "Thank you for answering, this is Insurance Alliance Group. All of our agents are currently busy "
    "helping other customers. Please stay on the line and the next available agent will be right with you. "
    "To opt out of future calls, press 9."
)


def test_rule5_free_agent_wins_over_busy_one(env):
    env.agent("Busy", status="ON_CALL")
    free, _ = env.agent("Free")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    script, _ = env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(free.id)
    assert not any("busy helping" in (s.get("text") or "").lower() for s in script)   # no hold message


def test_rule6_exact_pdf_wording_then_music(env):
    att = _hold_one(env)
    script = env.calls.hold_script(att, first=True)
    assert script[0]["action"] == "talk" and script[0]["text"] == PDF_HOLD_MESSAGE
    assert script[1]["action"] == "stream"                         # hold music right after the message
    assert script[2]["action"] == "input"                          # listens for 9 the whole time


def test_rule7_not_before_5_minutes(env):
    att = _hold_one(env)
    env.clock["now"] += timedelta(seconds=schedule.HOLD_LIMIT_SECONDS - 1)   # 4:59
    script, _ = env.calls.on_hold_input(env.db, att, None)
    assert att.status == "HOLDING" and "press 1" not in script[0]["text"].lower()
    env.clock["now"] += timedelta(seconds=1)                                 # 5:00
    script, _ = env.calls.on_hold_input(env.db, att, None)
    assert att.status == "AUTOMATION" and "authorize" in script[0]["text"].lower()


def test_rule8_never_dials_with_two_waiting_whatever_the_staffing(env):
    for n in ("A", "B", "C", "D", "E"):
        env.agent(n, status="ON_CALL")
    env.settings.lines_per_agent = 5.0
    env.upload(10)
    env.engine.tick(env.db, env.tenant)
    a = _cold_atts(env, ("DIALING",))[0]
    env.calls.on_answer(env.db, a, a.call_uuid, waited=True)
    b = _cold_atts(env, ("DIALING", "RINGING"))[0]                # the one line left ringing (rule 10)
    env.calls.on_answer(env.db, b, b.call_uuid, waited=True)
    assert a.status == b.status == "HOLDING"
    n = len(env.dialed)
    for _ in range(5):                                             # tick after tick: still nothing
        env.clock["now"] += timedelta(seconds=5)
        env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == n and not _cold_atts(env, ("DIALING", "RINGING"))
    _ev(env, a, "completed")                                       # one leaves -> 1 waiting -> 1 line
    env.clock["now"] += timedelta(seconds=5)
    env.engine.tick(env.db, env.tenant)
    assert len(_cold_atts(env, ("DIALING", "RINGING"))) == 1
    _ev(env, b, "completed")                                       # queue clear -> back to full speed
    env.clock["now"] += timedelta(seconds=5)
    env.engine.tick(env.db, env.tenant)
    assert len(_cold_atts(env, ("DIALING", "RINGING"))) == 5


def test_rule9_tick_hangs_up_ringing_lines_at_two(env):
    env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 5.0
    env.upload(5)
    env.engine.tick(env.db, env.tenant)
    atts = _cold_atts(env, ("DIALING",))
    assert len(atts) == 5
    for x in atts[:2]:                       # two got into the queue without on_answer's own check
        x.status, x.answered_at = "HOLDING", env.clock["now"]
    env.db.commit()
    env.engine.tick(env.db, env.tenant)
    assert not _cold_atts(env, ("DIALING", "RINGING"))
    assert all(a.call_uuid in env.hangups for a in atts[2:])       # really hung up at the carrier


def test_rule10_one_waiting_means_one_line(env):
    env.agent("Amy", status="ON_CALL")
    env.agent("Bob", status="ON_CALL")
    env.settings.lines_per_agent = 5.0
    env.upload(10)
    env.engine.tick(env.db, env.tenant)
    assert len(_cold_atts(env, ("DIALING",))) == 5                 # 5 lines while nobody waits
    first = _cold_atts(env, ("DIALING",))[0]
    env.calls.on_answer(env.db, first, first.call_uuid, waited=True)            # 1 waiting
    assert len(_cold_atts(env, ("DIALING", "RINGING"))) == 1       # 5 -> 1 at once
    for _ in range(3):
        env.clock["now"] += timedelta(seconds=5)
        env.engine.tick(env.db, env.tenant)
        assert len(_cold_atts(env, ("DIALING", "RINGING"))) <= 1   # never more than 1 while 1 waits


# ---- rules 11-12, stricter checks ----------------------------------------------------------------

PDF_CALLBACK_MESSAGE = (
    "Thank you for calling Insurance Alliance Group. All of our agents are currently busy helping "
    "other customers. Please stay on the line and the next available agent will be right with you."
)


def _callback_waiting(env, monkeypatch):
    from app.voice_dialer import inbound

    monkeypatch.setattr(inbound, "is_open", lambda s, now=None: True)
    env.agent("Amy", status="ON_CALL")
    env.settings.lines_per_agent = 3.0
    env.upload(6)
    env.engine.tick(env.db, env.tenant)
    out = _cold_atts(env)[0]
    _ev(env, out, "timeout")
    script, att = _ring_us(env, out.phone_number)
    return script, att


def test_rule12_exact_pdf_wording_then_music(env, monkeypatch):
    script, att = _callback_waiting(env, monkeypatch)
    assert script[0]["text"] == PDF_CALLBACK_MESSAGE
    assert script[1]["action"] == "stream"


def test_rule12_callback_gets_the_5_minute_offer_too(env, monkeypatch):
    _script, att = _callback_waiting(env, monkeypatch)
    env.clock["now"] += timedelta(seconds=schedule.HOLD_LIMIT_SECONDS)
    script, _ = env.calls.on_hold_input(env.db, att, None)
    assert att.status == "AUTOMATION" and "authorize" in script[0]["text"].lower()


def test_rule11_ringing_lines_cut_and_dialing_resumes_at_zero(env, monkeypatch):
    _script, att = _callback_waiting(env, monkeypatch)
    for _ in range(3):
        env.clock["now"] += timedelta(seconds=5)
        env.engine.tick(env.db, env.tenant)
        assert not [a for a in _cold_atts(env, ("DIALING", "RINGING")) if a.direction == "outbound"
                    and a.created_at and a.created_at > att.created_at]   # nothing NEW dialed
    _ev(env, att, "completed")                       # the callback leaves -> queue at 0
    n = len(env.dialed)
    env.clock["now"] += timedelta(seconds=5)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) > n                       # dialing starts again on its own


# ---- "Both calls": one agent takes Auto dialer (texting) AND cold calls (rule 16) ----------------

def test_both_agent_takes_yes_and_cold_calls(env):
    from app.voice_dialer import service as vs

    bo, _ = env.agent("Bo", mode="both")
    assert [str(a.user_id) for a in vs._ready_agents(env.db, env.tenant, "yes")] == [str(bo.id)]
    assert [str(a.user_id) for a in vs._ready_agents(env.db, env.tenant, "cold")] == [str(bo.id)]
    assert env.engine.agents_taking_calls(env.db, env.tenant) == 1      # cold pacing counts them
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(bo.id)


def test_cold_answer_goes_to_cold_only_agent_before_a_both_agent(env):
    env.agent("Bo", mode="both")                     # longest idle, but keeps free for texting calls
    env.clock["now"] += timedelta(seconds=30)
    cora, _ = env.agent("Cora")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert str(att.agent_user_id) == str(cora.id)


def test_texting_caller_waiting_for_both_agents_stops_cold_dialing(env):
    from app.models.sms import VoiceCallAttempt

    env.agent("Bo", mode="both", status="ON_CALL")
    env.agent("Yoli", mode="yes", status="ON_CALL")
    env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550009", direction="inbound",
                                status="HOLDING", answered_at=env.clock["now"]))
    env.db.flush()
    assert env.engine.waiting_counts(env.db, env.tenant) == (1, 1)      # texting caller first: cold waits
    env.upload(2)
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []


def _yes_lead(env, monkeypatch, phone="+13055550777"):
    """A YES reply waiting for the Auto dialer (READY_TO_CALL, due now)."""
    from app.models.sms import SmsLead
    from app.voice_dialer import service as vs

    from app.sms_queue.services import queue_service as qs

    monkeypatch.setattr(vs, "_now", lambda: env.clock["now"])
    monkeypatch.setattr(qs, "reap_stale_agents", lambda db, t: (0, []))   # test clock isn't today
    monkeypatch.setattr(vs, "collect_recordings", lambda db, t: None)
    ys = vs.get_settings(env.db, env.tenant)
    ys.enabled = True
    lead = SmsLead(tenant_id=env.tenant, phone_number=phone, customer_name="Yes Lead", source="REPLY",
                   priority="HOT", status="READY_TO_CALL", message_count=0, yes_at=env.clock["now"],
                   details={"fields": [["State", "NY"]]})
    env.db.add(lead)
    env.db.flush()
    return lead


def test_yes_reply_waiting_keeps_both_agent_off_power_dialer(env, monkeypatch):
    """Owner, 2026-12-08: YES replies piled up in "Waiting to call" while the Power
    Dialer kept dialing — the "Both" agent's lines went to cold calls."""
    from app.voice_dialer import service as vs

    env.agent("Bo", mode="both")
    env.upload(4)
    _yes_lead(env, monkeypatch)
    assert vs.yes_demand(env.db, env.tenant) == 1
    vs.tick(env.db, env.tenant)                      # YES first, then the Power Dialer
    assert env.dialed == ["13055550777"]             # only the YES reply was dialed
    assert _cold_atts(env) == []


def test_both_agent_back_on_power_dialer_once_no_yes_reply_waits(env, monkeypatch):
    from app.voice_dialer import service as vs

    env.agent("Bo", mode="both")
    env.upload(4)
    lead = _yes_lead(env, monkeypatch)
    lead.status = "DISPOSITIONED"                    # nothing left for the Auto dialer
    env.db.flush()
    assert vs.yes_demand(env.db, env.tenant) == 0
    vs.tick(env.db, env.tenant)
    assert len(_cold_atts(env)) == 2                 # 1 agent x 2 lines, as before


def test_auto_dialer_only_agent_covers_yes_so_both_agent_keeps_dialing_cold(env, monkeypatch):
    env.agent("Yoli", mode="yes")
    env.agent("Bo", mode="both")
    env.upload(4)
    _yes_lead(env, monkeypatch)
    env.engine.tick(env.db, env.tenant)
    assert len(_cold_atts(env)) == 2                 # Yoli takes the YES reply, Bo stays on cold


def test_yes_reply_is_dialed_for_a_power_dialer_only_agent(env, monkeypatch):
    """Stan's screenshot 2026-12-09: YES leads "Ready now · Next free agent" while the
    Power Dialer kept dialing — the agents on the floor were on Power Dialer only."""
    from app.voice_dialer import service as vs

    cora, _ = env.agent("Cora")                   # Power Dialer only
    env.upload(4)
    _yes_lead(env, monkeypatch)
    vs.tick(env.db, env.tenant)
    assert env.dialed == ["13055550777"]          # the YES reply, no cold lines
    assert _cold_atts(env) == []
    att = vs._in_flight(env.db, env.tenant)[0]
    vs.connect_human(env.db, att)
    assert str(att.agent_user_id) == str(cora.id)


def test_cold_caller_on_hold_does_not_stop_the_yes_dialer(env, monkeypatch):
    from app.voice_dialer import service as vs

    held = _hold_one(env)                            # a Power Dialer answer waiting on hold
    assert held.status == "HOLDING"
    env.agent("Yoli", mode="yes")
    _yes_lead(env, monkeypatch)
    env.dialed.clear()
    vs._tick(env.db, env.tenant)
    assert env.dialed == ["13055550777"]


def test_rule16_yes_dialer_answer_before_cold_callbacks_and_answers(env):
    from app.models.sms import VoiceCallAttempt
    from app.voice_dialer import inbound

    env.upload(1)
    from app.models.cold_dialer import ColdLead

    cold = env.db.query(ColdLead).filter(ColdLead.tenant_id == env.tenant).first()
    t0 = env.clock["now"]
    env.db.add_all([
        VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550001", direction="outbound",
                         status="HOLDING", cold_lead_id=cold.id, answered_at=t0),
        VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550002", direction="inbound",
                         status="HOLDING", cold_lead_id=cold.id, answered_at=t0 + timedelta(seconds=5)),
        VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055550003", direction="outbound",
                         status="HOLDING", answered_at=t0 + timedelta(seconds=9)),     # Auto dialer YES answer
    ])
    env.db.flush()
    assert [a.phone_number[-1] for a in inbound.holding(env.db, env.tenant)] == ["3", "2", "1"]


def test_agent_can_choose_both(env):
    from app.models.user import User
    from app.voice_dialer import service as vs

    u = User(tenant_id=env.tenant, email=f"pick-{uuid.uuid4().hex[:6]}@t.test", password_hash="x",
             first_name="Pick", last_name="T", role="agent", status="active")
    env.db.add(u)
    env.db.flush()
    vs.set_ready(env.db, env.tenant, str(u.id), True, "both")
    assert vs.agent_state(env.db, env.tenant, str(u.id))["agent"]["mode"] == "both"


# ---- "Most lines at once" starts at 3 (owner, 2026-11-24); 5 stays the ceiling ----------------

def test_most_lines_default_is_3_and_caps_dialing(env):
    from app.models.cold_dialer import ColdDialerSettings

    fresh = ColdDialerSettings(tenant_id=env.tenant)
    assert schedule.DEFAULT_MAX_LINES == 3 and env.engine.settings_dict(fresh)["max_lines"] == 3
    env.settings.max_lines = 3
    env.settings.lines_per_agent = 3.0
    env.agent("Amy")
    env.agent("Bob")
    env.upload(10)
    env.engine.tick(env.db, env.tenant)
    assert len(_cold_atts(env, ("DIALING", "RINGING"))) == 3          # 2 x 3 = 6, capped at 3
    assert env.engine.update_settings(env.db, env.tenant, {"max_lines": 9})["max_lines"] == 5   # never over 5


# ---- caller ID: client's state, same number days 1-2, switch on day 3 (Stan, 2026-11-24) ---------

TX1, TX2, FL1, NY1 = "+12145550001", "+15125550002", "+13055550003", "+12125550004"


def test_second_attempt_rules_pure():
    tz = timezone.utc
    d = date(2026, 11, 23)
    at_11 = datetime(2026, 11, 23, 16, 0, tzinfo=tz)            # 11 am ET
    assert schedule.can_start_set(at_11, "NY", d, 0, 1, 10) == (False, datetime(2026, 11, 23, 18, 0, tzinfo=tz))
    assert schedule.can_start_set(at_11 + timedelta(hours=2), "NY", d, 0, 1, 10) == (True, None)
    assert schedule.can_start_set(at_11, "NY", d, 0, 2, 10)[1] == datetime(2026, 11, 24, 14, 0, tzinfo=tz)
    assert schedule.can_start_set(at_11, "NY", d, 0, 1, 18)[1] == datetime(2026, 11, 24, 14, 0, tzinfo=tz)  # 9 pm: too late


def test_caller_id_is_always_the_same_for_a_person(env, monkeypatch):
    # Stan, 2026-12-11: carriers flag rotating caller IDs — one steady number per person.
    from app.voice_dialer import service as vs

    monkeypatch.setattr(vs, "fleet_numbers", lambda: [NY1, TX1, TX2, FL1])
    monkeypatch.setattr(env.engine, "_caller_id", env.real_caller_id)
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1, state="TX")
    env.clock["now"] = ET_10AM + timedelta(hours=3)          # 11 am in El Paso (TX's Mountain part)
    used = []
    lead = None
    for _ in range(5):
        for _wait in range(10):                              # move to their next due time (zones, hours)
            env.engine.tick(env.db, env.tenant)
            if _cold_atts(env, ("DIALING",)):
                break
            env.db.refresh(lead)
            env.clock["now"] = lead.next_dial_at + timedelta(minutes=1)
        att = _cold_atts(env, ("DIALING",))[0]
        used.append(att.from_number)
        _ev(env, att, "timeout")
        lead = _lead(env, att)
        env.clock["now"] = lead.next_dial_at + timedelta(minutes=1)
    assert used[0] in (TX1, TX2) and len(set(used)) == 1    # a Texas number, the same every time


def test_caller_id_no_number_in_state_uses_any(env, monkeypatch):
    from app.voice_dialer import service as vs

    monkeypatch.setattr(vs, "fleet_numbers", lambda: [TX1, FL1])
    assert env.real_caller_id(env.db, env.tenant, state="NY") in (TX1, FL1)
    assert env.real_caller_id(env.db, env.tenant, state="FL") == FL1
    assert env.real_caller_id(env.db, env.tenant, state="FL", avoid=FL1) == FL1   # only one: keep it


def test_new_people_get_our_numbers_in_turn(env, monkeypatch):
    # Stan, 2026-12-15: numbers take turns (1, 2, 3 … last, 1 …) — the one that has
    # rested longest dials next, never-dialed first; full / resting numbers are skipped.
    from app.models.sms import VoiceCallAttempt
    from app.voice_dialer import service as vs

    A, B, C, D = "+12145550201", "+15125550202", "+17135550203", "+12145550204"   # all Texas
    monkeypatch.setattr(vs, "fleet_numbers", lambda: [A, B, C, D])
    env.settings.warmup = False
    now = env.clock["now"]
    for n, mins_ago in ((A, 1), (B, 10), (D, 5)):                  # C never dialed
        env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055554000", from_number=n,
                                    direction="outbound", status="NO_ANSWER",
                                    created_at=now - timedelta(minutes=mins_ago)))
    env.db.flush()
    book = env.engine.NumberBook(env.db, env.settings, now)
    order = []
    for _ in range(5):
        n = book.pick("TX")
        order.append(n)
        book.use(n)
    assert order == [C, B, D, A, C]                                # longest-rested first, then round again

    env.engine.rest_number(env.db, env.tenant, B, 3)               # resting: its turn is skipped
    book = env.engine.NumberBook(env.db, env.settings, now)
    assert [book.pick("TX") for _ in range(1)] == [C]
    book.use(C)
    assert book.pick("TX") == D


def test_auto_dialer_shares_the_rotation(env, monkeypatch):
    from types import SimpleNamespace

    from app.models.sms import VoiceCallAttempt
    from app.voice_dialer import service as vs

    A, B, C = "+12145550301", "+15125550302", "+17135550303"
    monkeypatch.setattr(vs, "fleet_numbers", lambda: [A, B, C])
    now = env.clock["now"]
    for n, mins_ago in ((A, 2), (B, 30), (C, 9)):
        env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055554001", from_number=n,
                                    direction="outbound", status="NO_ANSWER",
                                    created_at=now - timedelta(minutes=mins_ago)))
    env.db.flush()
    assert vs._caller_id(env.db, env.tenant, SimpleNamespace(dial_from=None)) == B     # rested longest
    assert vs._caller_id(env.db, env.tenant, SimpleNamespace(dial_from=A)) == A        # their own number wins


# ---- number protection + calling laws (spam-flag research, 2026-11-24) ------------------------

def test_number_cap_and_warmup_pure():
    assert schedule.number_cap(50, None, warmup=False) == 50
    assert schedule.number_cap(50, 0) == 20                    # brand-new number
    assert schedule.number_cap(50, 7) == 35                    # halfway through warm-up
    assert schedule.number_cap(50, 14) == 50
    assert schedule.number_cap(5, 99) == schedule.NUMBER_CAP_MIN
    assert schedule.dials_per_day(2) == 2 and schedule.dials_per_day(9) == 1 and schedule.dials_per_day(None) == 1


def test_florida_oklahoma_3_in_24_hours_pure():
    t = ET_10AM
    three = [t - timedelta(hours=20), t - timedelta(hours=19, minutes=59), t - timedelta(hours=19, minutes=58)]
    assert schedule.wait_for_24h_limit("NY", three, 3, t) is None            # other states: no extra limit
    assert schedule.wait_for_24h_limit("FL", [], 3, t) is None
    assert schedule.wait_for_24h_limit("FL", three[:1], 1, t) is None        # 2 of 3 used -> a callback fits
    when = schedule.wait_for_24h_limit("ok", three, 1, t)
    assert when == three[0] + timedelta(hours=24, seconds=1)                  # the oldest falls out first
    assert schedule.wait_for_24h_limit("FL", three, 3, t) == three[2] + timedelta(hours=24, seconds=1)


def test_dnc_fresh_and_flag_warning_pure():
    today = date(2026, 11, 23)
    assert schedule.dnc_fresh(today, today) and schedule.dnc_fresh(today - timedelta(days=31), today)
    assert not schedule.dnc_fresh(today - timedelta(days=32), today)
    assert not schedule.dnc_fresh(None, today) and not schedule.dnc_fresh(today + timedelta(days=1), today)
    assert schedule.looks_flagged(40, 2, 200, 40)          # 5% vs 20% -> people stopped answering
    assert not schedule.looks_flagged(40, 7, 200, 40)
    assert not schedule.looks_flagged(5, 0, 200, 40)       # too few calls to tell


def test_rejected_call_ends_the_day(env):
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env, ("DIALING",))[0]
    _ev(env, att, "busy")                                  # declined / busy: no redial in 3 s
    lead = _lead(env, att)
    assert lead.status == "READY" and lead.set_dials == 0 and lead.days_tried == 1
    assert lead.next_dial_at == datetime(2026, 11, 24, 14, 0, tzinfo=timezone.utc)
    env.clock["now"] += timedelta(seconds=10)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 1


def test_two_dials_per_day_setting(env):
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.settings.dials_per_day = 2
    env.upload(1)
    for _ in range(2):
        env.engine.tick(env.db, env.tenant)
        _ev(env, _cold_atts(env, ("DIALING",))[0], "timeout")
        env.clock["now"] += timedelta(seconds=schedule.REDIAL_GAP_SECONDS)
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 2
    lead = _lead(env, _cold_atts(env)[0])
    assert lead.days_tried == 1 and lead.set_dials == 0


def test_list_needs_a_fresh_dnc_check(env):
    from app.cold_dialer import lists

    env.agent("Amy")
    out = env.upload(2, dnc=None)
    assert out["dnc_ok"] is False
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []                                # never checked -> doesn't dial
    with pytest.raises(ValueError):
        lists.mark_dnc_checked(env.db, env.tenant, out["id"], "2026-10-01")   # 53 days old
    out = lists.mark_dnc_checked(env.db, env.tenant, out["id"], None)          # today
    assert out["dnc_ok"] is True and out["dnc_checked_on"] == "2026-11-23"
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 2
    env.clock["now"] += timedelta(days=32)                 # the check expires after 31 days
    assert env.engine._candidates(env.db, env.tenant, env.clock["now"]) == []


def test_medicare_rows_are_skipped(env):
    from app.cold_dialer import lists

    csv = ("Name,Phone,State,Plan,Medicare ID\nAnn Lee,3055552001,NY,ACA,\nBob Ray,3055552002,NY,Medicare Advantage,\n"
           "Cy Doe,3055552003,NY,,1EG4-TE5-MK73\nDi Fox,3055552004,NY,Part D,\nEd Kim,3055552005,NY,Marketplace,No\n")
    out = lists.upload(env.db, env.tenant, csv, "m.csv", None, dnc_checked_on="2026-11-23")
    assert out["imported"] == 2 and out["skipped"]["medicare"] == 3


def test_florida_callback_waits_for_the_24_hour_window(env):
    env.settings.dials_per_day = 3
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1, state="FL")
    first = env.clock["now"]
    for _ in range(3):
        env.engine.tick(env.db, env.tenant)
        _ev(env, _cold_atts(env, ("DIALING",))[0], "timeout")
        env.clock["now"] += timedelta(seconds=schedule.REDIAL_GAP_SECONDS)
    lead = _lead(env, _cold_atts(env)[0])
    lead.status, lead.next_dial_at = "CALLBACK", env.clock["now"]      # e.g. hung up on hold earlier
    env.db.flush()
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 3                                        # a 4th call in 24 h is illegal in FL
    lead = _lead(env, _cold_atts(env)[0])
    assert lead.status == "CALLBACK" and lead.next_dial_at == first + timedelta(hours=24, seconds=1)


def test_number_cap_rest_and_health(env, monkeypatch):
    from app.cold_dialer import lists
    from app.models.sms import VoiceCallAttempt
    from app.voice_dialer import service as vs

    NY1, NY2 = "+12125550101", "+12125550102"
    monkeypatch.setattr(vs, "fleet_numbers", lambda: [NY1, NY2])
    env.settings.number_daily_cap = 10
    env.settings.warmup = False
    for i in range(10):
        env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number=f"+1305555{3000 + i}", from_number=NY1,
                                    direction="outbound", status="NO_ANSWER", created_at=env.clock["now"]))
    env.db.flush()
    assert env.real_caller_id(env.db, env.tenant, state="NY") == NY2          # NY1 hit today's cap
    env.engine.rest_number(env.db, env.tenant, NY2, 3)
    assert env.real_caller_id(env.db, env.tenant, state="NY") is None         # nothing usable: no dialing
    health = {n["number"]: n for n in lists.number_health(env.db, env.settings, env.clock["now"])}
    assert health[NY1]["calls_today"] == 10 and health[NY1]["usable"] is False
    assert health[NY2]["rested_until"] and health[NY2]["usable"] is False
    env.engine.rest_number(env.db, env.tenant, NY2, 0)
    assert env.real_caller_id(env.db, env.tenant, state="NY") == NY2
    env.settings.warmup = True                                                # NY2 never called -> 20 today
    assert lists.number_health(env.db, env.settings, env.clock["now"])[1]["cap_today"] == 10


def test_admin_sets_which_calls_an_agent_takes(env):
    from app.voice_dialer import service as vs

    u, a = env.agent("Amy", mode="yes")
    boss, _ = env.agent("Boss", mode="yes")
    vs.assign_mode(env.db, env.tenant, str(boss.id), str(u.id), "cold")
    env.db.refresh(a)
    assert a.voice_mode == "cold" and a.voice_mode_set_by == boss.id and a.voice_mode_set_at
    row = next(r for r in vs.agent_assignments(env.db, env.tenant) if r["user_id"] == str(u.id))
    assert row["mode"] == "cold" and row["mode_label"] == "Power Dialer"
    with pytest.raises(ValueError):
        vs.assign_mode(env.db, env.tenant, str(boss.id), str(u.id), "everything")


def test_admin_sets_every_agent_at_once(env):
    from app.voice_dialer import service as vs

    boss, _ = env.agent("Boss", mode="yes")
    env.agent("Amy", mode="yes")
    env.agent("Bob", mode="cold")
    rows = vs.agent_assignments(env.db, env.tenant)
    vs.assign_mode_all(env.db, env.tenant, str(boss.id), "both")
    after = vs.agent_assignments(env.db, env.tenant)
    assert len(after) == len(rows) and all(r["mode"] == "both" for r in after)
    with pytest.raises(ValueError):
        vs.assign_mode_all(env.db, env.tenant, str(boss.id), "nope")



# ---- pre-dial timing for agents on a call (Stan, 2026-11-26) ---------------------------------

def test_predial_windows_pure():
    m = 60
    # Stan, 2026-12-10: one line from 15 min, none from 20 min
    assert not schedule.predials(4 * m) and not schedule.predials(14.9 * m)   # talking
    assert schedule.predials(15 * m) and schedule.predials(19.9 * m)          # nearly over
    assert not schedule.predials(20 * m) and not schedule.predials(45 * m)    # long call: wait until free
    assert schedule.lines_target(0, 2.0, 0, predial=1) == 1          # one line per nearly-done agent
    assert schedule.lines_target(1, 2.0, 0, predial=1) == 3
    assert schedule.lines_target(0, 2.0, 0, predial=0) == 0


def _on_call(env, user, minutes):
    from app.models.sms import VoiceCallAttempt

    t = env.clock["now"] - timedelta(minutes=minutes)
    env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055559999", direction="outbound",
                                status="CONNECTED", agent_user_id=user.id, created_at=t, answered_at=t,
                                connected_at=t))
    env.db.flush()


def test_disposition_time_dials_nothing_then_dials_when_free(env):
    env.pacing["busy_counts"] = False
    u, a = env.agent("Amy", status="ON_CALL")             # hung up, still marking the disposition
    env.upload(4)
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []
    a.status = "AVAILABLE"                                 # disposition saved
    env.db.flush()
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 2                            # full lines again


def test_agent_on_call_gets_one_line_only_near_the_end(env):
    env.pacing["busy_counts"] = False
    u, a = env.agent("Amy", status="ON_CALL")
    env.upload(6)
    _on_call(env, u, 6)                                    # 6 min in: nothing
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []
    env.clock["now"] += timedelta(minutes=10)              # 16 min: one line
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 1
    for att in _cold_atts(env, ("DIALING",)):
        _ev(env, att, "timeout")
    env.clock["now"] += timedelta(minutes=5)               # 21 min: a long call -> nothing until free
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == 1


def test_long_call_alert_never_touches_the_call(env):
    from app.models.sms import VoiceCallAttempt

    env.pacing["busy_counts"] = False
    u, a = env.agent("Amy", status="ON_CALL")
    _on_call(env, u, 21)
    cap = env.engine.agent_capacity(env.db, env.tenant)
    assert cap["on_call"] == 1 and cap["long_calls"][0]["minutes"] == 21
    env.engine.tick(env.db, env.tenant)
    assert env.hangups == [] and env.db.query(VoiceCallAttempt).filter(
        VoiceCallAttempt.agent_user_id == u.id, VoiceCallAttempt.status == "CONNECTED").count() == 1


def test_call_timing_settings_must_go_up(env):
    with pytest.raises(ValueError):
        env.engine.update_settings(env.db, env.tenant, {"predial_after_min": 8, "long_call_min": 7})
    out = env.engine.update_settings(env.db, env.tenant, {"predial_after_min": 4, "long_call_min": 6,
                                                          "problem_predial_min": 12, "long_call_alert_min": 25})
    assert (out["predial_after_min"], out["long_call_min"], out["problem_predial_min"], out["long_call_alert_min"]) == (4, 6, 12, 25)


# ---- agents per list (Stan, 2026-11-30: Medicare agents -> Medicare lists, ACA -> ACA) ----

def _upload_for(env, who, n=4, start=0):
    from app.cold_dialer import lists

    rows = "\n".join(f"P{start + i},T,30555{start + 70000 + i},NY" for i in range(n))
    return lists.upload(env.db, env.tenant, "First Name,Last Name,Phone,State\n" + rows, "x.csv", None,
                        dnc_checked_on=ET_10AM.date(), agent_ids=[str(u.id) for u in who])


def _list_of(env, att):
    return str(_lead(env, att).list_id)


def test_a_list_is_dialed_only_for_its_own_agents(env):
    env.pacing["busy_counts"] = False
    env.settings.lines_per_agent = 1.0
    aca, _ = env.agent("Aca")
    med, m = env.agent("Med", status="ON_CALL")          # finishing a lead: takes nothing now
    med_list = _upload_for(env, [med], start=0)
    aca_list = _upload_for(env, [aca], start=100)
    env.engine.tick(env.db, env.tenant)
    atts = _cold_atts(env, ("DIALING",))
    assert len(atts) == 1 and _list_of(env, atts[0]) == aca_list["id"]   # older Medicare list waits
    m.status = "AVAILABLE"
    env.db.flush()
    env.engine.tick(env.db, env.tenant)
    atts = _cold_atts(env, ("DIALING",))
    assert sorted(_list_of(env, a) for a in atts) == sorted([aca_list["id"], med_list["id"]])


def test_an_answer_goes_only_to_the_lists_agents(env):
    env.settings.lines_per_agent = 1.0
    aca, _ = env.agent("Aca")
    med, _ = env.agent("Med")
    env.engine.tick(env.db, env.tenant)
    _upload_for(env, [med], n=1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env, ("DIALING",))[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert str(att.agent_user_id) == str(med.id)


def test_list_agents_can_be_changed_and_cleared(env):
    from app.cold_dialer import lists

    aca, _ = env.agent("Aca")
    med, _ = env.agent("Med")
    out = _upload_for(env, [med], n=1)
    assert [a["name"] for a in out["agents"]] == ["Med T"] and out["agents_online"] == 1
    out = lists.set_agents(env.db, env.tenant, out["id"], [str(aca.id), str(med.id), str(aca.id)])
    assert [a["user_id"] for a in out["agents"]] == [str(aca.id), str(med.id)]
    out = lists.set_agents(env.db, env.tenant, out["id"], [])
    assert out["agents"] is None and out["agents_online"] == 2          # every Power Dialer agent
    with pytest.raises(ValueError):
        lists.set_agents(env.db, env.tenant, out["id"], [str(uuid.uuid4())])


def test_medicare_rows_kept_with_permission(env):
    from app.cold_dialer import lists

    csv = "Name,Phone,State,Plan\nAnn Lee,3055552101,NY,Medicare Advantage\nBob Ray,3055552102,NY,ACA\n"
    out = lists.upload(env.db, env.tenant, csv, "m.csv", None, dnc_checked_on="2026-11-23", medicare_ok=True)
    assert out["imported"] == 2 and out["skipped"]["medicare"] == 0 and out["medicare_ok"] is True


# ---- Stan, 2026-12-05: live people cut off as "voicemail" ---------------------------------------

def _answered(env, *, free=True):
    amy, _ = env.agent("Amy", status="AVAILABLE" if free else "ON_CALL")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    return att


def test_voicemail_verdict_after_card_shows_never_cuts_the_call(env):
    att = _answered(env)
    assert att.status == "CONNECTED"
    env.clock["now"] += timedelta(seconds=5)          # the agent sees the card, they are talking
    _ev(env, att, "machine")
    assert att.status == "CONNECTED" and att.call_uuid not in env.hangups
    assert _lead(env, att).status == "REACHED"        # the agent decides (marks Voicemail if it was one)


def test_voicemail_verdict_while_card_hidden_still_drops(env):
    att = _answered(env)
    env.clock["now"] += timedelta(seconds=1)
    _ev(env, att, "machine")
    assert att.status == "MACHINE" and att.call_uuid in env.hangups
    assert _lead(env, att).status == "READY"


def test_voicemail_verdict_on_hold_keeps_them_waiting(env):
    att = _answered(env, free=False)
    assert att.status == "HOLDING"
    env.clock["now"] += timedelta(seconds=5)          # past the 4 s drop window
    _ev(env, att, "machine")
    assert att.status == "HOLDING" and att.call_uuid not in env.hangups
    _ev(env, att, "completed")                        # it hung up by itself: a machine after all
    lead = _lead(env, att)
    assert att.status == "MACHINE" and lead.status == "READY" and lead.last_result != "CALLBACK"


# ---- Stan, 2026-12-05: sold clients kept getting called ---------------------------------------

def _sale(env, phone):
    from app.models.agent import Agent
    from app.models.compliance import Deal
    from app.models.user import User

    u = User(tenant_id=env.tenant, email=f"seller-{uuid.uuid4().hex[:6]}@t.test", password_hash="x",
             first_name="Sel", last_name="Ler", role="agent", status="active")
    env.db.add(u)
    env.db.flush()
    a = Agent(tenant_id=env.tenant, user_id=u.id)
    env.db.add(a)
    env.db.flush()
    env.db.add(Deal(tenant_id=env.tenant, agent_id=a.id, customer_phone=phone, carrier="X", carrier_key="x",
                    state="NY"))
    env.db.commit()


def test_sold_numbers_skipped_on_upload(env):
    _sale(env, "(305) 555-1001")
    out = env.upload(3)                                # 3055551000..1002
    assert out["imported"] == 2 and out["skipped"]["sold"] == 1


def test_sale_logged_after_upload_is_never_dialed(env):
    from app.models.cold_dialer import ColdLead

    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)                                      # 3055551000
    _sale(env, "+1 305 555 1000")
    env.engine.tick(env.db, env.tenant)
    assert env.dialed == []
    env.db.expire_all()
    assert env.db.query(ColdLead).filter(ColdLead.tenant_id == env.tenant).one().status == "SOLD"


def test_agent_marked_sale_counts_as_sold(env):
    from app.compliance.sold import is_sold, sold_numbers
    from app.models.sms import VoiceCallAttempt

    env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number="+13055552000", direction="outbound",
                                status="COMPLETED", disposition="SALE"))
    env.db.flush()
    assert is_sold(env.db, env.tenant, "305-555-2000")
    assert not is_sold(env.db, env.tenant, "305-555-2001")
    assert sold_numbers(env.db, env.tenant, ["(305) 555-2000", "13055552001"]) == {"3055552000"}


def test_list_says_when_nobody_is_due_until_tomorrow(env):
    from app.cold_dialer import lists

    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    out = env.upload(2)
    row = lists.list_dict(env.db, env.db.get(lists.ColdList, out["id"]))
    assert row["due_now"] == 2 and row["later"] == 0 and row["next_due_at"] is None
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env, ("DIALING",))[0]
    _ev(env, att, "busy")                              # rejected: today's try for this person is over
    env.db.expire_all()
    row = lists.list_dict(env.db, env.db.get(lists.ColdList, out["id"]))
    assert row["later"] == 1 and row["due_now"] == 1   # one waits for tomorrow, the other is still due
    assert row["next_due_at"].startswith("2026-11-24")


def test_stuck_connecting_callers_are_closed_so_dialing_goes_on(env):
    """Two callers stuck "connecting" (server restart mid hand-off) used to stop all
    dialing for good: they counted as the 2-person queue forever."""
    from app.models.sms import VoiceCallAttempt

    env.agent("Amy")
    env.upload(3)
    old = env.clock["now"] - timedelta(minutes=20)
    for p in ("+13055559001", "+13055559002"):
        env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number=p, direction="inbound", status="BRIDGING",
                                    call_uuid="leg-" + p, created_at=old, answered_at=old))
    env.db.flush()
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) > 0
    assert env.db.query(VoiceCallAttempt).filter(VoiceCallAttempt.tenant_id == env.tenant,
                                                 VoiceCallAttempt.status == "BRIDGING").count() == 0



# ---- Stan, 2026-12-06: wait up to 2 s on pickup for the voicemail detector -----------------

def _picked_up(env, free=True):
    env.agent("Amy", status="AVAILABLE" if free else "ON_CALL")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    script, _ = env.calls.on_answer(env.db, att, att.call_uuid)
    return att, script


def test_pickup_waits_in_silence_for_the_detector(env):
    att, script = _picked_up(env)
    assert [s["action"] for s in script] == ["pause", "redirect"] and script[0]["length"] == 2
    assert "w=1" in script[1]["url"]
    assert att.status not in ("CONNECTED", "HOLDING") and att.amd == "waiting" and env.transfers == []


def test_voicemail_in_the_wait_never_reaches_an_agent(env):
    att, _ = _picked_up(env)
    env.clock["now"] += timedelta(seconds=1)
    _ev(env, att, "machine")
    assert att.status == "MACHINE" and att.call_uuid in env.hangups and att.agent_user_id is None
    assert env.transfers == [] and _lead(env, att).status == "READY"
    script, _ = env.calls.on_answer(env.db, att, att.call_uuid, waited=True)   # the late redirect
    assert script == [{"action": "talk", "text": "Goodbye."}]


def test_a_person_is_put_through_at_once_and_the_card_shows(env):
    from app.voice_dialer import service as vs

    att, _ = _picked_up(env)
    _ev(env, att, "human")
    assert att.status == "CONNECTED" and att.call_uuid in env.transfers   # moved to the agent by transfer
    assert vs.card_wait(att, env.clock["now"]) == 0
    script, _ = env.calls.on_answer(env.db, att, att.call_uuid, waited=True)  # the timer, too late
    assert att.status == "CONNECTED" and script and script[0]["action"] != "pause"


def test_no_verdict_in_2s_puts_them_through_card_hidden_till_4s(env):
    from app.voice_dialer import service as vs

    att, _ = _picked_up(env)
    env.clock["now"] += timedelta(seconds=2)
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "CONNECTED" and att.amd is None
    assert 1.9 <= vs.card_wait(att, env.clock["now"]) <= 2.0       # until 4 s after pickup
    env.clock["now"] += timedelta(seconds=1.5)                       # 3.5 s: still dropped
    _ev(env, att, "machine")
    assert att.status == "MACHINE" and att.call_uuid in env.hangups


def test_voicemail_after_4s_stays_with_the_agent(env):
    att, _ = _picked_up(env)
    env.clock["now"] += timedelta(seconds=2)
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    env.clock["now"] += timedelta(seconds=2.5)                       # 4.5 s after pickup
    _ev(env, att, "machine")
    assert att.status == "CONNECTED" and att.call_uuid not in env.hangups


def test_voicemail_on_hold_inside_4s_is_hung_up(env):
    att, _ = _picked_up(env, free=False)
    env.clock["now"] += timedelta(seconds=2)
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)
    assert att.status == "HOLDING"
    env.clock["now"] += timedelta(seconds=1)
    _ev(env, att, "machine")
    assert att.status == "MACHINE" and att.call_uuid in env.hangups


def test_pause_becomes_texml():
    from app.voice_dialer import telnyx

    xml = telnyx.to_texml([{"action": "pause", "length": 2}, {"action": "redirect", "url": "https://x.test/a?w=1"}])
    assert '<Pause length="2"/>' in xml and "<Redirect" in xml



# ---- Stan, 2026-12-06: one history per phone number (re-upload continues) -------------------

def _finish_todays_try(env):
    """Dial the single lead (no answer) until its attempt is over."""
    for _ in range(schedule.dials_per_day(env.settings.dials_per_day)):
        env.engine.tick(env.db, env.tenant)
        att = _cold_atts(env, ("DIALING",))[0]
        _ev(env, att, "timeout")
        env.clock["now"] += timedelta(seconds=schedule.REDIAL_GAP_SECONDS)
    return att


def test_reupload_after_remove_continues_and_never_calls_twice_a_day(env):
    from app.cold_dialer import lists

    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    first = env.upload(1)
    _finish_todays_try(env)
    lists.remove(env.db, env.tenant, first["id"])
    n = len(env.dialed)
    again = env.upload(1)                               # the same file, uploaded again
    assert again["imported"] == 1 and again["continued"] == 1
    env.engine.tick(env.db, env.tenant)
    assert len(env.dialed) == n                         # not called again today
    from app.models.cold_dialer import ColdLead

    env.db.expire_all()
    lead = env.db.query(ColdLead).filter(ColdLead.list_id == again["id"]).one()
    assert lead.days_tried == 1 and schedule.hours_tried_list(lead.hours_tried) == [10]
    assert lead.set_date == date(2026, 11, 23)          # today's try is remembered


def test_reupload_mid_attempt_counts_it_as_todays_try(env):
    from app.cold_dialer import lists
    from app.models.cold_dialer import ColdLead

    env.settings.dials_per_day = 3
    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    first = env.upload(1)
    env.engine.tick(env.db, env.tenant)
    _ev(env, _cold_atts(env, ("DIALING",))[0], "timeout")   # 1 of 3 dials
    lists.remove(env.db, env.tenant, first["id"])
    again = env.upload(1)
    env.db.expire_all()
    lead = env.db.query(ColdLead).filter(ColdLead.list_id == again["id"]).one()
    assert lead.set_dials == 0 and lead.days_tried == 1 and lead.next_dial_at > env.clock["now"]


def test_talked_to_an_agent_lately_is_not_uploaded_again(env):
    from app.cold_dialer import lists

    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    env.upload(1)
    env.engine.tick(env.db, env.tenant)
    att = _cold_atts(env)[0]
    env.calls.on_answer(env.db, att, att.call_uuid, waited=True)   # talked to Amy -> REACHED
    out = env.upload(2)
    assert out["imported"] == 1 and out["skipped"]["talked"] == 1


def test_fl_limit_counts_every_list(env):
    from app.models.cold_dialer import ColdLead
    from app.models.sms import VoiceCallAttempt

    env.upload(1, state="FL")
    env.db.expire_all()
    lead = env.db.query(ColdLead).filter(ColdLead.tenant_id == env.tenant).one()
    for k in range(3):   # three calls to the same number from an older (removed) row
        env.db.add(VoiceCallAttempt(tenant_id=env.tenant, phone_number=lead.phone_number, direction="outbound",
                                    status="NO_ANSWER", created_at=env.clock["now"] - timedelta(hours=k + 1)))
    env.db.flush()
    assert len(env.engine._recent_dials(env.db, lead, env.clock["now"])) == 3


def test_undo_remove_brings_people_back_unless_uploaded_again(env):
    from app.cold_dialer import lists
    from app.models.cold_dialer import ColdLead

    a = env.upload(2)
    lists.remove(env.db, env.tenant, a["id"])
    assert [r["id"] for r in lists.removed_lists(env.db, env.tenant)] == [a["id"]]
    env.clock["now"] += timedelta(minutes=1)
    env.upload(1)                                         # one of them uploaded again since
    out = lists.restore(env.db, env.tenant, a["id"])
    assert out["status"] == "PAUSED" and out["restored"] == 1 and out["kept_removed"] == 1
    env.db.expire_all()
    assert sorted(l.status for l in env.db.query(ColdLead).filter(ColdLead.list_id == a["id"])) == ["READY", "REMOVED"]


def test_dial_again_only_once_everyone_was_called(env):
    import pytest as _pt
    from app.cold_dialer import lists
    from app.models.cold_dialer import ColdLead

    env.agent("Amy")
    env.settings.lines_per_agent = 1.0
    out = env.upload(1)
    with _pt.raises(ValueError, match="haven't been called yet"):
        lists.dial_again(env.db, env.tenant, out["id"])
    _finish_todays_try(env)
    res = lists.dial_again(env.db, env.tenant, out["id"])
    assert res["restarted"] == 1 and res["never_dialed"] == 0
    env.db.expire_all()
    lead = env.db.query(ColdLead).filter(ColdLead.list_id == out["id"]).one()
    assert lead.status == "READY" and lead.hours_tried == 0 and lead.set_date is not None   # still not again today


def test_our_test_phones_are_never_sold(env, monkeypatch):
    from app.compliance.sold import is_sold
    from app.core.config import settings

    monkeypatch.setattr(settings, "SOLD_CHECK_EXEMPT_NUMBERS", "+13055553000")
    _sale(env, "(305) 555-3000")
    _sale(env, "(305) 555-3001")
    assert not is_sold(env.db, env.tenant, "+1 305 555 3000")      # test phone: sale ignored
    assert is_sold(env.db, env.tenant, "305-555-3001")


def test_why_idle_names_the_yes_reply_holding_the_agent(env, monkeypatch):
    """Stan, 2026-12-10 "dialer isn't dialing": the page now says why."""
    env.agent("Bo", mode="both")
    env.upload(4)
    _yes_lead(env, monkeypatch)
    from app.cold_dialer import lists

    live = lists.overview(env.db, env.tenant)["live"]
    assert "YES replies" in (live["why_idle"] or "")


# ---- the human gate (Stan's voicemail PDF, 2026-12-10) -----------------------------------

@pytest.fixture
def gated(env, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "VOICE_HUMAN_GATE", True)
    return env


def test_gate_pickup_waits_up_to_5s_in_silence(gated):
    att, script = _picked_up(gated)
    assert [s["action"] for s in script] == ["pause", "redirect"] and script[0]["length"] == 5
    assert att.amd == "waiting" and att.agent_user_id is None and gated.transfers == []


def test_gate_no_verdict_in_5s_is_dropped_never_given_to_an_agent(gated):
    att, _ = _picked_up(gated)
    gated.clock["now"] += timedelta(seconds=2)
    script, _ = gated.calls.on_answer(gated.db, att, att.call_uuid, waited=True)   # early redirect
    assert script[0]["action"] == "pause" and att.status not in ("CONNECTED", "HOLDING")
    gated.clock["now"] += timedelta(seconds=3)
    script, _ = gated.calls.on_answer(gated.db, att, att.call_uuid, waited=True)
    assert script == [] and att.status == "MACHINE" and att.agent_user_id is None
    assert att.call_uuid in gated.hangups and att.error == "no person confirmed"
    assert _lead(gated, att).status == "READY"            # dialed again later, like a voicemail


def test_gate_unknown_verdict_is_dropped(gated):
    att, _ = _picked_up(gated)
    _ev(gated, att, "unknown")
    assert att.status == "MACHINE" and att.agent_user_id is None and gated.transfers == []


def test_gate_person_is_put_through_at_once_card_showing(gated):
    from app.voice_dialer import service as vs

    att, _ = _picked_up(gated)
    gated.clock["now"] += timedelta(seconds=1)
    _ev(gated, att, "human")
    assert att.status == "CONNECTED" and att.call_uuid in gated.transfers
    assert vs.card_wait(att, gated.clock["now"]) == 0
    gated.clock["now"] += timedelta(seconds=5)
    script, _ = gated.calls.on_answer(gated.db, att, att.call_uuid, waited=True)   # the timer, too late
    assert att.status == "CONNECTED" and script and script[0]["action"] != "pause"


def test_gate_nobody_free_a_person_still_waits_on_hold(gated):
    att, _ = _picked_up(gated, free=False)
    _ev(gated, att, "human")
    assert att.status == "HOLDING"


def test_answered_by_unknown_is_not_a_person():
    from app.voice_dialer import telnyx

    assert telnyx.normalize({"CallSid": "c", "AnsweredBy": "unknown"})["status"] == "unknown"
    assert telnyx.normalize({"CallSid": "c", "AnsweredBy": "human"})["status"] == "human"
    assert telnyx.normalize({"CallSid": "c", "AnsweredBy": "machine_start"})["status"] == "machine"
    assert telnyx.normalize({"CallSid": "c", "AnsweredBy": "fax"})["status"] == "machine"
