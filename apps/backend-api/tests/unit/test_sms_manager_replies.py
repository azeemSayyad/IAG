"""SMS Manager campaign replies -> the agents' lead pool.

A text from an SMS Manager campaign (communication_provider.GatewayService saves it
as an OUTBOUND SmsMessage with sender_type SMS_CAMPAIGN). Replies are classified
exactly like the Auto Dialer's (replies.classify): positive -> the lead pool as HOT
(offered as a popup to an agent who joined the queue), never the dialer's call
list, even with the dialer on; STOP / no -> Do-Not-Call. Local Postgres, rolled back.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.ai.services.communication_provider import SMS_MANAGER_SENDER
from app.voice_dialer import service

REAL_IN_HOURS = service.in_calling_hours
PHONE = "+13055550888"
OUR_NUMBER = "+15550000000"


def _db_or_skip():
    try:
        from sqlalchemy import text
        from app.core.database import engine

        conn = engine.connect()
        conn.execute(text("select 1 from sms_leads limit 1"))
        conn.rollback()
        return conn
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")


@pytest.fixture
def env(monkeypatch):
    from sqlalchemy.orm import Session

    from app.models.tenant import Tenant

    conn = _db_or_skip()
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(service.telnyx, "available", lambda: True)   # dialer "on"
    monkeypatch.setattr(service, "_tick_later", lambda *a, **k: None)
    monkeypatch.setattr(service, "tick", lambda *a, **k: [])
    monkeypatch.setattr(service, "in_calling_hours", lambda *a, **k: True)  # see the hours test
    tenant = Tenant(name="sms-manager-reply-test")
    db.add(tenant)
    db.flush()
    s = service.get_settings(db, str(tenant.id))
    s.enabled = True
    db.flush()
    try:
        yield db, str(tenant.id)
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _text(db, tid, sender_type, ago_min=5, phone=PHONE):
    from app.models.sms import SmsMessage

    db.add(SmsMessage(tenant_id=tid, phone_number=phone, direction="OUTBOUND", body="Hey Ann, ...",
                      sender_type=sender_type, status="SENT", provider="telnyx",
                      provider_message_id="m-" + uuid.uuid4().hex[:8],
                      created_at=datetime.now(timezone.utc) - timedelta(minutes=ago_min)))
    db.flush()


def _reply(db, tid, text, phone=PHONE):
    res, _ = service.on_inbound_sms(db, tid, phone, OUR_NUMBER, text, message_id="in-" + uuid.uuid4().hex[:8])
    return res, service.find_lead(db, tid, phone)


def _agent_in_queue(db, tid):
    from app.models.sms import SmsQueueAgent
    from app.models.user import User

    u = User(tenant_id=tid, email=f"a-{uuid.uuid4().hex[:6]}@t.test", password_hash="x",
             first_name="Ana", last_name="T", role="agent", status="active")
    db.add(u)
    db.flush()
    db.add(SmsQueueAgent(tenant_id=tid, user_id=u.id, status="AVAILABLE", voice_ready=False,
                         last_active_at=datetime.now(timezone.utc)))
    db.flush()
    return u


@pytest.mark.parametrize("text", ["YES", "yes please", "who is this?"])
def test_positive_reply_goes_to_the_pool_not_the_dial_list(env, text):
    db, tid = env
    _text(db, tid, SMS_MANAGER_SENDER)
    res, lead = _reply(db, tid, text)
    assert res["result"] == "yes_to_pool"
    assert lead.status == "QUEUED" and lead.priority == "HOT" and lead.next_dial_at is None


def test_pool_lead_pops_up_for_an_agent_in_the_queue(env):
    db, tid = env
    u = _agent_in_queue(db, tid)
    _text(db, tid, SMS_MANAGER_SENDER)
    _res, lead = _reply(db, tid, "YES")
    db.refresh(lead)
    assert lead.status == "ASSIGNED" and str(lead.assigned_agent_id) == str(u.id)


def test_stop_is_do_not_call(env):
    from app.sms_queue.services import queue_service as qs

    db, tid = env
    _text(db, tid, SMS_MANAGER_SENDER)
    res, lead = _reply(db, tid, "STOP")
    assert res["kind"] == "STOP" and qs.is_dnc(db, tid, PHONE)
    assert lead.status != "QUEUED"


def test_a_newer_auto_dialer_text_takes_the_number_back(env):
    db, tid = env
    _text(db, tid, SMS_MANAGER_SENDER, ago_min=60)
    _text(db, tid, "AGENT", ago_min=5)          # inbox text from the Auto Dialer
    res, lead = _reply(db, tid, "YES")
    assert res["result"] == "ready_to_call" and lead.status == "READY_TO_CALL"


# ---- A YES goes to the first free agent in ANY system (Stan, 2026-12-09) ----

def test_dialer_yes_pops_up_for_a_free_lead_manager_agent(env):
    """Auto Dialer on, nobody on the dialer: the YES must not sit in "Waiting to call"."""
    db, tid = env
    u = _agent_in_queue(db, tid)
    _text(db, tid, "AGENT")
    res, lead = _reply(db, tid, "YES")
    db.refresh(lead)
    assert res["result"] == "ready_to_call"
    assert lead.status == "ASSIGNED" and str(lead.assigned_agent_id) == str(u.id)


def test_waiting_yes_reaches_an_agent_who_joins_later(env):
    from app.sms_queue.services import queue_service as qs

    db, tid = env
    _text(db, tid, "AGENT")
    _res, lead = _reply(db, tid, "YES")
    assert lead.status == "READY_TO_CALL"
    u = _agent_in_queue(db, tid)
    qs.assign_next(db, tid)
    db.refresh(lead)
    assert lead.status == "ASSIGNED" and str(lead.assigned_agent_id) == str(u.id)


def test_yes_is_offered_before_uploaded_list_rows(env):
    from app.models.sms import SmsLead
    from app.sms_queue.services import queue_service as qs

    db, tid = env
    db.add(SmsLead(tenant_id=tid, phone_number="+13055550777", status="QUEUED", source="CSV_DIRECT",
                   created_at=datetime.now(timezone.utc) - timedelta(days=2)))
    _text(db, tid, "AGENT")
    _res, lead = _reply(db, tid, "YES")
    assert qs._next_queued_lead(db, tid).id == lead.id


def test_a_lead_the_dialer_claimed_is_never_offered(env):
    from app.models.sms import SmsLead
    from app.sms_queue.services import queue_service as qs

    db, tid = env
    _text(db, tid, "AGENT")
    _res, lead = _reply(db, tid, "YES")
    picked = qs._next_queued_lead(db, tid)
    assert picked.id == lead.id
    # The dialer wins the race between the pool reading it and claiming it.
    db.query(SmsLead).filter(SmsLead.id == lead.id).update({"status": "DIALING"}, synchronize_session=False)
    _agent_in_queue(db, tid)
    orig = qs._next_queued_lead
    qs_next = lambda *a, **k: picked  # noqa: E731 - the stale read
    try:
        qs._next_queued_lead = qs_next
        events = qs._try_assign(db, tid)
    finally:
        qs._next_queued_lead = orig
    db.refresh(lead)
    assert lead.status == "DIALING" and lead.assigned_agent_id is None
    assert not [e for e in events if e["event"] == "sms:lead_assigned"]


def test_yes_on_an_open_popup_stays_with_that_agent(env):
    db, tid = env
    u = _agent_in_queue(db, tid)
    _text(db, tid, SMS_MANAGER_SENDER)
    _res, lead = _reply(db, tid, "who is this?")
    db.refresh(lead)
    assert lead.status == "ASSIGNED"
    _text(db, tid, "AGENT", ago_min=0)
    res, lead = _reply(db, tid, "YES")
    db.refresh(lead)
    assert res["result"] == "yes_already_active"
    assert lead.status == "ASSIGNED" and str(lead.assigned_agent_id) == str(u.id)


def test_dialer_yes_waits_for_the_clients_calling_hours(env, monkeypatch):
    from app.sms_queue.services import queue_service as qs

    db, tid = env
    monkeypatch.setattr(service, "in_calling_hours", lambda *a, **k: False)   # 11 pm their time
    u = _agent_in_queue(db, tid)
    _text(db, tid, "AGENT")
    _res, lead = _reply(db, tid, "YES")
    db.refresh(lead)
    assert lead.status == "READY_TO_CALL" and lead.assigned_agent_id is None
    monkeypatch.setattr(service, "in_calling_hours", lambda *a, **k: True)    # 8 am
    qs.assign_next(db, tid)
    db.refresh(lead)
    assert lead.status == "ASSIGNED" and str(lead.assigned_agent_id) == str(u.id)


def test_in_calling_hours_uses_the_dialing_rules(env, monkeypatch):
    from app.models.sms import SmsLead

    db, tid = env
    monkeypatch.setattr(service.telnyx, "simulating", lambda: False)   # no dev "ignore hours"
    lead = SmsLead(tenant_id=tid, phone_number="+13055550666", status="READY_TO_CALL",
                   details={"fields": [["State", "FL"]]})
    db.add(lead)
    db.flush()
    noon = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)      # 12 pm Eastern
    night = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)     # 11 pm Eastern
    assert REAL_IN_HOURS(db, lead, noon)
    assert not REAL_IN_HOURS(db, lead, night)
