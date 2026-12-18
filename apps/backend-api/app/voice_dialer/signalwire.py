"""SignalWire calling — the same jobs as telnyx.py, on SignalWire (Stan, 2026-12-10).

Two SignalWire APIs, each for what it can do (checked live on our space 2026-12-10):

* Customer calls (our dials, people calling our numbers) use the Compatibility
  API — Twilio-style REST + cXML, the same language as Telnyx's TeXML, so the
  dialer's call scripts render with telnyx.to_texml() (minus two Telnyx-only
  attributes). A live call's script is swapped by pointing it at a URL
  (SignalWire's call update takes no inline cXML): script_url() packs the cXML
  into a signed link that /voice/signalwire/script serves back.
* Browsers (agent headset line, a manager listening, the Dial drawer's own leg)
  are SignalWire "subscribers" (one per portal user, created on first use). The
  Compatibility API can't ring one, so dial_browser() uses the Calling API
  (`/private/<address>`); that leg runs SWML — to_swml() turns our script into it
  (`join_conference` reaches the very rooms the cXML legs use). Its webhooks are
  JSON; normalize() reads both shapes.

  A browser leg's id is NOT a Compatibility call id, so hangup / transfer try the
  Compatibility API first and fall back to the Calling API (calling.end /
  calling.transfer). Mute / coach of a browser leg (listen-in) re-joins its room
  with new SWML (update_participant).

SIMULATION: no keys, outside production, VOICE_SIMULATE on -> every REST call is
faked, like telnyx.py.
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import re
import threading
import time
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from app.core.config import settings
from app.voice_dialer import telnyx
from app.voice_dialer.telnyx import TelnyxError, agent_username, e164, silence_wav  # noqa: F401 (same interface)

logger = logging.getLogger(__name__)

SLUG = "signalwire"  # our webhook path segment: /api/v1/voice/signalwire/...
TIMEOUT = httpx.Timeout(8.0, connect=3.0)
TOKEN_HOURS = 12            # a browser token lasts the shift (SignalWire's default is 2 h)
MACHINE_WORDS = 3           # Stan's voicemail PDF: default 6 is too slow
# Stan's voicemail PDF, layer 1 (2026-12-10): verdict within 5 s at most; a short
# greeting already counts as a machine; a person's "hello" + 0.9 s quiet = human;
# 3 s of silence first = unknown (dropped by the gate). Twilio-style names.
AMD_TUNING = {
    "MachineDetectionTimeout": "5",
    "MachineDetectionSpeechThreshold": "1800",
    "MachineDetectionSpeechEndThreshold": "900",
    "MachineDetectionSilenceTimeout": "3000",
}
# Power Dialer (Stan, 2026-12-18): every pickup goes to an agent at once and the
# verdict is only a hint on the call dock, so nobody waits on it — SignalWire's
# slower, more careful defaults (the fast tuning above called real people
# "machine" within 1-2 s: "Hello, who's calling?" is 3 words).
HINT_MACHINE_WORDS = 6
HINT_AMD_TUNING = {
    "MachineDetectionTimeout": "10",
    "MachineDetectionSpeechThreshold": "2400",
    "MachineDetectionSpeechEndThreshold": "1200",
    "MachineDetectionSilenceTimeout": "5000",
}
SUBSCRIBER_DOMAIN = "agents.iagplans.com"   # subscriber "email" = a stable reference, never mailed


class SignalWireError(TelnyxError):
    """Raised for any refused SignalWire request (a TelnyxError, so every
    existing `except telnyx.TelnyxError` keeps working)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# ---- Identity ------------------------------------------------------------------------------

def configured() -> bool:
    return bool((settings.SIGNALWIRE_SPACE or "").strip() and (settings.SIGNALWIRE_PROJECT_ID or "").strip()
                and (settings.SIGNALWIRE_API_TOKEN or "").strip())


def simulating() -> bool:
    return (
        not configured()
        and bool(settings.VOICE_SIMULATE)
        and (settings.APP_ENV or "").lower() != "production"
    )


def available() -> bool:
    return configured() or simulating()


def webhook_token() -> str:
    return (settings.VOICE_WEBHOOK_TOKEN or "").strip()


def _space() -> str:
    s = (settings.SIGNALWIRE_SPACE or "").strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    return s if "." in s else f"{s}.signalwire.com"


def _project() -> str:
    return (settings.SIGNALWIRE_PROJECT_ID or "").strip()


def _sim(sid) -> bool:
    return simulating() or str(sid or "").startswith("sim-")


