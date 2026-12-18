"""YES-reply auto dialer — HTTP surface.

Two groups, both under /api/v1:

* /voice/telnyx/*  PUBLIC webhooks Telnyx calls (no portal login). Each one is
  checked with telnyx.webhook_trusted() — Telnyx's signature or our ?k= token.
    answer      customer leg answered (hold while detection listens) | agent
                headset line opened | a client calling one of our numbers
    event       call status + machine-detection verdicts
    inbound-sms inbound text (the YES / STOP trigger)
    recording   a connected call's recording is ready
    optout      "press 9" on the all-agents-busy message
* /voice/dialer/*  the portal: agent line + state, manager overview/settings,
  and the dev-only simulator.
* /voice/manual/*  the Dial drawer: anyone signed in calls any number
  (manual.py). Its own log, apart from the dialer's.
* /voice/dialer/monitor*  managers listen in on / whisper into a live call
  (monitor.py).
* /voice/dialer/campaigns*  text campaigns — CSV + one message, sent through
  Telnyx in paced batches (campaigns.py). Super admin only.
"""
from __future__ import annotations

import json
import logging
import time
from urllib.parse import parse_qs

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile
from starlette.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.audio import audio_response as _audio_response
from app.core.database import get_db
from app.core.deps import get_current_active_user, get_tenant_id, require_role
from app.models.user import User
from app.realtime.websocket import emit_to_agent, emit_to_tenant, emit_to_user
from app.voice_dialer import (campaigns, carrier, inbox, manual, monitor, optouts, service, signalwire,
                              simulator, telnyx, webhooks)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["voice-dialer"])

_require_manager = require_role("manager", "head", "tenant_admin", "admin", "super_admin")
_require_admin = require_role("head", "tenant_admin", "admin", "super_admin")


# The dialer's service/webhook code is synchronous SQLAlchemy. Inside an
# `async def` route it must run on the threadpool (`_run`), never on the event
# loop: a blocking DB call there froze EVERY request — and once the connection
# pool was busy, the loop sat waiting (pool_timeout) for a connection only the
# loop itself could release, so the whole app hung.
async def _run(fn, *args):
    return await run_in_threadpool(fn, *args)


async def _flush(events: list[dict]) -> None:
    for e in events or []:
        to, _id, event, data = e.get("to"), e.get("id"), e.get("event"), e.get("data")
        if not _id:
            continue
        try:
            if to == "agent":
                await emit_to_agent(_id, event, data)
            elif to == "user":
                await emit_to_user(_id, event, data)
            elif to == "tenant":
                await emit_to_tenant(_id, event, data)
        except Exception as exc:  # realtime must never fail a webhook
            logger.warning("voice dialer emit %s failed: %s", event, exc)


async def _payload(request: Request) -> tuple[dict, bytes]:
    """JSON or form fields (POST) or query params (GET); merge them."""
    body = await request.body()
    data: dict = {}
    if body:
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                data = parsed
        except ValueError:
            data = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "ignore")).items()}
    for k, v in request.query_params.items():
        data.setdefault(k, v)
    return data, body


def _trace(kind: str, request: Request, data: dict, reply) -> None:
    """TEMP (local debugging of live calls): what Telnyx sent and what we said."""
    if not settings_trace():
        return
    q = {k: v for k, v in request.query_params.items() if k != "k"}
    keep = {k: data.get(k) for k in ("uuid", "call_uuid", "status", "sub_state", "direction", "reason") if data.get(k) is not None}
    logger.warning("TELNYX %s %s %s -> %s", kind, q, keep or data, json.dumps(reply)[:300] if reply is not None else "")


def settings_trace() -> bool:
    from app.core.config import settings as _s

    return (_s.APP_ENV or "").lower() != "production"


# =========================== Telnyx webhooks ===========================
# Thin HTTP shells: check trust, parse, hand to webhooks.py (shared with the
# simulator so it runs the very same code), flush socket events.
# telnyx.normalize() turns TeXML's form fields into the payload webhooks.py
# reads, and every call script that comes back is answered as TeXML.

async def _trusted(request: Request, mod=telnyx) -> dict:
    data, body = await _payload(request)
    if not mod.webhook_trusted(request.headers, body, request.query_params.get("k")):
        raise HTTPException(status_code=401, detail="untrusted webhook")
    return data


async def _telnyx_trusted(request: Request) -> dict:
    return await _trusted(request, telnyx)


def _texml(script: list[dict], mod=telnyx, data: dict | None = None) -> Response:
    """The script as the carrier's call language: TeXML / cXML, or SWML for a
    SignalWire browser leg (Calling API)."""
    if mod is signalwire and (data or {}).get("browser"):
        return Response(content=json.dumps(signalwire.to_swml(script)), media_type="application/json")
    return Response(content=mod.to_texml(script), media_type="application/xml")


async def _answer(request: Request, db: Session, mod) -> Response:
    data = mod.normalize(await _trusted(request, mod))
    script, events = await _run(webhooks.answer, db, data, dict(request.query_params))
    await _flush(events)
    _trace("answer", request, data, script)
    return _texml(script, mod, data)


