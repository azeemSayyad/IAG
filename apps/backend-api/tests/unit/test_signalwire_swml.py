"""SWML for SignalWire browser legs — manual Dial drawer calls (2026-12-15).

to_swml had no `connect` / `record`, so the Dial drawer's answer script became a
bare hangup and every manual call since the SignalWire switch died at once."""
from app.voice_dialer import signalwire


def _manual_script():
    return [
        {"action": "record", "eventUrl": ["https://x/rec?mc=1"], "split": "conversation",
         "channels": 2, "format": "mp3"},
        {"action": "connect", "from": "17372717359", "timeout": 45,
         "eventUrl": ["https://x/event?mc=1&leg=callee"],
         "endpoint": [{"type": "phone", "number": "13136228843",
                       "onAnswer": {"url": "https://x/answer?leg=manual_notice&mc=1"}}]},
    ]


def test_manual_call_rings_the_phone():
    main = signalwire.to_swml(_manual_script())["sections"]["main"]
    assert {"hangup": {}} not in main
    rec, conn = main[0]["record_call"], main[1]["connect"]
    assert rec["stereo"] is True and rec["status_url"] == "https://x/rec?mc=1"
    assert conn["to"] == "+13136228843" and conn["from"] == "+17372717359"
    assert conn["timeout"] == 45
    assert conn["call_state_url"] == "https://x/event?mc=1&leg=callee"
    assert set(conn["call_state_events"]) == {"created", "ringing", "answered", "ended"}
    assert conn["confirm"] == "https://x/answer?leg=manual_notice&mc=1"


def test_callee_state_events_reach_manual_on_event():
    def ev(state, **extra):
        return signalwire.normalize({"event_type": "calling.call.state",
                                     "params": {"call_id": "c-1", "call_state": state, **extra}})
    assert ev("ringing")["status"] == "ringing" and ev("ringing")["uuid"] == "c-1"
    assert ev("answered")["status"] == "answered"
    assert ev("ended", end_reason="hangup")["status"] == "completed"
    assert ev("ended", end_reason="busy")["status"] == "busy"


def test_recording_only_when_finished():
    def rec(state):
        return signalwire.normalize({"event_type": "calling.call.record",
                                     "params": {"state": state, "url": "https://r/1.mp3"}})
    assert "recording_url" not in rec("recording")
    assert rec("finished")["recording_url"] == "https://r/1.mp3"
