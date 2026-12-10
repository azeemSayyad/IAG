"""Which carrier places and controls CALLS — SignalWire or Telnyx (Stan, 2026-12-10).

Every calling path (Auto Dialer, Power Dialer, inbound, Dial drawer, listen-in,
agent headset lines) goes through this module: `carrier.create_call(...)`,
`carrier.hangup(...)`, ... are forwarded to the switched-on carrier
(signalwire.py or telnyx.py — the same functions). Texting is separate
(sms_gateway.py).

The switch is voice_dialer_settings.calling_provider (migration 093, Settings →
Calling; default "signalwire"). Telnyx deactivated our account, so switching
back to it is refused (TELNYX_DISABLED) — the code is kept for when it returns.
Our SignalWire numbers' incoming calls are kept pointed at the portal by the
dialer tick (signalwire.keep_numbers_pointed, production only).
CALLING_PROVIDER in the environment overrides the switch (tests pin "telnyx").

A call placed by one carrier keeps getting its webhooks at that carrier's path
(/voice/<slug>/...); module_for(slug) answers them with the right translator.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from types import ModuleType

from sqlalchemy.orm import Session

from app.voice_dialer import signalwire, telnyx

SIGNALWIRE = signalwire.SLUG
TELNYX = telnyx.SLUG
PROVIDERS = (SIGNALWIRE, TELNYX)
LABELS = {SIGNALWIRE: "SignalWire", TELNYX: "Telnyx"}
TELNYX_DISABLED = "Telnyx deactivated our account (2026-12-10)"

TelnyxError = telnyx.TelnyxError   # base class of both carriers' errors
CallError = telnyx.TelnyxError

_MODULES: dict[str, ModuleType] = {SIGNALWIRE: signalwire, TELNYX: telnyx}
_cache: tuple[float, str] = (0.0, "")
_lock = threading.Lock()
CACHE_SECONDS = 10


def _read() -> str:
    from app.core.database import SessionLocal
    from app.voice_dialer.service import get_settings, owner_tenant_id

    db = SessionLocal()
    try:
        tid = owner_tenant_id(db)
        if not tid:
            return SIGNALWIRE
        return (get_settings(db, tid).calling_provider or SIGNALWIRE).strip().lower()
    finally:
        db.close()


def active_name() -> str:
    """The switched-on calling carrier's slug (cached a few seconds)."""
    global _cache
    forced = (os.environ.get("CALLING_PROVIDER") or "").strip().lower()
    if forced in PROVIDERS:
        return forced
    at, name = _cache
    if name and time.time() - at < CACHE_SECONDS:
        return name
    with _lock:
        try:
            name = _read()
        except Exception:
            name = name or SIGNALWIRE
        if name not in PROVIDERS:
            name = SIGNALWIRE
        _cache = (time.time(), name)
    return name


def active() -> ModuleType:
    return _MODULES[active_name()]


def module_for(slug: str | None) -> ModuleType:
    return _MODULES.get(str(slug or "").lower(), active())


def numbers() -> list[str]:
    """Caller IDs of the switched-on carrier."""
    if active_name() == SIGNALWIRE:
        return signalwire.numbers()
    from app.voice_dialer.service import telnyx_numbers

    return telnyx_numbers()


def __getattr__(name: str):
    # carrier.create_call(...) -> the switched-on carrier's create_call.
    if name.startswith("__"):
        raise AttributeError(name)
    return getattr(active(), name)


# ---- The switch (Settings → Calling) ---------------------------------------------------------

def status(db: Session, tenant_id) -> dict:
    from app.voice_dialer.service import get_settings

    s = get_settings(db, tenant_id)
    cur = active_name()
    opts = []
    for p in PROVIDERS:
        mod = _MODULES[p]
        disabled = TELNYX_DISABLED if p == TELNYX else (None if mod.available() else "SignalWire keys are not set")
        opts.append({"key": p, "label": LABELS[p], "configured": bool(mod.configured()),
                     "simulating": bool(mod.simulating()), "disabled": disabled})
    return {
        "provider": cur, "label": LABELS[cur], "options": opts,
        "numbers": numbers(),
        "set_by": str(s.calling_provider_set_by) if s.calling_provider_set_by else None,
        "set_at": s.calling_provider_set_at.isoformat() if s.calling_provider_set_at else None,
        "forced": bool((os.environ.get("CALLING_PROVIDER") or "").strip()),
    }


def set_active(db: Session, tenant_id, provider: str, user_id=None) -> dict:
    from app.voice_dialer.service import get_settings

    global _cache
    p = (provider or "").strip().lower()
    if p not in PROVIDERS:
        raise ValueError("Unknown calling provider")
    if p == TELNYX:
        raise ValueError(TELNYX_DISABLED)
    if not _MODULES[p].available():
        raise ValueError(f"{LABELS[p]} is not set up yet (SIGNALWIRE_SPACE / _PROJECT_ID / _API_TOKEN)")
    s = get_settings(db, tenant_id)
    if (s.calling_provider or SIGNALWIRE) != p:
        s.calling_provider = p
        s.calling_provider_set_by = user_id
        s.calling_provider_set_at = datetime.now(timezone.utc)
    db.commit()
    _cache = (0.0, "")
    return status(db, tenant_id)