async def _event(request: Request, db: Session, mod) -> dict:
    data = mod.normalize(await _trusted(request, mod))
    _trace("event", request, data, None)
    if mod is telnyx or data.get("uuid") or data.get("recording_url"):
        await _flush(await _run(webhooks.event, db, data, dict(request.query_params)))
    return {"ok": True}


async def _recording(request: Request, db: Session, mod) -> dict:
    data = mod.normalize(await _trusted(request, mod))
    return await _run(webhooks.recording, db, data, dict(request.query_params))


async def _hold(request: Request, db: Session, mod) -> Response:
    data = mod.normalize(await _trusted(request, mod))
    script, events = await _run(webhooks.hold, db, data, dict(request.query_params))
    await _flush(events)
    return _texml(script, mod, data)


async def _cold_callback(request: Request, db: Session, mod) -> Response:
    data = mod.normalize(await _trusted(request, mod))
    return _texml(await _run(webhooks.cold_callback, db, data, dict(request.query_params)), mod, data)


async def _optout(request: Request, db: Session, mod) -> Response:
    data = mod.normalize(await _trusted(request, mod))
    return _texml(await _run(webhooks.optout, db, data, dict(request.query_params)), mod, data)


def _hold_music() -> Response:
    from app.voice_dialer import inbound

    return Response(content=inbound.hold_music(), media_type="audio/wav",
                    headers={"Cache-Control": "public, max-age=86400"})


def _silence() -> Response:
    return Response(content=telnyx.silence_wav(), media_type="audio/wav",
                    headers={"Cache-Control": "public, max-age=86400"})


@router.api_route("/voice/telnyx/answer", methods=["GET", "POST"])
async def telnyx_answer(request: Request, db: Session = Depends(get_db)):
    return await _answer(request, db, telnyx)


@router.api_route("/voice/telnyx/event", methods=["GET", "POST"])
async def telnyx_event(request: Request, db: Session = Depends(get_db)):
    return await _event(request, db, telnyx)


@router.api_route("/voice/telnyx/inbound-sms", methods=["GET", "POST"])
async def telnyx_inbound_sms(request: Request, db: Session = Depends(get_db)):
    data = await _telnyx_trusted(request)
    msg = telnyx.inbound_message(data)
    if not msg.get("from"):
        # A delivery report that came to the profile webhook instead of the
        # text's own (campaign texts name /sms-status; this is the fallback).
        return await _run(webhooks.sms_status, db, data)
    result, events = await _run(webhooks.inbound_sms, db, msg)
    await _flush(events)
    return result


@router.api_route("/voice/telnyx/sms-status", methods=["GET", "POST"])
async def telnyx_sms_status(request: Request, db: Session = Depends(get_db)):
    """Delivery reports for campaign texts."""
    return await _run(webhooks.sms_status, db, await _telnyx_trusted(request))


@router.api_route("/voice/telnyx/recording", methods=["GET", "POST"])
async def telnyx_recording(request: Request, db: Session = Depends(get_db)):
    return await _recording(request, db, telnyx)


@router.api_route("/voice/telnyx/hold", methods=["GET", "POST"])
async def telnyx_hold(request: Request, db: Session = Depends(get_db)):
    return await _hold(request, db, telnyx)


@router.api_route("/voice/telnyx/cold-callback", methods=["GET", "POST"])
async def telnyx_cold_callback(request: Request, db: Session = Depends(get_db)):
    """Cold calling, rule 7: the keypad call-back choice after 5 min on hold."""
    return await _cold_callback(request, db, telnyx)


@router.get("/voice/telnyx/hold-music.wav")
def telnyx_hold_music():
    """Hold music streamed to callers in the queue (public audio)."""
    return _hold_music()


@router.get("/voice/telnyx/silence.wav")
def telnyx_silence():
    """Wait audio for conferences, so nobody alone in a room hears hold music."""
    return _silence()


@router.api_route("/voice/telnyx/optout", methods=["GET", "POST"])
async def telnyx_optout(request: Request, db: Session = Depends(get_db)):
    return await _optout(request, db, telnyx)


# =========================== SignalWire webhooks ===========================
# Same handlers, SignalWire's translator (signalwire.normalize / to_texml /
# to_swml). Calls are SignalWire's since 2026-12-10 (carrier.py).

@router.api_route("/voice/signalwire/answer", methods=["GET", "POST"])
async def signalwire_answer(request: Request, db: Session = Depends(get_db)):
    return await _answer(request, db, signalwire)


@router.api_route("/voice/signalwire/event", methods=["GET", "POST"])
async def signalwire_event(request: Request, db: Session = Depends(get_db)):
    return await _event(request, db, signalwire)


@router.api_route("/voice/signalwire/recording", methods=["GET", "POST"])
async def signalwire_recording(request: Request, db: Session = Depends(get_db)):
    return await _recording(request, db, signalwire)


@router.api_route("/voice/signalwire/hold", methods=["GET", "POST"])
async def signalwire_hold(request: Request, db: Session = Depends(get_db)):
    return await _hold(request, db, signalwire)


