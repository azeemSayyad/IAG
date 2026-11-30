"""Dialed calls: the lead card waits 3 s so voicemails never pop (Stan, 2026-11-30)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.voice_dialer.service import CARD_DELAY_SECONDS, card_wait

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)


def _att(direction="outbound", status="CONNECTED", ago=0.0):
    return SimpleNamespace(direction=direction, status=status, connected_at=NOW - timedelta(seconds=ago))


def test_dialed_call_waits_three_seconds():
    assert CARD_DELAY_SECONDS == 3
    assert card_wait(_att(ago=0), NOW) == 3
    assert card_wait(_att(ago=1), NOW) == 2
    assert card_wait(_att(ago=3), NOW) == 0
    assert card_wait(_att(ago=30), NOW) == 0


def test_callers_and_ended_calls_show_at_once():
    assert card_wait(_att(direction="inbound"), NOW) == 0     # they rang us: a person
    assert card_wait(_att(status="COMPLETED"), NOW) == 0      # hung up early: agent marks it
    assert card_wait(None, NOW) == 0
