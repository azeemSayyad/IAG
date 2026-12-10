"""Texting gateway — the ONE place that decides which provider sends a text.

Two providers (Stan, 2026-12-01): Telnyx (calls + texts, kept until its balance
is used) and Engage Cloud (texts only for now). Every texting path — Auto Dialer
campaigns, HealthSherpa campaigns, the inbox — sends through send() here.

The rules:
  * A NUMBER belongs to one provider (ENGAGE_SMS_FROM_NUMBERS = Engage Cloud,
    everything else = Telnyx, as before). A text always goes out through the
    provider that owns its from-number. A client keeps the number they know while
    it belongs to the switched-on provider (an Engage number is kept either way);
    on Engage, a client who knew a Telnyx number gets an Engage one — Telnyx
    disabled our account (2026-12-09).
  * The switch (Settings → Texting, voice_dialer_settings.texting_provider)
    only chooses the numbers for NEW conversations: senders().
  * No silent fallback: switched to a provider that isn't set up -> senders()
    is empty, campaigns wait, and the Settings page says what is missing.
  * Calls never use this module — they stay on Telnyx (service._caller_id
    ignores a client's number when it isn't a Telnyx number).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.core.config import settings
from app.voice_dialer import engage, telnyx

TELNYX = telnyx.SLUG    # "telnyx"
ENGAGE = engage.SLUG    # "engage"
PROVIDERS = (TELNYX, ENGAGE)
LABELS = {TELNYX: "Telnyx", ENGAGE: "Engage Cloud"}
TELNYX_SIM_NUMBER = "+15550000000"


class SendError(telnyx.SendError):
    """A text that was not sent. `retryable` = it certainly never left us
    (rate limit, unreachable) — the caller puts it back in the queue."""

    def __init__(self, message: str, code: str | None = None, status: int | None = None,
                 retryable: bool = False, provider: str | None = None):
        super().__init__(message, code=code, status=status)
        self.retryable = retryable
        self.provider = provider


@dataclass(frozen=True)
class Sent:
    provider: str
    message_id: str
    simulated: bool


# ---- Numbers ----------------------------------------------------------------------------

def provider_numbers(provider: str) -> list[str]:
    if provider == ENGAGE:
        return engage.senders()
    from app.voice_dialer.service import telnyx_numbers

    nums = telnyx_numbers()
    if not nums and telnyx.simulating():
        return [TELNYX_SIM_NUMBER]
    return nums


def provider_for(number: str | None) -> str:
    """Who sends from this number. Anything not an Engage number is Telnyx —
    exactly how every text was sent before Engage Cloud existed."""
    if number and number in engage.senders():
        return ENGAGE
    return TELNYX


def provider_ready(provider: str) -> bool:
    if provider == ENGAGE:
        return engage.available()
    return telnyx.available()


def can_send_from(number: str | None) -> bool:
    """True when a client's known number may still be used although it isn't one of
    the switched-on provider's numbers. Only Engage numbers qualify: Telnyx disabled
    our account (Stan, 2026-12-09), so once texting is on Engage a client who last
    heard from a Telnyx number moves to an Engage number (same state when we have one).
    The callers keep a known number of the active provider first (`known in numbers`)."""
    if not number:
        return False
    return provider_for(number) == ENGAGE and engage.available() and number in engage.senders()


# ---- The switch -------------------------------------------------------------------------

def active(db: Session, tenant_id) -> str:
    from app.voice_dialer.service import get_settings

    p = (get_settings(db, tenant_id).texting_provider or TELNYX).strip().lower()
    return p if p in PROVIDERS else TELNYX


def senders(db: Session, tenant_id) -> list[str]:
    """Numbers for NEW conversations: the switched-on provider's, or none when
    it isn't set up (nothing new goes out — never the other provider silently)."""
    p = active(db, tenant_id)
    if p == ENGAGE and not engage.available():
        return []
    return provider_numbers(p)


