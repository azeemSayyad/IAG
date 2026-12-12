"""Zoom meetings inside the portal (2026-12-11).

Server-to-Server OAuth app: creates, changes and deletes the meetings on our Zoom account
(ZOOM_HOST_USER hosts them all). Meeting SDK app: `signature()` signs one person's join for
the browser SDK (component view, pages/Meetings.tsx); its secret never leaves the server.
The host (super_admin) also gets a ZAK so they start the meeting as host from the portal.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
import jwt

from app.core.config import settings

log = logging.getLogger(__name__)

API = "https://api.zoom.us/v2"
TOKEN_URL = "https://zoom.us/oauth/token"
SIGNATURE_SECONDS = 2 * 3600

_lock = threading.Lock()
_token: dict = {"value": "", "until": 0.0}


class ZoomError(Exception):
    """Zoom refused or couldn't be reached; the message is safe to show an admin."""


def ready() -> bool:
    s = settings
    return bool(s.ZOOM_ACCOUNT_ID and s.ZOOM_CLIENT_ID and s.ZOOM_CLIENT_SECRET
                and s.ZOOM_SDK_KEY and s.ZOOM_SDK_SECRET)


def _access_token() -> str:
    with _lock:
        if _token["value"] and time.time() < _token["until"]:
            return _token["value"]
        try:
            r = httpx.post(TOKEN_URL, params={"grant_type": "account_credentials",
                                              "account_id": settings.ZOOM_ACCOUNT_ID},
                           auth=(settings.ZOOM_CLIENT_ID, settings.ZOOM_CLIENT_SECRET), timeout=15)
        except httpx.HTTPError as exc:
            raise ZoomError("Couldn't reach Zoom. Try again.") from exc
        if r.status_code != 200:
            log.warning("zoom token refused: %s %s", r.status_code, r.text[:300])
            raise ZoomError("Zoom refused our app keys. Check the Zoom settings.")
        d = r.json()
        _token["value"] = d["access_token"]
        _token["until"] = time.time() + int(d.get("expires_in", 3600)) - 120
        return _token["value"]


def _call(method: str, path: str, json: dict | None = None) -> dict:
    try:
        r = httpx.request(method, API + path, json=json, timeout=20,
                          headers={"Authorization": f"Bearer {_access_token()}"})
    except httpx.HTTPError as exc:
        raise ZoomError("Couldn't reach Zoom. Try again.") from exc
    if r.status_code >= 400:
        log.warning("zoom %s %s: %s %s", method, path, r.status_code, r.text[:300])
        try:
            msg = r.json().get("message") or ""
        except ValueError:
            msg = ""
        raise ZoomError(f"Zoom said: {msg}" if msg else f"Zoom refused it ({r.status_code}).")
    return r.json() if r.content else {}


def _host() -> str:
    return quote(settings.ZOOM_HOST_USER or "me", safe="@.")


def _fields(title: str, starts_at: datetime, minutes: int) -> dict:
    return {
        "topic": title[:200],
        "start_time": starts_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration": minutes,
        "timezone": "UTC",
    }


def create(title: str, starts_at: datetime, minutes: int) -> dict:
    """A scheduled meeting on the host's account -> {id, password, join_url}."""
    d = _call("POST", f"/users/{_host()}/meetings", {
        "type": 2, **_fields(title, starts_at, minutes),
        "settings": {
            # Agents can be in before the host; nobody waits in a lobby (portal invite = the gate).
            "join_before_host": True, "jbh_time": 10, "waiting_room": False,
            "host_video": True, "participant_video": True, "mute_upon_entry": True,
            "meeting_authentication": False,
        },
    })
    return {"id": str(d["id"]), "password": d.get("password") or "", "join_url": d.get("join_url") or ""}


def update(meeting_id: str, title: str, starts_at: datetime, minutes: int) -> None:
    _call("PATCH", f"/meetings/{meeting_id}", _fields(title, starts_at, minutes))


def delete(meeting_id: str) -> None:
    """Best effort: a meeting already gone from Zoom is fine."""
    try:
        _call("DELETE", f"/meetings/{meeting_id}")
    except ZoomError as exc:
        log.info("zoom delete %s: %s", meeting_id, exc)


def zak() -> str:
    """The host's start token: lets a super_admin start the meeting as host from the portal."""
    return _call("GET", f"/users/{_host()}/token?type=zak").get("token") or ""


def signature(meeting_number: str, host: bool) -> str:
    """Meeting SDK join signature (HS256 with the SDK secret)."""
    now = int(time.time()) - 30
    payload = {"appKey": settings.ZOOM_SDK_KEY, "mn": str(meeting_number), "role": 1 if host else 0,
               "iat": now, "exp": now + SIGNATURE_SECONDS, "tokenExp": now + SIGNATURE_SECONDS}
    return jwt.encode(payload, settings.ZOOM_SDK_SECRET, algorithm="HS256")
