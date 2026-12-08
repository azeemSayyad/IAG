"""Thin Engage Cloud (engagecloud.ai) SMS client — texting only; calls stay on Telnyx.

Their API (the "SMS API Documentation" PDF, 2026-12) has exactly two calls:

  SEND_SMS  POST {ENGAGE_SMS_API_URL}?api_identifier=SEND_SMS
            {agencyId, campaignId, fromNumber, toNumber, messageText}
            -> {messageId, segmentCount}            limit: 1 request / second
  LIST_SMS  POST {ENGAGE_SMS_API_URL}?api_identifier=LIST_SMS
            {agencyId, fromNumber?, toNumber?, fromTime?, toTime}   (HH:mm:ss Eastern)
            -> [{messageId, fromNumber, toNumber, messageTextContent,
                 messageStatus, messageDirection, messageDateTime}]
            limit: 1 request / minute, at most 500 rows

Auth is "Authorization: Bearer <token>". Errors: 401 bad token, 403 API not on
our plan, 400 missing field. There is NO webhook: replies and delivery reports
come from LIST_SMS, polled once a minute (engage_sync.py).

Rules kept here so every caller gets them:
  * ONE send per second for the whole account (Redis slot shared by every
    worker; in-process fallback without Redis). A send that can't get a slot in
    time is refused BEFORE it leaves us -> retryable, the caller re-queues it.
  * A send that may have reached them (read timeout, 5xx) is NOT retryable: a
    second copy of a text is worse than a missing one (same rule as Telnyx).
  * Our message ids are "ec-<messageId>" so they never collide with Telnyx's.

SIMULATION: no token at all, outside production with VOICE_SIMULATE on ->
sends are faked (no network), like the Telnyx simulator. Partly configured
(token but no campaign id …) is NOT simulated: it is "not ready", and the
Settings page lists what is missing.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.voice_dialer import replies

logger = logging.getLogger(__name__)

SLUG = "engage"
ID_PREFIX = "ec-"
TIMEOUT = httpx.Timeout(10.0, connect=3.0)
SEND_INTERVAL_MS = 1000        # their limit: 1 SEND_SMS per second
LIST_INTERVAL_MS = 60_000      # their limit: 1 LIST_SMS per minute
SLOT_WAIT_SECONDS = 6.0        # how long a send waits for its 1-second slot
LIST_MAX_ROWS = 500
MAX_TEXT = 1500                # GSM-7 (UCS-2: 600 — the carrier splits; we stay far below)
ET = ZoneInfo("America/New_York")
SIM_NUMBER = "+15550000001"

# Their messageStatus -> ours (None = still on its way).
STATUS = {
    "SENT_PENDING_DELIVERY_RECEIPT": "sent",
    "SENT_DELIVERED": "delivered",
    "FAILED_TO_SEND": "failed",
    "PENDING_TO_BE_SENT": None,
}


class EngageError(RuntimeError):
    """Engage Cloud refused or we couldn't reach it. `code` is ours ("EC401"…);
    `retryable` = certainly NOT sent, safe to queue again."""

    def __init__(self, message: str, code: str | None = None, status: int | None = None,
                 retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = retryable


# ---- Configuration ------------------------------------------------------------------

def numbers() -> list[str]:
    """Our Engage texting numbers (+1XXXXXXXXXX), in the order listed."""
    out: list[str] = []
    for raw in (settings.ENGAGE_SMS_FROM_NUMBERS or "").split(","):
        n = replies.normalize_phone(raw)
        if n and n not in out:
            out.append(n)
    return out


def missing() -> list[str]:
    """Settings still blank — what stops Engage Cloud from texting."""
    out = []
    if not (settings.ENGAGE_SMS_API_TOKEN or "").strip():
        out.append("ENGAGE_SMS_API_TOKEN")
    if not str(settings.ENGAGE_SMS_AGENCY_ID or "").strip().isdigit():
        out.append("ENGAGE_SMS_AGENCY_ID")
    if not (settings.ENGAGE_SMS_CAMPAIGN_ID or "").strip():
        out.append("ENGAGE_SMS_CAMPAIGN_ID")
    if not numbers():
        out.append("ENGAGE_SMS_FROM_NUMBERS")
    return out


def configured() -> bool:
    return not missing()


def simulating() -> bool:
    return (
        not (settings.ENGAGE_SMS_API_TOKEN or "").strip()
        and bool(settings.VOICE_SIMULATE)
        and (settings.APP_ENV or "").lower() != "production"
    )


def available() -> bool:
    return configured() or simulating()


def senders() -> list[str]:
    if configured():
        return numbers()
    return [SIM_NUMBER] if simulating() else []


# ---- HTTP -----------------------------------------------------------------------------

_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=TIMEOUT,
                               limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=120))
    return _client


def _post(api: str, body: dict) -> httpx.Response:
    url = (settings.ENGAGE_SMS_API_URL or "").strip() or "https://proxy.engagecloud.ai/external/api"
    headers = {"Authorization": f"Bearer {settings.ENGAGE_SMS_API_TOKEN.strip()}",
               "Content-Type": "application/json"}
    return _http().post(url, params={"api_identifier": api}, json=body, headers=headers)


def _agency_id() -> int:
    return int(str(settings.ENGAGE_SMS_AGENCY_ID).strip())


def _raise_for(r: httpx.Response) -> None:
    if r.status_code < 400:
        return
    detail = (r.text or "").strip()[:200] or f"HTTP {r.status_code}"
    if r.status_code == 401:
        raise EngageError(f"Engage Cloud refused our API token ({detail})", "EC401", 401)
    if r.status_code == 403:
        raise EngageError(f"Engage Cloud: this API is not on our plan ({detail})", "EC403", 403)
    if r.status_code == 429:
        raise EngageError("Engage Cloud rate limit — queued again", "EC429", 429, retryable=True)
    raise EngageError(f"Engage Cloud HTTP {r.status_code}: {detail}", f"EC{r.status_code}", r.status_code)


# ---- Rate limits (shared across workers through Redis) --------------------------------

_local_lock = threading.Lock()
_local_next: dict[str, float] = {}


def _redis():
    try:
        from app.core.redis import redis_service

        return redis_service.client
    except Exception:
        return None


def _take_slot(key: str, interval_ms: int) -> bool:
    """True = this caller may make the request now (no one else did within
    interval_ms). Redis down -> an in-process limit (one API process still
    can't exceed it; several processes could — acceptable for a fallback)."""
    r = _redis()
    if r is not None:
        try:
            return bool(r.set(f"engage:{key}", "1", nx=True, px=interval_ms))
        except Exception:
            pass
    with _local_lock:
        now = time.monotonic()
        if now < _local_next.get(key, 0.0):
            return False
        _local_next[key] = now + interval_ms / 1000.0
        return True


def _wait_for_send_slot() -> bool:
    deadline = time.monotonic() + SLOT_WAIT_SECONDS
    while True:
        if _take_slot("send", SEND_INTERVAL_MS):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.15)