@router.api_route("/voice/signalwire/cold-callback", methods=["GET", "POST"])
async def signalwire_cold_callback(request: Request, db: Session = Depends(get_db)):
    return await _cold_callback(request, db, signalwire)


@router.api_route("/voice/signalwire/optout", methods=["GET", "POST"])
async def signalwire_optout(request: Request, db: Session = Depends(get_db)):
    return await _optout(request, db, signalwire)


@router.get("/voice/signalwire/hold-music.wav")
def signalwire_hold_music():
    return _hold_music()


@router.get("/voice/signalwire/silence.wav")
def signalwire_silence():
    return _silence()


@router.api_route("/voice/signalwire/script", methods=["GET", "POST"])
async def signalwire_script(request: Request):
    """A live call's new script (carrier.transfer): the cXML packed into the
    signed link itself — SignalWire's call update takes a URL, not cXML."""
    await _trusted(request, signalwire)
    xml = signalwire.script_from(request.query_params.get("d") or "", request.query_params.get("s") or "")
    if xml is None:
        raise HTTPException(status_code=400, detail="bad script link")
    return Response(content=xml, media_type="application/xml")


# =========================== Portal ===========================

_last_tick: dict[str, float] = {}


@router.get("/voice/dialer/state")
async def dialer_state(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """The agent's line + live call (polled by the SPA). Also nudges the dialer
    at most every 2 s per tenant, so it keeps moving even without Celery beat."""
    now = time.monotonic()
    if now - _last_tick.get(tenant_id, 0.0) >= 2.0 and tenant_id not in _tick_running:
        _last_tick[tenant_id] = now
        _tick_running.add(tenant_id)
        try:
            await _flush(await _run(_tick_own_session, tenant_id))
        finally:
            _tick_running.discard(tenant_id)
    return await _run(service.agent_state, db, tenant_id, str(user.id))


# One poll-driven tick at a time per tenant (2026-12-14 outage: ticks started every
# 2 s even while the last one still ran, each holding a DB connection). The tick
# uses its own short session so it never keeps the request's connection busy.
_tick_running: set[str] = set()


def _tick_own_session(tenant_id: str) -> list[dict]:
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        return service.tick(db, tenant_id)
    finally:
        db.close()


@router.post("/voice/dialer/token")
def dialer_token(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Browser calling login for this user (the calling carrier's browser SDK:
    SignalWire subscriber token, or Telnyx WebRTC)."""
    if not carrier.available():
        raise HTTPException(status_code=503, detail="Calling is not configured")
    name = carrier.agent_username(user.id)
    try:
        carrier.ensure_user(name, f"{user.first_name or ''} {user.last_name or ''}".strip() or None)
        token = carrier.client_token(name)
    except Exception as exc:
        logger.warning("%s token failed: %s", carrier.active_name(), exc)
        raise HTTPException(status_code=502, detail="Could not reach the phone service")
    return {"token": token, "username": name, "simulate": carrier.simulating(), "provider": carrier.active_name()}


@router.post("/voice/dialer/line")
async def dialer_line(
    on: bool = Body(..., embed=True),
    tab: str | None = Body(None, embed=True),
    take: bool = Body(False, embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Line off (any mode); line on — ring this browser (it answers by itself
    and the line opens when our answer URL is asked); simulator: open it
    without a real leg. `tab` = the asking page's id: the line belongs to one
    tab, another is refused (409 line_elsewhere) unless `take`."""
    if on and not carrier.simulating():
        try:
            await _run(service.open_line, db, tenant_id, str(user.id), tab, take)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            logger.warning("%s: ringing the agent line failed: %s", carrier.active_name(), exc)
            raise HTTPException(status_code=502, detail="Could not reach the phone service")
        return await _run(service.agent_state, db, tenant_id, str(user.id))
    if on:
        agent = await _run(service.qs._get_or_create_agent, db, tenant_id, str(user.id))
        if not take and service.line_elsewhere(agent, tab):
            raise HTTPException(status_code=409, detail=service.LINE_ELSEWHERE)
        _script, events = await _run(service.on_agent_line, db, str(user.id), f"sim-line-{user.id}-{(tab or '')[:8]}",
                                     tab, take)
    else:
        agent = await _run(service.qs._get_or_create_agent, db, tenant_id, str(user.id))
        if service.line_elsewhere(agent, tab):
            # A tab that doesn't hold the line closing "its" line leaves the other tab's alone.
            return await _run(service.agent_state, db, tenant_id, str(user.id))
        events = await _run(service.drop_line, db, tenant_id, str(user.id))
    await _flush(events)
    return await _run(service.agent_state, db, tenant_id, str(user.id))


@router.post("/voice/dialer/ready")
async def dialer_ready(
    on: bool = Body(..., embed=True),
    mode: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Agent's "Dialer" switch (separate from Join queue). Which campaigns the
    line takes (Auto dialer / Power Dialer / both) is set by an admin
    (/voice/dialer/assignments) — `mode` from the agent is ignored."""
    try:
        await _flush(await _run(service.set_ready, db, tenant_id, str(user.id), on, None))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return await _run(service.agent_state, db, tenant_id, str(user.id))


@router.get("/voice/dialer/assignments")
async def dialer_assignments(db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                             _u: User = Depends(_require_manager)):
    """Every agent and the dialer campaign(s) they take calls for."""
    return await _run(service.agent_assignments, db, tenant_id)


@router.post("/voice/dialer/assignments/all")
async def dialer_assign_all(mode: str = Body(..., embed=True), db: Session = Depends(get_db),
                            tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_manager)):
    """Admin puts EVERY agent on Auto dialer (yes), Power Dialer (cold) or both."""
    try:
        await _flush(await _run(service.assign_mode_all, db, tenant_id, str(user.id), mode))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return await _run(service.agent_assignments, db, tenant_id)


@router.post("/voice/dialer/assignments")
async def dialer_assign(user_id: str = Body(..., embed=True), mode: str = Body(..., embed=True),
                        db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                        user: User = Depends(_require_manager)):
    """Admin puts an agent on Auto dialer (yes), Power Dialer (cold) or both."""
    try:
        await _flush(await _run(service.assign_mode, db, tenant_id, str(user.id), user_id, mode))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return await _run(service.agent_assignments, db, tenant_id)


@router.post("/voice/dialer/hangup")
async def dialer_hangup(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Agent ends the call with the customer; their own line stays open."""
    return await _run(service.hangup_customer, db, tenant_id, str(user.id))


# ---- Call controls (Stan, 2026-12-18): hold + blind transfer ---------------------------

class HoldBody(BaseModel):
    on: bool


class TransferBody(BaseModel):
    to_user_id: str | None = Field(default=None, max_length=64)
    number: str | None = Field(default=None, max_length=40)


@router.post("/voice/dialer/hold")
async def dialer_hold(
    body: HoldBody,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Put the client on hold (music) or take them off it."""
    from app.voice_dialer import call_controls

    try:
        out = await _run(call_controls.set_hold, db, tenant_id, str(user.id), body.on)
    except call_controls.ControlError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    await emit_to_tenant(tenant_id, "voice:dialer_updated", {"reason": "hold"})
    return out


@router.get("/voice/dialer/transfer/targets")
async def dialer_transfer_targets(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    from app.voice_dialer import call_controls

    return await _run(call_controls.transfer_targets, db, tenant_id, str(user.id))


@router.post("/voice/dialer/transfer")
async def dialer_transfer(
    body: TransferBody,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Blind transfer: to a free agent (to_user_id) or out to a number."""
    from app.voice_dialer import call_controls

    try:
        if body.to_user_id:
            out, events = await _run(call_controls.transfer_to_agent, db, tenant_id, str(user.id), body.to_user_id)
        elif body.number:
            out, events = await _run(call_controls.transfer_external, db, tenant_id, str(user.id), body.number)
        else:
            raise HTTPException(status_code=400, detail="Pick an agent or enter a number")
    except call_controls.ControlError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "call_transfer",
           {"to_user_id": body.to_user_id, "number": out.get("to") if body.number else None}, "voice_call")
    await _flush(events)
    return out


@router.get("/voice/dialer/overview")
async def dialer_overview(
    period: str = Query("today"),
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    await _flush(await _run(service.tick, db, tenant_id))
    return await _run(service.overview, db, tenant_id, period, date_from, date_to)


@router.get("/voice/dialer/calls")
def dialer_calls(
    kind: str = Query("all"),
    before: str | None = Query(None),
    limit: int = Query(30),
    period: str = Query("all"),
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """Called list, paged for load-on-scroll."""
    return service.call_history(db, tenant_id, kind, before, limit, period, date_from, date_to)


@router.post("/voice/dialer/waiting/{lead_id}/stop")
async def dialer_stop_calling(
    lead_id: str,
    block: bool = Body(False, embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_admin),
):
    """Take one client off "Waiting to call" by hand; `block` = also Do-Not-Call."""
    try:
        events = await _run(service.stop_calling, db, tenant_id, lead_id, block)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if msg == "not_found" else 409,
                            detail="Client not found" if msg == "not_found" else msg)
    _audit(tenant_id, user, "dialer_stop_calling", {"lead_id": lead_id, "block": block}, "sms_lead")
    await _flush(events)
    return {"ok": True}


@router.put("/voice/dialer/settings")
async def dialer_settings(
    body: dict = Body(...),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_admin),
):
    data = await _run(service.update_settings, db, tenant_id, body or {})
    try:
        from app.core.audit import log_ai_action

        log_ai_action(tenant_id=str(tenant_id), action="voice_dialer_settings", resource_type="tenant",
                      resource_id=str(tenant_id), details={"actor": str(user.id), **data})
    except Exception:
        pass
    await _flush(await _run(service.tick, db, tenant_id))
    await emit_to_tenant(tenant_id, "voice:dialer_updated", {"reason": "settings"})
    return data


# ---- Admin actions on the live board (Auto Dialer page) ----

@router.post("/voice/dialer/calls/{attempt_id}/hangup")
async def admin_hangup_call(
    attempt_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_manager),
):
    """End a live call — the same as the agent pressing Hang up."""
    try:
        out, events = await _run(service.admin_hangup, db, tenant_id, attempt_id)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if msg == "not_found" else 409,
                            detail="Call not found" if msg == "not_found" else msg)
    _audit(tenant_id, user, "dialer_admin_hangup", {"attempt_id": attempt_id}, "voice_call")
    await _flush(events)
    await emit_to_tenant(tenant_id, "voice:dialer_updated", {"reason": "admin_hangup"})
    return out


@router.post("/voice/dialer/agents/{user_id}/logout")
async def admin_logout_agent(
    user_id: str,
    body: dict = Body(default={}),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_manager),
):
    """Sign an agent out of the portal (optional message to them). On a call it
    waits until the call is over and its result saved (signout.py)."""
    return await logout_route(db, tenant_id, user, user_id, str((body or {}).get("message") or ""),
                              bool((body or {}).get("force")))