def not_ready(db: Session, tenant_id) -> str | None:
    """Why NEW texts can't go out right now (None = they can)."""
    p = active(db, tenant_id)
    if not provider_ready(p):
        return f"Texting is not set up ({LABELS[p]} is not configured — Settings → Texting)"
    if not senders(db, tenant_id):
        return f"No {LABELS[p]} sending numbers — Settings → Texting"
    return None


def set_active(db: Session, tenant_id, provider: str, user_id=None) -> dict:
    from app.voice_dialer.service import get_settings

    p = (provider or "").strip().lower()
    if p not in PROVIDERS:
        raise ValueError("Unknown texting provider")
    if not provider_ready(p) or not provider_numbers(p):
        gaps = engage.missing() if p == ENGAGE else ["TELNYX_API_KEY / TELNYX_FROM_NUMBERS"]
        raise ValueError(f"{LABELS[p]} is not set up yet — missing: {', '.join(gaps)}")
    s = get_settings(db, tenant_id)
    if (s.texting_provider or TELNYX) != p:
        s.texting_provider = p
        s.texting_provider_set_by = user_id
        s.texting_provider_set_at = datetime.now(timezone.utc)
    db.commit()
    return status(db, tenant_id)


def status(db: Session, tenant_id) -> dict:
    """For Settings → Texting. Never includes the token."""
    from app.models.user import User
    from app.voice_dialer.service import get_settings

    s = get_settings(db, tenant_id)
    who = None
    if s.texting_provider_set_by:
        u = db.query(User).filter(User.id == s.texting_provider_set_by).first()
        if u is not None:
            who = (f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email)
    return {
        "active": active(db, tenant_id),
        "calls": TELNYX,
        "set_by": who,
        "set_at": s.texting_provider_set_at.isoformat() if s.texting_provider_set_at else None,
        "providers": [
            {
                "id": TELNYX, "label": LABELS[TELNYX], "ready": telnyx.available(),
                "simulating": telnyx.simulating(), "numbers": provider_numbers(TELNYX),
                "missing": [] if telnyx.available() else ["TELNYX_API_KEY", "TELNYX_TEXML_APP_ID"],
                "replies": "instant (webhook)",
            },
            {
                "id": ENGAGE, "label": LABELS[ENGAGE], "ready": engage.available(),
                "simulating": engage.simulating(), "numbers": engage.senders(),
                "missing": [] if engage.simulating() else engage.missing(),
                "agency_id": (settings.ENGAGE_SMS_AGENCY_ID or "").strip() or None,
                "replies": "checked every minute",
            },
        ],
    }


# ---- Sending ----------------------------------------------------------------------------

def send(*, from_: str, to: str, text: str, webhook_url: str | None = None) -> Sent:
    """Send one text through the provider that owns `from_`. Raises SendError."""
    p = provider_for(from_)
    if p == ENGAGE:
        try:
            mid = engage.send_sms(from_=from_, to=to, text=text)
        except engage.EngageError as exc:
            raise SendError(str(exc), code=exc.code, status=exc.status, retryable=exc.retryable,
                            provider=ENGAGE) from exc
        return Sent(ENGAGE, mid, engage.simulating())
    try:
        mid = telnyx.send_sms(from_=from_, to=to, text=text, webhook_url=webhook_url)
    except SendError:
        raise
    except telnyx.SendError as exc:
        raise SendError(str(exc), code=exc.code, status=exc.status, provider=TELNYX) from exc
    return Sent(TELNYX, mid, telnyx.simulating())


class Batch:
    """Per-tick cap for providers with a hard API rate (Engage Cloud: 1 send per
    second, so a 5-second tick takes only ENGAGE_SMS_PER_TICK of them). Telnyx
    keeps its per-number pacing only, as before."""

    def __init__(self) -> None:
        self._engage = 0

    def room(self, number: str) -> bool:
        if provider_for(number) != ENGAGE:
            return True
        return self._engage < max(1, int(settings.ENGAGE_SMS_PER_TICK or 1))

    def add(self, number: str) -> None:
        if provider_for(number) == ENGAGE:
            self._engage += 1