# ---- HTTP ----------------------------------------------------------------------------------

_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            base_url=f"https://{_space()}",
            timeout=TIMEOUT,
            auth=(_project(), (settings.SIGNALWIRE_API_TOKEN or "").strip()),
            limits=httpx.Limits(max_keepalive_connections=10, keepalive_expiry=120),
        )
    return _client


def _request(method: str, path: str, *, json: dict | None = None, form=None, params: dict | None = None):
    try:
        r = _http().request(method, path, json=json, data=form, params=params)
    except httpx.HTTPError as exc:
        raise SignalWireError(f"{method} {path}: {exc}") from exc
    if r.status_code >= 400:
        raise SignalWireError(f"{method} {path}: HTTP {r.status_code} {r.text[:300]}", status=r.status_code)
    try:
        return r.json() if r.content else {}
    except ValueError:
        return {}


def _laml(path: str = "") -> str:
    return f"/api/laml/2010-04-01/Accounts/{_project()}{path}"


def _calling(command: str, call_id: str | None = None, params: dict | None = None) -> dict:
    body: dict = {"command": command, "params": params or {}}
    if call_id:
        body["id"] = call_id
    return _request("POST", "/api/calling/calls", json=body)


def warm() -> None:
    """Open (or refresh) the pooled connection in the background."""
    if not configured():
        return

    def go():
        try:
            _http().get(_laml("/Calls"), params={"PageSize": 1})
        except Exception:
            pass

    threading.Thread(target=go, daemon=True).start()


# ---- Numbers -------------------------------------------------------------------------------

_numbers: tuple[float, list[dict]] = (0.0, [])


def _number_rows() -> list[dict]:
    """Our voice numbers on the project (cached 5 min)."""
    global _numbers
    at, rows = _numbers
    if rows and time.time() - at < 300:
        return rows
    out, url = [], "/api/relay/rest/phone_numbers"
    params: dict | None = {"page_size": 100}
    for _ in range(20):
        data = _request("GET", url, params=params)
        out += [r for r in data.get("data") or [] if "voice" in (r.get("capabilities") or [])]
        nxt = (data.get("links") or {}).get("next")
        if not nxt:
            break
        url, params = nxt.replace(f"https://{_space()}", ""), None
    _numbers = (time.time(), out)
    return out


def numbers() -> list[str]:
    """Caller IDs: SIGNALWIRE_FROM_NUMBERS, else every voice number we own there."""
    listed = [e164(n) for n in (settings.SIGNALWIRE_FROM_NUMBERS or "").split(",") if re.sub(r"\D", "", n)]
    if listed or not configured():
        return listed
    try:
        return [e164(r.get("number")) for r in _number_rows() if r.get("number")]
    except SignalWireError as exc:
        logger.warning("signalwire numbers: %s", exc)
        return [e164(r.get("number")) for r in _numbers[1] if r.get("number")]


_kept_at = 0.0
KEEP_EVERY = 600


def keep_numbers_pointed(answer_url: str, event_url: str) -> None:
    """Always on (Stan, 2026-12-10): every voice number's incoming calls go to our
    answer URL. Production only — a test machine must never take the live numbers.
    At most every 10 min, in the background; only numbers pointed elsewhere change."""
    global _kept_at
    if not configured() or (settings.APP_ENV or "").lower() != "production":
        return
    if time.time() - _kept_at < KEEP_EVERY:
        return
    _kept_at = time.time()

    def go():
        try:
            for r in _number_rows():
                if (r.get("call_handler") == "laml_webhooks" and r.get("call_request_url") == answer_url
                        and r.get("call_status_callback_url") == event_url):
                    continue
                _request("PUT", f"/api/relay/rest/phone_numbers/{r['id']}", json={
                    "name": r.get("name") or r.get("number"), "call_handler": "laml_webhooks",
                    "call_request_url": answer_url, "call_request_method": "POST",
                    "call_status_callback_url": event_url})
                logger.warning("signalwire: %s now sends its calls to the portal", r.get("number"))
        except Exception as exc:
            logger.warning("signalwire: keeping numbers pointed failed: %s", exc)

    threading.Thread(target=go, daemon=True).start()


# ---- Browsers (subscribers) ----------------------------------------------------------------

_subs: dict[str, tuple[str, str]] = {}   # username -> (resource id, "/private/<address>")
_subs_lock = threading.Lock()


def _email(username: str) -> str:
    return f"{username}@{SUBSCRIBER_DOMAIN}"


