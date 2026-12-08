"""Engage Cloud replies + delivery reports — polled, because Engage Cloud has no
webhook (their API is SEND_SMS + LIST_SMS only).

Once a minute (Celery beat `engage-sms-poll`; LIST_SMS allows 1 call/minute)
poll() asks for every text whose status changed since the last poll and feeds
each one into the SAME code the Telnyx webhooks use:

  * a reply (INBOUND to one of our Engage numbers) -> service.on_inbound_sms,
    so HealthSherpa conversations, YES -> dial list, STOP / no -> Do-Not-Call
    all behave exactly as with Telnyx;
  * our own text's new status -> campaigns.apply_status (campaign, inbox and
    HealthSherpa texts alike).

Safe to repeat: replies are de-duplicated by message id ("ec-<id>") and status
updates are idempotent, so the windows overlap on purpose (OVERLAP).

Limits of their API (questions sent to Engage Cloud, 2026-12-04):
  * LIST_SMS takes a time of day, no date -> a window never crosses Eastern
    midnight; anything in the last ~minute before midnight can be missed.
  * At most 500 rows per call -> when 500 come back, the next poll starts from
    the newest row we saw instead of "now".
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.voice_dialer import engage, replies

logger = logging.getLogger(__name__)

CURSOR_KEY = "engage:list:cursor"
OVERLAP = timedelta(seconds=90)        # each window re-reads the end of the last one
FIRST_LOOKBACK = timedelta(minutes=15)  # no cursor yet (first run / Redis flushed)

_local_cursor: datetime | None = None


def _get_cursor() -> datetime | None:
    r = engage._redis()
    if r is not None:
        try:
            raw = r.get(CURSOR_KEY)
            if raw:
                return datetime.fromisoformat(raw.decode() if isinstance(raw, bytes) else str(raw))
        except Exception:
            pass
    return _local_cursor


def _set_cursor(at: datetime) -> None:
    global _local_cursor
    _local_cursor = at
    r = engage._redis()
    if r is not None:
        try:
            r.set(CURSOR_KEY, at.isoformat(), ex=7 * 86400)
        except Exception:
            pass


def window(now: datetime, cursor: datetime | None) -> tuple[datetime, datetime]:
    """[start, end] for the next LIST_SMS — same Eastern day, overlapping the
    last window. Pure, for tests."""
    now = now.astimezone(engage.ET)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = (cursor - OVERLAP) if cursor else (now - FIRST_LOOKBACK)
    return max(start.astimezone(engage.ET), midnight), now


def poll(db: Session) -> dict:
    """One poll. Returns counts; never raises (logged instead)."""
    from app.voice_dialer import campaigns, service

    if not engage.configured():
        return {"skipped": "engage not configured"}
    tenant_id = service.owner_tenant_id(db)
    if not tenant_id:
        return {"skipped": "no owner tenant (set VOICE_TENANT_ID)"}
    start, end = window(datetime.now(engage.ET), _get_cursor())
    try:
        rows = engage.list_sms(start, end)
    except engage.EngageError as exc:
        logger.warning("engage poll: list failed: %s", exc)
        return {"error": str(exc)}
    if rows is None:
        return {"skipped": "rate limit (listed within the last minute)"}

    ours = set(engage.numbers())
    out = {"rows": len(rows), "replies": 0, "statuses": 0, "errors": 0}
    for rec in sorted(rows, key=lambda x: x["at"] or end):
        try:
            if rec["direction"] == "IN":
                to = replies.normalize_phone(rec["to"])
                if to not in ours or replies.normalize_phone(rec["from"]) in ours:
                    continue  # not a client texting one of our texting numbers
                _, events = service.on_inbound_sms(db, tenant_id, str(rec["from"]), to, rec["text"],
                                                   rec["id"], provider=engage.SLUG)
                service.flush_events(events)
                out["replies"] += 1
            elif rec["status"]:
                campaigns.apply_status(db, {
                    "id": rec["id"], "status": rec["status"], "error_code": None,
                    "error": f"Not delivered (Engage Cloud: {rec['raw_status']})" if rec["status"] == "failed" else None,
                })
                out["statuses"] += 1
        except Exception:
            # One bad row must not stop the rest; it is re-read in the next
            # window's overlap.
            db.rollback()
            out["errors"] += 1
            logger.exception("engage poll: row %s failed", rec.get("id"))

    if len(rows) >= engage.LIST_MAX_ROWS:
        newest = max((r["at"] for r in rows if r["at"]), default=None)
        logger.warning("engage poll: %s rows (their max) — continuing from %s", len(rows), newest)
        # Never past `end`: a wrong clock on a row would otherwise skip real replies.
        _set_cursor(min(newest, end) if newest and newest > start else end)
    else:
        _set_cursor(end)
    return out