async def logout_route(db: Session, tenant_id, user: User, user_id: str, message: str, force: bool = False) -> dict:
    """Shared by this page and the Agents page. `force` = hang up their call and sign out now."""
    from app.voice_dialer import signout

    try:
        out, events = await _run(signout.request_logout, db, tenant_id, user, user_id, message, force)
    except signout.SignoutError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "admin_logout",
           {"agent_user_id": user_id, "pending": out.get("pending"), "forced": bool(out.get("forced")),
            "message": message[:signout.MESSAGE_MAX] or None}, "sms_queue_agent")
    await _flush(events)
    await emit_to_tenant(tenant_id, "voice:dialer_updated", {"reason": "admin_logout"})
    return out


# ---- Texting provider (Settings → Texting; super admin) ----
# Which provider texts NEW conversations — Telnyx or Engage Cloud (sms_gateway).
# Calls always stay on Telnyx. The token never leaves the server.

@router.get("/voice/texting/provider")
async def texting_provider_get(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(require_role("super_admin")),
):
    from app.voice_dialer import sms_gateway

    return await _run(sms_gateway.status, db, tenant_id)


@router.post("/voice/texting/provider")
async def texting_provider_set(
    body: dict = Body(...),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(require_role("super_admin")),
):
    from app.voice_dialer import sms_gateway

    provider = str((body or {}).get("provider") or "")
    before = await _run(sms_gateway.active, db, tenant_id)
    try:
        data = await _run(sms_gateway.set_active, db, tenant_id, provider, user.id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if before != data["active"]:
        _audit(tenant_id, user, "texting_provider_changed", {"from": before, "to": data["active"]}, "tenant")
        logger.warning("texting provider changed %s -> %s by %s", before, data["active"], user.id)
    return data


# ---- Calling provider (Settings → Calling; super admin) ----
# Which carrier places and controls calls — SignalWire or Telnyx (carrier.py).
# Telnyx is shown but can't be picked (account deactivated 2026-12-10).

@router.get("/voice/calling/provider")
async def calling_provider_get(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(require_role("super_admin")),
):
    return await _run(carrier.status, db, tenant_id)


@router.post("/voice/calling/provider")
async def calling_provider_set(
    body: dict = Body(...),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(require_role("super_admin")),
):
    provider = str((body or {}).get("provider") or "")
    before = carrier.active_name()
    try:
        data = await _run(carrier.set_active, db, tenant_id, provider, user.id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if before != data["provider"]:
        _audit(tenant_id, user, "calling_provider_changed", {"from": before, "to": data["provider"]}, "tenant")
        logger.warning("calling provider changed %s -> %s by %s", before, data["provider"], user.id)
    return data


# ---- Opted out (Do-Not-Call list) ----

@router.get("/voice/dialer/optouts")
def dialer_optouts(
    kind: str = Query("all"),
    q: str | None = Query(None),
    period: str = Query("all"),
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    before: str | None = Query(None),
    limit: int = Query(30),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """Who is never called or texted again, and why — newest first, paged."""
    return optouts.listing(db, tenant_id, kind, q, period, date_from, date_to, before, limit)


@router.post("/voice/dialer/optouts")
def dialer_optout_add(
    phone: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_admin),
):
    try:
        out = optouts.add(db, tenant_id, phone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(tenant_id, user, "dnc_added", {"phone": phone})
    return out


@router.delete("/voice/dialer/optouts/{dnc_id}")
def dialer_optout_remove(
    dnc_id: str,
    confirm_stop: bool = Query(False),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_admin),
):
    out = optouts.remove(db, tenant_id, dnc_id, confirm_stop)
    if out.get("reason") == "not_found":
        raise HTTPException(status_code=404, detail="not on the list")
    if out.get("reason") == "needs_confirm":
        raise HTTPException(status_code=409, detail="This client texted STOP — confirm before removing")
    _audit(tenant_id, user, "dnc_removed", out)
    return out


def _audit(tenant_id, user: User, action: str, details: dict, resource_type: str = "dnc") -> None:
    try:
        from app.core.audit import log_ai_action

        # resource_id is a UUID column: a phone number there made every one of
        # these inserts fail (silently). The number lives in details.
        log_ai_action(tenant_id=str(tenant_id), action=action, resource_type=resource_type,
                      resource_id=None, details={"actor": str(user.id), **details})
    except Exception as exc:
        logger.warning("voice dialer: audit %s failed: %s", action, exc)


# ---- Client owners (who a client's callbacks go to) ----

@router.get("/voice/dialer/owners")
def dialer_owners(
    q: str | None = Query(None),
    agent: str | None = Query(None),
    before: str | None = Query(None),
    limit: int = Query(30),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    from app.voice_dialer import inbound

    return inbound.owners_listing(db, tenant_id, q, agent, before, limit)


@router.put("/voice/dialer/owners")
def dialer_owner_set(
    phone: str = Body(..., embed=True),
    user_id: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_admin),
):
    """Admin reassigns a client to another agent."""
    from app.voice_dialer import inbound

    try:
        out = inbound.reassign(db, tenant_id, phone, user_id, user.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(tenant_id, user, "client_owner_set", {"phone": out["phone_number"], "owner": user_id}, "client_owner")
    return out


@router.delete("/voice/dialer/owners")
def dialer_owner_remove(
    phone: str = Query(...),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_admin),
):
    from app.voice_dialer import inbound

    if not inbound.remove_owner(db, tenant_id, phone):
        raise HTTPException(status_code=404, detail="No owner for that number")
    _audit(tenant_id, user, "client_owner_removed", {"phone": phone}, "client_owner")
    return {"ok": True}


# ---- Inbox + recordings ----

@router.get("/voice/dialer/inbox")
def dialer_inbox(
    q: str | None = Query(None),
    before: str | None = Query(None),
    limit: int = Query(60),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """Everyone we texted (campaigns, one-to-one), who texted us, or we called —
    one row per phone, latest activity first, paged with ?before=<last_at>."""
    return inbox.conversations(db, tenant_id, q, before, limit)


@router.post("/voice/dialer/inbox/send")
async def dialer_inbox_send(
    phone: str = Body(..., embed=True),
    text: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_manager),
):
    """One custom text to one person, from their inbox thread."""
    try:
        out = await _run(inbox.send_text, db, tenant_id, user, phone, text)
    except inbox.InboxError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "inbox_text_sent", {"phone": phone, "from": out["from_number"]}, "inbox")
    return out


@router.get("/voice/dialer/inbox/{key}")
def dialer_inbox_thread(
    key: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """One conversation — `key` is the phone number (a lead id still works)."""
    try:
        t = inbox.thread(db, tenant_id, key)
    except Exception as exc:
        logger.exception("inbox thread %s", key)
        raise HTTPException(status_code=500, detail=f"Could not open this conversation ({type(exc).__name__}: {exc})"[:300])
    if t is None:
        raise HTTPException(status_code=404, detail="No texts or calls found for this number")
    return t


def _user_from_header_or_query(request: Request, token: str | None = Query(None), db: Session = Depends(get_db)) -> User:
    """<audio src> can't send an Authorization header, so playback also accepts
    the access token as ?token= (same JWT, same expiry) — like training videos."""
    from app.core.security import decode_token

    auth = request.headers.get("authorization") or ""
    raw = auth[7:] if auth.lower().startswith("bearer ") else (token or "")
    if not raw:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = decode_token(raw)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")
    if payload.get("type") != "access":
        raise HTTPException(status_code=401, detail="Invalid token type")
    user = db.query(User).filter(User.id == payload.get("sub"), User.deleted_at.is_(None)).first()
    if not user or user.status != "active":
        raise HTTPException(status_code=401, detail="User not found")
    from app.core.security import check_signed_out

    check_signed_out(payload, user)
    return user


_MANAGER_ROLES = {"manager", "head", "tenant_admin", "admin", "super_admin", "dev"}


@router.get("/voice/dialer/recordings/{attempt_id}")
def dialer_recording(
    attempt_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(_user_from_header_or_query),
):
    """Play a call's recording (?download=1 saves it as a file). Managers/admins:
    any call; an agent: only calls they took."""
    att = service.find_attempt(db, attempt_id, None)
    if att is None or str(att.tenant_id) != str(user.tenant_id):
        raise HTTPException(status_code=404, detail="Recording not found")
    if (user.role or "").lower() not in _MANAGER_ROLES and str(att.agent_user_id) != str(user.id):
        raise HTTPException(status_code=403, detail="You can only play your own calls")
    try:
        kind, payload, ctype = service.recording_audio(db, str(user.tenant_id), attempt_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if kind == "url":
        return RedirectResponse(payload)
    resp = _audio_response(request, payload, ctype, f"call-{attempt_id}")
    if request.query_params.get("download") == "1":
        ext = "wav" if "wav" in ctype else "mp3"
        resp.headers["Content-Disposition"] = f'attachment; filename="call-{attempt_id}.{ext}"'
    return resp


# ---- Manual dialing (Dial drawer) ----
# Open to every signed-in role. The call log is the caller's own for agents;
# manager-class sees everyone's and plays the recordings.

# ---- Text campaigns (super admin) ----

_require_owner = require_role("super_admin")


def _campaign_call(fn, *args):
    try:
        return fn(*args)
    except campaigns.CampaignError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@router.get("/voice/dialer/campaigns")
async def campaigns_overview(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_owner),
):
    """Every campaign with its numbers, plus today's sending limits. Also sends
    the next batch — locally (no Celery) the page's refresh is what drives it."""
    def go():
        campaigns.tick(db, tenant_id)
        return campaigns.overview(db, tenant_id)

    return await _run(go)


@router.post("/voice/dialer/campaigns")
async def campaigns_create(
    name: str = Form(""),
    template: str = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_owner),
):
    """Upload the CSV: a DRAFT campaign (nothing is sent until Start)."""
    raw = await file.read()
    c = await _run(_campaign_call, campaigns.create, db, tenant_id, user, name, template, file.filename, raw)
    _audit(tenant_id, user, "text_campaign_created", {"campaign_id": str(c.id), "name": c.name}, "text_campaign")
    return await _run(lambda: campaigns.campaign_dict(c, campaigns._counts(db, [c.id])[c.id]))


@router.get("/voice/dialer/campaigns/{campaign_id}/recipients")
def campaigns_recipients(
    campaign_id: str,
    filter: str = Query("all"),
    q: str | None = Query(None),
    offset: int = Query(0),
    limit: int = Query(50),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_owner),
):
    c = _campaign_call(campaigns.find, db, tenant_id, campaign_id)
    return campaigns.recipients(db, c, filter, q, offset, limit)