def _address(resource_id: str) -> str:
    rows = _request("GET", f"/api/fabric/resources/{resource_id}/addresses").get("data") or []
    for a in rows:
        if a.get("canonical_uri"):
            return a["canonical_uri"]
        if a.get("name"):
            return f"/private/{a['name']}"
    raise SignalWireError(f"subscriber {resource_id} has no address")


def _find_subscriber(username: str) -> str | None:
    email = _email(username).lower()
    url, params = "/api/fabric/resources/subscribers", {"page_size": 100}
    for _ in range(50):
        data = _request("GET", url, params=params)
        for r in data.get("data") or []:
            if str((r.get("subscriber") or {}).get("email") or "").lower() == email:
                return r["id"]
        nxt = (data.get("links") or {}).get("next")
        if not nxt:
            return None
        url, params = nxt.replace(f"https://{_space()}", ""), None
    return None


def _subscriber(username: str, display_name: str | None = None) -> tuple[str, str]:
    with _subs_lock:
        if username in _subs:
            return _subs[username]
    rid = _find_subscriber(username)
    if rid is None:
        row = _request("POST", "/api/fabric/resources/subscribers",
                       json={"email": _email(username), "display_name": username,
                             "first_name": (display_name or "")[:60] or None})
        rid = row.get("id")
        if not rid:
            raise SignalWireError(f"create subscriber: {str(row)[:200]}")
    out = (str(rid), _address(str(rid)))
    with _subs_lock:
        _subs[username] = out
    return out


def ensure_user(username: str, display_name: str | None = None) -> None:
    """One SignalWire subscriber per portal user (created on first use)."""
    if simulating():
        return
    _subscriber(username, display_name)