# ---- Send -------------------------------------------------------------------------------

def send_sms(*, from_: str, to: str, text: str) -> str:
    """Send one text; returns our id "ec-<messageId>". Raises EngageError."""
    if simulating():
        return ID_PREFIX + "sim-" + uuid.uuid4().hex
    gaps = missing()
    if gaps:
        raise EngageError("Engage Cloud is not set up: " + ", ".join(gaps), "ECCONFIG")
    frm, dst = replies.normalize_phone(from_), replies.normalize_phone(to)
    if not frm or frm not in numbers():
        raise EngageError(f"{from_} is not one of our Engage Cloud numbers", "ECFROM")
    if not dst:
        raise EngageError(f"{to} is not a US number", "ECTO")
    if len(text or "") > MAX_TEXT:
        raise EngageError(f"Text is over {MAX_TEXT} characters", "ECLEN")
    if not _wait_for_send_slot():
        raise EngageError("Engage Cloud is busy (1 text per second) — queued again", "ECBUSY", retryable=True)
    body = {
        "agencyId": _agency_id(),
        "campaignId": settings.ENGAGE_SMS_CAMPAIGN_ID.strip(),
        "fromNumber": frm,
        "toNumber": dst,
        "messageText": text,
    }
    try:
        r = _post("SEND_SMS", body)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        # The request never reached them — nothing was sent.
        raise EngageError(f"Engage Cloud unreachable: {exc}", "ECNET", retryable=True) from exc
    except httpx.HTTPError as exc:
        # It may have reached them (read timeout…): never send it twice.
        raise EngageError(f"No answer from Engage Cloud ({exc.__class__.__name__}) — not retried", "ECNET") from exc
    _raise_for(r)
    try:
        mid = (r.json() or {}).get("messageId")
    except ValueError:
        mid = None
    if mid in (None, ""):
        raise EngageError(f"Engage Cloud gave no message id: {(r.text or '')[:200]}", "ECRESP")
    return f"{ID_PREFIX}{mid}"


# ---- List (replies + delivery reports) --------------------------------------------------

def _clock(dt: datetime) -> str:
    return dt.astimezone(ET).strftime("%H:%M:%S")


def list_sms(start: datetime, end: datetime) -> list[dict] | None:
    """Every text (ours and theirs) whose status changed between start and end
    — both on the SAME Eastern day (their API takes a time of day only).
    None = skipped (someone else listed within the last minute, or simulating).
    Rows come back normalized (see record())."""
    if simulating() or not configured():
        return None
    if not _take_slot("list", LIST_INTERVAL_MS):
        return None
    body = {"agencyId": _agency_id(), "fromTime": _clock(start), "toTime": _clock(end)}
    try:
        r = _post("LIST_SMS", body)
    except httpx.HTTPError as exc:
        raise EngageError(f"Engage Cloud list failed: {exc}", "ECNET") from exc
    _raise_for(r)
    try:
        rows = r.json()
    except ValueError as exc:
        raise EngageError(f"Engage Cloud list: not JSON: {(r.text or '')[:200]}", "ECRESP") from exc
    if not isinstance(rows, list):
        raise EngageError(f"Engage Cloud list: unexpected answer {str(rows)[:200]}", "ECRESP")
    return [rec for rec in (record(x) for x in rows) if rec]


def record(raw: dict) -> dict | None:
    """One LIST_SMS row -> {id, direction IN|OUT, from, to, text, status, at}.
    status for OUT: sent | delivered | failed | None (pending)."""
    if not isinstance(raw, dict) or raw.get("messageId") in (None, ""):
        return None
    direction = str(raw.get("messageDirection") or "").upper()
    if direction not in ("INBOUND", "OUTBOUND"):
        return None
    # messageDateTime comes WITHOUT a zone and is UTC (seen live 2026-12-08: a text sent
    # 14:01 Eastern came back as "…T19:01:05"), although fromTime/toTime are Eastern.
    at = None
    try:
        at = datetime.fromisoformat(str(raw.get("messageDateTime")))
        at = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(ET)
    except (TypeError, ValueError):
        pass
    return {
        "id": f"{ID_PREFIX}{raw['messageId']}",
        "direction": "IN" if direction == "INBOUND" else "OUT",
        "from": raw.get("fromNumber"),
        "to": raw.get("toNumber"),
        "text": raw.get("messageTextContent"),
        "status": STATUS.get(str(raw.get("messageStatus") or "").upper()),
        "raw_status": raw.get("messageStatus"),
        "at": at,
    }