@router.put("/voice/dialer/campaigns/{campaign_id}")
async def campaigns_update(
    campaign_id: str,
    name: str | None = Body(None, embed=True),
    template: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_owner),
):
    def go():
        c = _campaign_call(campaigns.find, db, tenant_id, campaign_id)
        _campaign_call(campaigns.update, db, c, name, template)
        return {"ok": True}

    return await _run(go)


@router.post("/voice/dialer/campaigns/{campaign_id}/{action}")
async def campaigns_action(
    campaign_id: str,
    action: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_owner),
):
    """start (also resume) | pause | stop."""
    fn = {"start": campaigns.start, "pause": campaigns.pause, "stop": campaigns.stop}.get(action)
    if fn is None:
        raise HTTPException(status_code=404, detail="Unknown action")

    def go():
        c = _campaign_call(campaigns.find, db, tenant_id, campaign_id)
        _campaign_call(fn, db, c)
        if action == "start":
            campaigns.tick(db, tenant_id)  # first texts go now, not on the next beat
        return c.name

    name = await _run(go)
    _audit(tenant_id, user, f"text_campaign_{action}", {"campaign_id": campaign_id, "name": name}, "text_campaign")
    return {"ok": True}


@router.delete("/voice/dialer/campaigns/{campaign_id}")
async def campaigns_delete(
    campaign_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_owner),
):
    def go():
        c = _campaign_call(campaigns.find, db, tenant_id, campaign_id)
        _campaign_call(campaigns.delete, db, c)
        return {"ok": True}

    return await _run(go)