def client_token(username: str, ttl_seconds: int = 0) -> str:
    """Subscriber access token for the browser SDK (@signalwire/js)."""
    if simulating():
        return "sim-token"
    _subscriber(username)
    hours = max(1, int(ttl_seconds / 3600)) if ttl_seconds else TOKEN_HOURS
    exp = int((datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp())
    try:
        data = _request("POST", "/api/fabric/subscribers/tokens", json={"reference": _email(username), "expire_at": exp})
    except SignalWireError:
        data = _request("POST", "/api/fabric/subscribers/tokens", json={"reference": _email(username)})
    tok = data.get("token")
    if not tok:
        raise SignalWireError(f"subscriber token: {str(data)[:200]}")
    return str(tok)


def browser_address(user_id) -> str:
    return _subscriber(agent_username(user_id))[1]


# ---- Calls ---------------------------------------------------------------------------------

def create_call(*, to: str, from_: str, answer_url: str, event_url: str, ring_seconds: int,
                detect: bool | None = None, hint_only: bool = False) -> str:
    """Place a phone call (Compatibility API): SignalWire fetches answer_url on
    pickup. Returns the CallSid. hint_only: the detector's verdict is only shown
    to the agent (Power Dialer), so use the careful tuning."""
    if simulating():
        return "sim-" + uuid.uuid4().hex
    form: dict = {
        "To": e164(to), "From": e164(from_), "Url": answer_url, "Method": "POST",
        "StatusCallback": event_url, "StatusCallbackMethod": "POST",
        "StatusCallbackEvent": ["initiated", "ringing", "answered", "completed"],   # repeated field
        "Timeout": str(max(5, min(int(ring_seconds), 120))),
    }
    tuning = HINT_AMD_TUNING if hint_only else AMD_TUNING
    if settings.VOICE_MACHINE_DETECTION if detect is None else detect:
        # In the background: the answer URL runs on pickup and the verdict
        # (AnsweredBy human / machine_*) arrives as an event.
        form.update({"MachineDetection": "Enable", "AsyncAmd": "true",
                     "AsyncAmdStatusCallback": event_url, "AsyncAmdStatusCallbackMethod": "POST",
                     "MachineWordsThreshold": str(HINT_MACHINE_WORDS if hint_only else MACHINE_WORDS),
                     **tuning})
    try:
        data = _request("POST", _laml("/Calls"), form=form)
    except SignalWireError as exc:
        if exc.status not in (400, 422) or "MachineDetectionTimeout" not in form:
            raise
        # A tuning field refused: never lose the call over it — dial with the basics.
        logger.warning("signalwire: AMD tuning refused (%s) — dialing without it", exc)
        for k in tuning:
            form.pop(k, None)
        data = _request("POST", _laml("/Calls"), form=form)
    sid = data.get("sid")
    if not sid:
        raise SignalWireError(f"create call: no sid in {str(data)[:200]}")
    return str(sid)


def dial_browser(user_id, *, answer_url: str, event_url: str, from_: str | None = None) -> str:
    """Ring a portal user's browser (it answers by itself). Returns the call id."""
    if simulating():
        return "sim-" + uuid.uuid4().hex
    frm = from_ or next(iter(numbers()), "")
    if not frm:
        raise SignalWireError("no caller ID — no SignalWire voice numbers")
    data = _calling("dial", params={
        "from": e164(frm), "to": browser_address(user_id), "timeout": 30,
        "url": answer_url, "status_url": event_url,
    })
    cid = data.get("id")
    if not cid:
        raise SignalWireError(f"dial browser: no id in {str(data)[:200]}")
    return str(cid)


def _update(call_sid: str, form: dict) -> None:
    _request("POST", _laml(f"/Calls/{call_sid}"), form=form)


def transfer(call_sid: str, script: list[dict]) -> None:
    """Replace a live call's script."""
    if _sim(call_sid):
        return
    try:
        _update(call_sid, {"Url": script_url(script), "Method": "POST"})
    except SignalWireError as exc:
        if exc.status != 404:
            raise
        # A browser leg (Calling API): new SWML.
        _calling("calling.transfer", call_sid, {"dest": json.dumps(to_swml(script))})


def hangup(call_sid: str | None) -> None:
    if not call_sid or _sim(call_sid):
        return
    for status in ("completed", "canceled"):
        try:
            _update(call_sid, {"Status": status})
            return
        except SignalWireError as exc:
            if exc.status == 404:
                break
            logger.info("signalwire hangup %s (%s): %s", call_sid, status, exc)
    try:
        _calling("calling.end", call_sid, {"reason": "hangup"})
    except SignalWireError as exc:
        logger.info("signalwire hangup %s: %s", call_sid, exc)


def talk(call_sid: str, text: str) -> None:
    if _sim(call_sid):
        return
    try:
        transfer(call_sid, [{"action": "talk", "text": text}])
    except SignalWireError as exc:
        logger.info("signalwire talk %s: %s", call_sid, exc)


def _conferences(name: str, status: str | None = None) -> list[dict]:
    params = {"FriendlyName": name}
    if status:
        params["Status"] = status
    return _request("GET", _laml("/Conferences"), params=params).get("conferences") or []


def _recording_media(rec: dict) -> str | None:
    for key in ("media_url", "url"):
        if rec.get(key) and str(rec[key]).startswith("http"):
            return rec[key]
    uri = rec.get("uri") or (rec.get("sid") and _laml(f"/Recordings/{rec['sid']}"))
    if not uri:
        return None
    return f"https://{_space()}{str(uri).removesuffix('.json')}.wav"


def conference_recording_url(name: str) -> str | None:
    """A finished room recording's download link, looked up by room name."""
    if simulating():
        return None
    for room in _conferences(name):
        recs = _request("GET", _laml(f"/Conferences/{room['sid']}/Recordings")).get("recordings") or []
        for rec in recs:
            if str(rec.get("status") or "completed") == "completed":
                url = _recording_media(rec)
                if url:
                    return url
    return None


def live_conference_sid(name: str) -> str | None:
    rooms = _conferences(name, "in-progress")
    return rooms[0]["sid"] if rooms else None


_leg_state: dict[str, dict] = {}   # browser leg -> {"muted", "coach"} (listen-in)


def update_participant(room: str, call_sid: str, form: dict) -> dict:
    """Change one person in a live room (mute, coach). A browser leg (Calling API)
    isn't a Compatibility participant: it re-joins the room with new SWML."""
    if _sim(call_sid):
        return {}
    sid = live_conference_sid(room)
    if not sid:
        raise SignalWireError(f"room {room} is not running")
    try:
        return _request("POST", _laml(f"/Conferences/{sid}/Participants/{call_sid}"), form=form)
    except SignalWireError as exc:
        if exc.status != 404:
            raise
    # The monitor sends mute and coach as separate steps: keep this leg's last
    # state so "unmute" after "coach" doesn't drop the coaching.
    st = _leg_state.setdefault(call_sid, {"muted": True, "coach": None})
    if "Muted" in form:
        st["muted"] = str(form["Muted"]).lower() == "true"
    if "Coaching" in form:
        st["coach"] = form.get("CallSidToCoach") if str(form["Coaching"]).lower() == "true" else None
    muted, coach = st["muted"], st["coach"]
    item = {"action": "conversation", "name": room, "muted": muted, "startOnEnter": True}
    if coach:
        item["coach"] = coach
    _calling("calling.transfer", call_sid, {"dest": json.dumps(to_swml([item]))})
    return {"muted": muted, "coaching": bool(coach)}


def hold(room: str, call_sid: str, on: bool, music_url: str) -> None:
    """Hold / resume a client's PHONE leg in its call room (music while held).
    Never the browser-leg fallback of update_participant: re-joining would mute them."""
    if _sim(call_sid):
        return
    sid = live_conference_sid(room)
    if not sid:
        raise SignalWireError(f"room {room} is not running")
    form = {"Hold": "true" if on else "false"}
    if on:
        # A cXML script that loops the music (an audio file alone plays once).
        form.update({"HoldUrl": script_url([{"action": "stream", "streamUrl": [music_url], "loop": 0}]),
                     "HoldMethod": "POST"})
    _request("POST", _laml(f"/Conferences/{sid}/Participants/{call_sid}"), form=form)


def download(url: str) -> bytes:
    if url.startswith("sim://"):
        from app.voice_dialer.simulator import fake_audio

        return fake_audio()
    t = httpx.Timeout(60.0)
    r = httpx.get(url, timeout=t, follow_redirects=True)
    if r.status_code in (401, 403, 404) and _space() in url:
        r = httpx.get(url, timeout=t, follow_redirects=True,
                      auth=(_project(), (settings.SIGNALWIRE_API_TOKEN or "").strip()))
    r.raise_for_status()
    return r.content


# ---- Script -> cXML / SWML -----------------------------------------------------------------

_TELNYX_ONLY = re.compile(r' (participantLabel|recordBeep)="[^"]*"')


def to_texml(script: list[dict]) -> str:
    """Call script -> cXML (TeXML minus Telnyx-only attributes; the wait audio
    is the same public silence file)."""
    return _TELNYX_ONLY.sub("", telnyx.to_texml(script))


def to_swml(script: list[dict]) -> dict:
    """Call script -> SWML for a browser leg (Calling API)."""
    out: list[dict] = []
    for item in script or []:
        action = item.get("action")
        if action == "conversation":
            jc: dict = {
                "name": str(item.get("name") or ""), "beep": "false", "wait_url": "",
                "muted": bool(item.get("muted")), "min_participants": 1,
                "start_on_enter": bool(item.get("startOnEnter", True)),
                "end_on_exit": bool(item.get("endOnExit", False)),
            }
            if item.get("coach"):
                jc["coach"] = str(item["coach"])
            rec = telnyx._url0(item.get("eventUrl")) if item.get("record") else None
            if rec:
                # cxml = the Twilio-style form (RecordingUrl…) normalize() already reads.
                jc.update({"record": "record-from-start", "recording_status_callback": rec,
                           "recording_status_callback_event": "completed",
                           "recording_status_callback_event_type": "cxml"})
            out.append({"join_conference": jc})
        elif action == "talk":
            out.append({"play": {"url": f"say:{item.get('text') or ''}"}})
        elif action == "stream":
            url = telnyx._url0(item.get("streamUrl"))
            if url:
                out.append({"play": {"url": url}})
        elif action == "pause":
            out.append({"sleep": max(1, int(item.get("length") or 1)) * 1000})
        elif action == "redirect":
            url = telnyx._url0(item.get("url"))
            if url:
                out.append({"transfer": {"dest": url}})
        elif action == "record":
            # Background recording of the whole leg (manual Dial drawer calls). The
            # finished event (relay JSON, params.url) reaches normalize() -> recording.
            rec: dict = {"stereo": int(item.get("channels") or 1) > 1,
                         "format": str(item.get("format") or "mp3"), "direction": "both"}
            url = telnyx._url0(item.get("eventUrl"))
            if url:
                rec["status_url"] = url
            out.append({"record_call": rec})
        elif action == "connect":
            # Ring a phone from this browser leg (manual Dial drawer). Without this the
            # SWML was a bare hangup: every manual call since 2026-12-10 died at once.
            phones = [e for e in (item.get("endpoint") or []) if e.get("type") == "phone" and e.get("number")]
            if not phones:
                logger.info("signalwire: connect without a phone endpoint has no SWML equivalent")
                continue
            ep = phones[0]
            conn: dict = {"to": e164(str(ep["number"])), "timeout": int(item.get("timeout") or 45),
                          "ringback": ["ring:us"]}
            if item.get("from"):
                conn["from"] = e164(str(item["from"]))
            state_url = telnyx._url0(item.get("eventUrl"))
            if state_url:
                conn["call_state_url"] = state_url
                conn["call_state_events"] = ["created", "ringing", "answered", "ended"]
            notice = telnyx._url0((ep.get("onAnswer") or {}).get("url"))
            if notice:
                conn["confirm"] = notice        # played to the callee on pickup (recording notice)
            out.append({"connect": conn})
        else:
            logger.info("signalwire: script action %r has no SWML equivalent for a browser leg", action)
    if not out:
        out.append({"hangup": {}})
    return {"version": "1.0.0", "sections": {"main": out}}


def _sign(data: str) -> str:
    key = (settings.SIGNALWIRE_SIGNING_KEY or settings.VOICE_WEBHOOK_TOKEN or settings.SECRET_KEY or "").encode()
    return hmac.new(key, data.encode(), "sha256").hexdigest()[:32]


def script_url(script: list[dict]) -> str:
    """A signed link that answers with this script as cXML (call update by URL)."""
    xml = to_texml(script)
    d = base64.urlsafe_b64encode(zlib.compress(xml.encode(), 9)).decode().rstrip("=")
    base = (settings.VOICE_CALLBACK_BASE_URL or settings.FRONTEND_URL or "").rstrip("/")
    q = {"d": d, "s": _sign(d)}
    if webhook_token():
        q["k"] = webhook_token()
    return f"{base}/api/v1/voice/{SLUG}/script?{urlencode(q)}"


def script_from(d: str, s: str) -> str | None:
    """The cXML a script_url() carries (None = tampered)."""
    if not d or not s or not hmac.compare_digest(_sign(d), s):
        return None
    try:
        return zlib.decompress(base64.urlsafe_b64decode(d + "=" * (-len(d) % 4))).decode()
    except Exception:
        return None


# ---- Webhooks ------------------------------------------------------------------------------

_STATE = {"created": "started", "ringing": "ringing", "answered": "answered", "ending": "ending",
          "ended": "completed"}


def is_browser_request(data: dict) -> bool:
    """A Calling API (browser leg) request: JSON with a `call` object."""
    return isinstance(data.get("call"), dict) or str(data.get("event_type") or "").startswith("calling.")


def normalize(data: dict) -> dict:
    """SignalWire callback -> the payload webhooks.py reads. Compatibility
    callbacks are Twilio-style form fields (same as Telnyx TeXML); Calling API
    ones (browser legs) are JSON."""
    if isinstance(data.get("call"), dict):          # SWML fetch (a browser leg answered)
        c = data["call"]
        out = dict(data)
        out.update({"uuid": c.get("call_id"), "from": str(c.get("from") or "").removeprefix("sip:"),
                    "to": str(c.get("to") or "").removeprefix("sip:"), "status": "answered", "browser": True})
        return out
    if str(data.get("event_type") or "") == "calling.call.state":
        p = data.get("params") or {}
        state = str(p.get("call_state") or "").lower()
        out = {"uuid": p.get("call_id"), "status": _STATE.get(state, state), "browser": True,
               "direction": p.get("direction"), "raw": data}
        if state == "ended" and str(p.get("end_reason") or "").lower() in ("busy", "noanswer", "error", "failed"):
            out["status"] = {"busy": "busy", "noanswer": "timeout"}.get(str(p["end_reason"]).lower(), "failed")
        return out
    if str(data.get("event_type") or "").startswith("calling."):
        p = data.get("params") or {}
        rec = p.get("record") if isinstance(p.get("record"), dict) else {}
        url = p.get("recording_url") or p.get("url") or rec.get("url")
        if url and str(p.get("state") or "finished").lower() == "finished":    # a recording in the relay (JSON) format
            return {"browser": True, "recording_url": url, "recording_uuid": p.get("recording_id") or p.get("id"),
                    "duration": str(p.get("duration") or rec.get("duration") or ""), "raw": data}
        return {"browser": True, "raw": data}       # conference / other relay events: nothing to do
    return telnyx.normalize(data)


def webhook_trusted(headers, body: bytes, k: str | None) -> bool:
    """Trusted if it carries our ?k= token (every URL we hand SignalWire has it).
    With no token configured, only a simulating (non-production) server accepts."""
    token = webhook_token()
    if token and k and hmac.compare_digest(token, k):
        return True
    return not token and simulating()
