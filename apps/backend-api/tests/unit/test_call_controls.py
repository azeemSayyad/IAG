"""Call controls (Stan, 2026-12-18): hold + blind transfer (app/voice_dialer/call_controls.py).

Same setup as test_inbound_calls (local Postgres, rolled back, carrier replaced by a
recorder): an inbound caller is bridged to an agent, then held / transferred.
"""
import pytest

from app.models.sms import SmsLead, SmsQueueAgent, VoiceCallAttempt
from app.voice_dialer import call_controls as cc, inbound, service
from tests.unit.test_inbound_calls import PHONE, _call, env  # noqa: F401 (fixture)


@pytest.fixture
def live(env, monkeypatch):  # noqa: F811
    holds = []
    monkeypatch.setattr(service.telnyx, "hold", lambda room, leg, on, url: holds.append((room, leg, on)))
    monkeypatch.setattr(cc.carrier, "simulating", lambda: False)
    amy, amy_row = env.agent("Amy")
    _, _, att = _call(env)
    assert att.status == "CONNECTED" and str(att.agent_user_id) == str(amy.id)
    env.transfers.clear()
    env.holds = holds
    return env, amy, amy_row, att


def _row(e, user):
    return e.db.query(SmsQueueAgent).filter(SmsQueueAgent.tenant_id == e.tenant, SmsQueueAgent.user_id == user.id).one()


def test_hold_and_resume(live):
    e, amy, _, att = live
    out = cc.set_hold(e.db, e.tenant, str(amy.id), True)
    assert out["on_hold"] is True and e.holds[-1] == (service.call_room(att), att.call_uuid, True)
    assert service.attempt_dict(att)["on_hold"] is True
    out = cc.set_hold(e.db, e.tenant, str(amy.id), False)
    assert out["on_hold"] is False and e.holds[-1][2] is False


def test_hold_needs_a_live_call(env):  # noqa: F811
    amy, _ = env.agent("Amy")
    with pytest.raises(cc.ControlError):
        cc.set_hold(env.db, env.tenant, str(amy.id), True)


def test_transfer_needs_the_admins_ok(live):
    e, amy, _, _ = live
    bob, _ = e.agent("Bob")
    with pytest.raises(cc.ControlError) as err:
        cc.transfer_to_agent(e.db, e.tenant, str(amy.id), str(bob.id))
    assert err.value.status == 403


def test_transfer_to_a_free_agent_moves_the_call(live):
    e, amy, amy_row, att = live
    amy_row.can_transfer = True
    bob, bob_row = e.agent("Bob")
    e.db.commit()
    cc.set_hold(e.db, e.tenant, str(amy.id), True)

    out, events = cc.transfer_to_agent(e.db, e.tenant, str(amy.id), str(bob.id))
    assert out["ok"]
    e.db.refresh(att)
    lead = e.db.query(SmsLead).filter(SmsLead.id == att.sms_lead_id).one()
    assert str(att.agent_user_id) == str(bob.id) and str(att.transferred_from_user_id) == str(amy.id)
    assert att.status == "CONNECTED" and att.on_hold_at is None          # unheld for Bob
    assert str(lead.assigned_agent_id) == str(bob.id)
    assert str(_row(e, bob).current_lead_id) == str(lead.id) and _row(e, bob).status == "ON_CALL"
    assert _row(e, amy).current_lead_id is None and _row(e, amy).status == "AVAILABLE"
    assert e.transfers == ["leg-Bob", "leg-Amy"]                        # Bob in first, then Amy out
    assert str(inbound.owner_for(e.db, e.tenant, PHONE)) == str(bob.id)
    assert any(x["event"] == "voice:connected" and x["id"] == str(bob.id) for x in events)
    assert any(x["event"] == "voice:ended" and x["id"] == str(amy.id) and x["data"]["reason"] == "transferred"
               for x in events)
    # Bob's screen now shows the call (agent_state), Amy's doesn't.
    assert service.agent_state(e.db, e.tenant, str(bob.id))["call"]["id"] == str(lead.id)
    assert service.agent_state(e.db, e.tenant, str(amy.id))["call"] is None


def test_transfer_refused_to_a_busy_agent(live):
    e, amy, amy_row, att = live
    amy_row.can_transfer = True
    bob, _ = e.agent("Bob", status="ON_CALL")
    e.db.commit()
    with pytest.raises(cc.ControlError) as err:
        cc.transfer_to_agent(e.db, e.tenant, str(amy.id), str(bob.id))
    assert err.value.status == 409
    e.db.refresh(att)
    assert str(att.agent_user_id) == str(amy.id) and e.transfers == []


def test_transfer_carrier_failure_keeps_the_call(live, monkeypatch):
    e, amy, amy_row, att = live
    amy_row.can_transfer = True
    bob, _ = e.agent("Bob")
    e.db.commit()

    def boom(leg, script):
        raise RuntimeError("down")
    monkeypatch.setattr(service.telnyx, "transfer", boom)
    with pytest.raises(cc.ControlError):
        cc.transfer_to_agent(e.db, e.tenant, str(amy.id), str(bob.id))
    e.db.refresh(att)
    assert str(att.agent_user_id) == str(amy.id)
    assert _row(e, bob).status == "AVAILABLE" and _row(e, bob).current_lead_id is None


def test_transfer_out_to_a_number(live, monkeypatch):
    e, amy, amy_row, att = live
    amy_row.can_transfer = True
    e.db.commit()
    scripts = []
    monkeypatch.setattr(service.telnyx, "transfer", lambda leg, script: scripts.append((leg, script)))
    out, events = cc.transfer_external(e.db, e.tenant, str(amy.id), "(561) 555-0199")
    assert out["to"] == "+15615550199"
    leg, script = scripts[0]
    assert leg == att.call_uuid
    dial = [s for s in script if s["action"] == "connect"][0]
    assert dial["endpoint"][0]["number"] == "+15615550199" and dial["from"]
    assert scripts[1][0] == "leg-Amy"                                     # Amy back to her own room
    e.db.refresh(att)
    assert att.status == "COMPLETED" and att.transferred_to == "+15615550199"
    # Amy still holds the lead: she marks a result as after any call.
    assert _row(e, amy).current_lead_id is not None
    assert any(x["event"] == "voice:ended" and x["data"]["reason"] == "transferred_out" for x in events)


def test_transfer_out_rejects_a_bad_number(live):
    e, amy, amy_row, _ = live
    amy_row.can_transfer = True
    e.db.commit()
    with pytest.raises(cc.ControlError):
        cc.transfer_external(e.db, e.tenant, str(amy.id), "12")


def test_targets_list_free_agents_first(live):
    e, amy, _, _ = live
    e.agent("Zed", status="ON_CALL")
    e.agent("Bob")
    e.agent("Off", line=False)
    out = cc.transfer_targets(e.db, e.tenant, str(amy.id))
    names = [(r["name"], r["free"]) for r in out["agents"]]
    assert names[0] == ("Bob T", True) and ("Zed T", False) in names
    assert all(not n.startswith("Off") for n, _ in names) and out["can_transfer"] is False