# ---- Listen in / whisper (managers) ----

@router.get("/voice/dialer/monitor")
def monitor_current(
    db: Session = Depends(get_db),
    user: User = Depends(_require_manager),
):
    """The call this manager is listening in on right now (or null)."""
    m = monitor.live_for_user(db, user.id)
    return {"monitor": monitor.monitor_dict(db, m) if m else None}


@router.post("/voice/dialer/monitor")
async def monitor_start(
    attempt_id: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_manager),
):
    """Ring this manager's browser into a live call's room, muted."""
    try:
        data, events = await _run(monitor.start, db, tenant_id, user, attempt_id)
    except monitor.MonitorError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "call_monitor_started", {"attempt_id": attempt_id}, "voice_call")
    await _flush(events)
    return data


def _own_monitor(db: Session, tenant_id: str, user: User, monitor_id: str):
    m = monitor.find(db, monitor_id)
    if m is None or str(m.tenant_id) != str(tenant_id) or str(m.user_id) != str(user.id):
        raise HTTPException(status_code=404, detail="Not found")
    return m


@router.post("/voice/dialer/monitor/{monitor_id}/mode")
async def monitor_mode(
    monitor_id: str,
    mode: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_manager),
):
    """listen = hear both sides, nobody hears you; whisper = only the agent hears you."""
    def go():
        return monitor.set_mode(db, _own_monitor(db, tenant_id, user, monitor_id), mode)

    try:
        data = await _run(go)
    except monitor.MonitorError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "call_monitor_mode", {"monitor_id": monitor_id, "mode": data["mode"]}, "voice_call")
    return data


