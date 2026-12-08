"""Engage Cloud texting (app/voice_dialer/engage.py, sms_gateway.py, engage_sync.py)
— the parts with no database. The full conversation across the provider switch
runs against the real database in test_hs_text_campaigns.py."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.core.config import settings
from app.voice_dialer import campaigns, engage, engage_sync, service, sms_gateway, telnyx

ENGAGE_NUMS = "+1 (912) 394-3432, 9125204849"
TELNYX_NUMS = "+15615550100,+15615550101"


@pytest.fixture
def setup(monkeypatch):
    """Engage Cloud fully configured (fake network), Telnyx with two numbers."""
    monkeypatch.setattr(settings, "ENGAGE_SMS_API_TOKEN", "tok")
    monkeypatch.setattr(settings, "ENGAGE_SMS_AGENCY_ID", "87572")
    monkeypatch.setattr(settings, "ENGAGE_SMS_CAMPAIGN_ID", "camp-1")
    monkeypatch.setattr(settings, "ENGAGE_SMS_FROM_NUMBERS", ENGAGE_NUMS)
    monkeypatch.setattr(settings, "TELNYX_FROM_NUMBERS", TELNYX_NUMS)
    monkeypatch.setattr(engage, "_redis", lambda: None)
    monkeypatch.setattr(engage, "_wait_for_send_slot", lambda: True)
    calls = []

    def post(api, body, status=200, payload=None):
        calls.append((api, body))
        return httpx.Response(status, json=payload if payload is not None else {"messageId": 77, "segmentCount": 1},
                              request=httpx.Request("POST", "https://proxy.test"))

    monkeypatch.setattr(engage, "_post", post)
    return SimpleNamespace(calls=calls, monkeypatch=monkeypatch)


def _respond(setup, status, payload=None, exc=None):
    def post(api, body):
        setup.calls.append((api, body))
        if exc:
            raise exc
        return httpx.Response(status, json=payload if payload is not None else {},
                              request=httpx.Request("POST", "https://proxy.test"))
    setup.monkeypatch.setattr(engage, "_post", post)


# ---- configuration --------------------------------------------------------------------

def test_numbers_are_cleaned_and_missing_settings_listed(monkeypatch):
    monkeypatch.setattr(settings, "ENGAGE_SMS_FROM_NUMBERS", ENGAGE_NUMS + ", bad, 912 394 3432")
    assert engage.numbers() == ["+19123943432", "+19125204849"]
    monkeypatch.setattr(settings, "ENGAGE_SMS_API_TOKEN", "tok")
    monkeypatch.setattr(settings, "ENGAGE_SMS_AGENCY_ID", "ab12")       # must be numeric
    monkeypatch.setattr(settings, "ENGAGE_SMS_CAMPAIGN_ID", "")
    assert engage.missing() == ["ENGAGE_SMS_AGENCY_ID", "ENGAGE_SMS_CAMPAIGN_ID"]
    assert not engage.configured()
    assert not engage.simulating()          # a token is set: partly configured is NOT simulated
    assert engage.senders() == []


def test_simulator_only_without_a_token_and_never_in_production(monkeypatch):
    monkeypatch.setattr(settings, "ENGAGE_SMS_API_TOKEN", "")
    monkeypatch.setattr(settings, "VOICE_SIMULATE", True)
    monkeypatch.setattr(settings, "APP_ENV", "development")
    assert engage.simulating() and engage.senders() == [engage.SIM_NUMBER]
    assert engage.send_sms(from_=engage.SIM_NUMBER, to="+13055550101", text="hi").startswith("ec-sim-")
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert not engage.simulating() and not engage.available()


# ---- sending ----------------------------------------------------------------------------

def test_send_builds_their_request_and_prefixes_the_id(setup):
    mid = engage.send_sms(from_="(912) 394-3432", to="305 555 0101", text="Hi. Reply STOP to opt out.")
    assert mid == "ec-77"
    api, body = setup.calls[-1]
    assert api == "SEND_SMS"
    assert body == {"agencyId": 87572, "campaignId": "camp-1", "fromNumber": "+19123943432",
                    "toNumber": "+13055550101", "messageText": "Hi. Reply STOP to opt out."}


def test_send_refuses_numbers_that_are_not_ours_before_calling_them(setup):
    with pytest.raises(engage.EngageError) as e:
        engage.send_sms(from_="+15615550100", to="+13055550101", text="x")
    assert e.value.code == "ECFROM" and not setup.calls


@pytest.mark.parametrize("status,code,retryable", [
    (401, "EC401", False), (403, "EC403", False), (400, "EC400", False),
    (429, "EC429", True),          # refused before sending: queue again
    (500, "EC500", False),         # may have been sent: never twice
])
def test_http_errors(setup, status, code, retryable):
    _respond(setup, status, {"error": "x"})
    with pytest.raises(engage.EngageError) as e:
        engage.send_sms(from_="+19123943432", to="+13055550101", text="x")
    assert (e.value.code, e.value.retryable) == (code, retryable)


def test_network_errors_retry_only_when_nothing_left_us(setup):
    _respond(setup, 0, exc=httpx.ConnectError("refused"))
    with pytest.raises(engage.EngageError) as e:
        engage.send_sms(from_="+19123943432", to="+13055550101", text="x")
    assert e.value.retryable
    _respond(setup, 0, exc=httpx.ReadTimeout("slow"))
    with pytest.raises(engage.EngageError) as e:
        engage.send_sms(from_="+19123943432", to="+13055550101", text="x")
    assert not e.value.retryable


def test_no_send_slot_in_time_is_retryable_and_never_calls_them(setup):
    setup.monkeypatch.setattr(engage, "_wait_for_send_slot", lambda: False)
    with pytest.raises(engage.EngageError) as e:
        engage.send_sms(from_="+19123943432", to="+13055550101", text="x")
    assert e.value.retryable and e.value.code == "ECBUSY" and not setup.calls


def test_one_send_per_second_without_redis(monkeypatch):
    monkeypatch.setattr(engage, "_redis", lambda: None)
    monkeypatch.setattr(engage, "_local_next", {})
    assert engage._take_slot("t", 1000) is True
    assert engage._take_slot("t", 1000) is False


# ---- the gateway --------------------------------------------------------------------------

def test_each_number_goes_through_its_own_provider(setup):
    assert sms_gateway.provider_for("+19123943432") == "engage"
    assert sms_gateway.provider_for("+15615550100") == "telnyx"
    assert sms_gateway.provider_for("+19999999999") == "telnyx"   # unknown = Telnyx, as always

    res = sms_gateway.send(from_="+19123943432", to="+13055550101", text="x")
    assert (res.provider, res.message_id, res.simulated) == ("engage", "ec-77", False)

    seen = []
    setup.monkeypatch.setattr(telnyx, "send_sms", lambda **k: seen.append(k) or "tx-1")
    setup.monkeypatch.setattr(telnyx, "simulating", lambda: False)
    res = sms_gateway.send(from_="+15615550100", to="+13055550101", text="x", webhook_url="https://h")
    assert (res.provider, res.message_id) == ("telnyx", "tx-1") and seen[0]["webhook_url"] == "https://h"


def test_errors_from_both_providers_become_one_error_type(setup):
    def boom(**k):
        raise telnyx.SendError("spam", code="40002")
    setup.monkeypatch.setattr(telnyx, "send_sms", boom)
    with pytest.raises(sms_gateway.SendError) as e:
        sms_gateway.send(from_="+15615550100", to="+13055550101", text="x")
    assert (e.value.code, e.value.retryable, e.value.provider) == ("40002", False, "telnyx")
    assert isinstance(e.value, telnyx.SendError)    # old `except telnyx.SendError` still works

    _respond(setup, 429)
    with pytest.raises(sms_gateway.SendError) as e:
        sms_gateway.send(from_="+19123943432", to="+13055550101", text="x")
    assert e.value.retryable and e.value.provider == "engage"


def test_switch_to_engage_moves_telnyx_clients_to_engage_numbers(setup):
    setup.monkeypatch.setattr(sms_gateway, "active", lambda db, tid: "engage")
    pool = sms_gateway.senders(None, "t")
    assert pool == ["+19123943432", "+19125204849"]
    # Telnyx disabled our account (2026-12-09): a client who knew a Telnyx number moves to Engage…
    assert sms_gateway.can_send_from("+15615550100") is False
    assert campaigns.sender_for("+13055550101", pool, known="+15615550100") in pool
    # …one who knows an Engage number keeps it…
    assert campaigns.sender_for("+13055550101", pool, known="+19125204849") == "+19125204849"
    # …and while texting is on Telnyx, an Engage number a client knows is still kept.
    assert campaigns.sender_for("+13055550101", ["+15615550100"], known="+19125204849") == "+19125204849"
    # A new client gets an Engage number.
    assert campaigns.sender_for("+13055550101", pool) in pool
    # A known number that is no longer ours is not kept.
    assert campaigns.sender_for("+13055550101", pool, known="+17775550000") in pool


def test_switched_to_engage_but_not_set_up_sends_nothing_new(setup):
    setup.monkeypatch.setattr(settings, "ENGAGE_SMS_CAMPAIGN_ID", "")
    setup.monkeypatch.setattr(sms_gateway, "active", lambda db, tid: "engage")
    assert sms_gateway.senders(None, "t") == []          # no silent fallback to Telnyx
    assert "Engage Cloud" in sms_gateway.not_ready(None, "t")


def test_engage_setup_failures_pause_campaigns():
    assert campaigns.failure_action("EC401", "+1")[0] == "pause"
    assert campaigns.failure_action("EC403", "+1")[0] == "pause"
    assert campaigns.failure_action("EC400", "+1") == (None, None)


def test_engage_batch_share_per_tick(setup):
    setup.monkeypatch.setattr(settings, "ENGAGE_SMS_PER_TICK", 2)
    b = sms_gateway.Batch()
    for _ in range(2):
        assert b.room("+19123943432")
        b.add("+19123943432")
    assert not b.room("+19125204849")                     # Engage share used
    assert b.room("+15615550100")                         # Telnyx unaffected


# ---- calls stay on Telnyx -------------------------------------------------------------------

def test_calls_never_use_an_engage_number_as_caller_id(setup):
    class Q:
        def __getattr__(self, name):
            return lambda *a, **k: self
        def all(self):
            return []
    db = SimpleNamespace(query=lambda *a: Q())
    lead = SimpleNamespace(dial_from="+19123943432")       # they know us from an Engage text
    assert service._caller_id(db, "t", lead) in ("+15615550100", "+15615550101")
    lead = SimpleNamespace(dial_from="+15615550101")       # a Telnyx number they know: kept
    assert service._caller_id(db, "t", lead) == "+15615550101"


# ---- polling ------------------------------------------------------------------------------

def test_list_rows_are_normalized():
    rec = engage.record({"messageId": 5, "fromNumber": "+13055550101", "toNumber": "+19123943432",
                         "messageTextContent": "Yes", "messageStatus": "RECEIVED_UNREAD",
                         "messageDirection": "INBOUND", "messageDateTime": "2026-12-08T19:06:12"})
    assert (rec["id"], rec["direction"], rec["text"]) == ("ec-5", "IN", "Yes")
    # Engage sends UTC without a zone: 19:06 UTC = 14:06 Eastern (live, 2026-12-08)
    assert rec["at"] == datetime(2026, 12, 8, 14, 6, 12, tzinfo=engage.ET)
    assert rec["at"].utcoffset() == timedelta(hours=-5)
    assert engage.record({"messageId": 6, "messageDirection": "OUTBOUND",
                          "messageStatus": "SENT_DELIVERED"})["status"] == "delivered"
    assert engage.record({"messageId": 7, "messageDirection": "OUTBOUND",
                          "messageStatus": "PENDING_TO_BE_SENT"})["status"] is None
    assert engage.record({"messageDirection": "INBOUND"}) is None


def test_poll_window_overlaps_and_never_crosses_midnight():
    et = engage.ET
    now = datetime(2026, 12, 4, 10, 0, 0, tzinfo=et)
    assert engage_sync.window(now, None) == (now - engage_sync.FIRST_LOOKBACK, now)
    cur = now - timedelta(minutes=1)
    assert engage_sync.window(now, cur) == (cur - engage_sync.OVERLAP, now)
    just_after = datetime(2026, 12, 4, 0, 0, 30, tzinfo=et)
    start, _ = engage_sync.window(just_after, just_after - timedelta(minutes=1))
    assert start == datetime(2026, 12, 4, 0, 0, 0, tzinfo=et)


def test_poll_feeds_replies_and_statuses_into_the_existing_handlers(setup):
    rows = [
        {"id": "ec-1", "direction": "IN", "from": "+13055550101", "to": "+19123943432", "text": "YES",
         "status": None, "raw_status": "RECEIVED_UNREAD", "at": None},
        {"id": "ec-2", "direction": "IN", "from": "+13055550102", "to": "+15615550100", "text": "hi",
         "status": None, "raw_status": "RECEIVED_UNREAD", "at": None},           # not an Engage number
        {"id": "ec-3", "direction": "OUT", "from": "+19123943432", "to": "+13055550101", "text": "x",
         "status": "failed", "raw_status": "FAILED_TO_SEND", "at": None},
        {"id": "ec-4", "direction": "OUT", "from": "+19123943432", "to": "+13055550101", "text": "x",
         "status": None, "raw_status": "PENDING_TO_BE_SENT", "at": None},        # still on its way
    ]
    got = {"in": [], "st": []}
    setup.monkeypatch.setattr(engage, "list_sms", lambda a, b: rows)
    setup.monkeypatch.setattr(engage_sync, "_set_cursor", lambda at: None)
    setup.monkeypatch.setattr(engage_sync, "_get_cursor", lambda: None)
    setup.monkeypatch.setattr(service, "owner_tenant_id", lambda db: "tenant-1")
    setup.monkeypatch.setattr(service, "flush_events", lambda ev: None)
    setup.monkeypatch.setattr(service, "on_inbound_sms",
                              lambda db, t, frm, to, text, mid, provider: got["in"].append((t, frm, to, text, mid, provider)) or ({}, []))
    setup.monkeypatch.setattr(campaigns, "apply_status", lambda db, st: got["st"].append(st))
    out = engage_sync.poll(SimpleNamespace(rollback=lambda: None))
    assert got["in"] == [("tenant-1", "+13055550101", "+19123943432", "YES", "ec-1", "engage")]
    assert [s["id"] for s in got["st"]] == ["ec-3"] and got["st"][0]["status"] == "failed"
    assert out == {"rows": 4, "replies": 1, "statuses": 1, "errors": 0}


def test_poll_is_a_no_op_until_engage_is_set_up(monkeypatch):
    monkeypatch.setattr(settings, "ENGAGE_SMS_API_TOKEN", "")
    assert engage_sync.poll(None) == {"skipped": "engage not configured"}