@router.post("/voice/dialer/monitor/{monitor_id}/end")
async def monitor_end(
    monitor_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_manager),
):
    def go():
        m = _own_monitor(db, tenant_id, user, monitor_id)
        events = monitor.end(db, m)
        return monitor.monitor_dict(db, m), events

    data, events = await _run(go)
    await _flush(events)
    return data


@router.get("/voice/manual/config")
def manual_config(user: User = Depends(get_current_active_user)):
    """Caller ID choices for the drawer (default = the first number)."""
    return manual.config()


@router.post("/voice/manual/calls")
async def manual_start(
    to: str = Body(..., embed=True),
    from_number: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Log the call and make the caller busy; the browser then places it."""
    try:
        data, events = await _run(manual.start, db, tenant_id, user, to, from_number)
    except manual.ManualCallError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    await _flush(events)
    return data


@router.get("/voice/manual/calls")
def manual_history(
    user_id: str | None = Query(None),
    before: str | None = Query(None),
    limit: int = Query(30),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    return manual.history(db, tenant_id, user, user_filter=user_id, before=before, limit=limit)


def _own_call(db: Session, tenant_id: str, user: User, call_id: str):
    call = manual.find(db, call_id)
    if call is None or str(call.tenant_id) != str(tenant_id) or str(call.user_id) != str(user.id):
        raise HTTPException(status_code=404, detail="Call not found")
    return call


@router.get("/voice/manual/calls/{call_id}")
def manual_get(
    call_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    return manual.call_dict(_own_call(db, tenant_id, user, call_id))


@router.post("/voice/manual/calls/{call_id}/end")
async def manual_end(
    call_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Hang up (also sent when the browser's call drops on its own)."""
    def go():
        call = _own_call(db, tenant_id, user, call_id)
        events = manual.end(db, call)
        db.refresh(call)
        return manual.call_dict(call), events

    data, events = await _run(go)
    await _flush(events)
    return data


@router.post("/voice/manual/calls/{call_id}/sim-answer")
async def manual_sim_answer(
    call_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(get_current_active_user),
):
    """Simulator only: the person picks up."""
    _sim_only()

    def go():
        call = _own_call(db, tenant_id, user, call_id)
        events = manual.sim_answer(db, call)
        db.refresh(call)
        return manual.call_dict(call), events

    data, events = await _run(go)
    await _flush(events)
    return data


@router.get("/voice/manual/calls/{call_id}/recording")
def manual_recording(
    call_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(_user_from_header_or_query),
):
    """Play a manual call's recording — manager-class only."""
    if (user.role or "").lower() not in _MANAGER_ROLES:
        raise HTTPException(status_code=403, detail="Recordings are for managers")
    call = manual.find(db, call_id)
    if call is None or str(call.tenant_id) != str(user.tenant_id) or not call.recording_id:
        raise HTTPException(status_code=404, detail="Recording not found")
    try:
        kind, payload, ctype = service.recording_payload(db, call.recording_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if kind == "url":
        return RedirectResponse(payload)
    resp = _audio_response(request, payload, ctype, f"manual-call-{call_id}")
    if request.query_params.get("download") == "1":
        ext = "wav" if "wav" in ctype else "mp3"
        resp.headers["Content-Disposition"] = f'attachment; filename="manual-call-{call_id}.{ext}"'
    return resp


# ---- Simulator (dev only: no Telnyx keys, not production) ----
# Everything goes through simulator.py, which feeds carrier-format payloads to
# the same webhook code the real Telnyx requests hit.

def _sim_only() -> None:
    if not telnyx.simulating():
        raise HTTPException(status_code=404, detail="simulator is off")


@router.post("/voice/dialer/sim/inbound")
async def sim_inbound(
    phone: str = Body(..., embed=True),
    text: str = Body("YES", embed=True),
    to: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """A client texts one of our numbers (Messages API inbound webhook)."""
    _sim_only()
    fleet = service.fleet_numbers()
    result, events = await _run(simulator.text_in, db, phone, text, to or (fleet[0] if fleet else None))
    await _flush(events)
    return result


@router.post("/voice/dialer/sim/call/{attempt_id}")
async def sim_call(
    attempt_id: str,
    result: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """The customer leg does something: human | machine | no_answer | busy |
    hangup (customer hangs up a connected call)."""
    _sim_only()
    if result not in simulator.RESULTS:
        raise HTTPException(status_code=400, detail="unknown result")

    def play():
        att = service.find_attempt(db, attempt_id, None)
        if att is None or str(att.tenant_id) != str(tenant_id):
            return None, []
        events = simulator.play(db, att, result) + service.tick(db, tenant_id)
        db.refresh(att)
        return service.attempt_dict(att), events

    data, events = await _run(play)
    if data is None:
        raise HTTPException(status_code=404, detail="attempt not found")
    await _flush(events)
    return data


@router.put("/voice/dialer/sim/mode")
async def sim_mode(
    mode: str = Body(..., embed=True),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """What simulated calls do on their own (default: a live person answers)."""
    _sim_only()
    return {"sim_mode": simulator.set_mode(tenant_id, mode)}


@router.put("/voice/dialer/sim/ignore-hours")
async def sim_ignore_hours(
    on: bool = Body(..., embed=True),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    _user: User = Depends(_require_manager),
):
    """Waive calling hours while testing outside US hours (simulator only)."""
    _sim_only()
    value = simulator.set_ignore_hours(tenant_id, on)
    await _flush(await _run(service.tick, db, tenant_id))
    return {"sim_ignore_hours": value}
