"""Cold calling — HTTP surface, all under /api/v1/cold (super_admin, head + dev).

  GET    /cold/overview                 live lines / queue / today / every list (also ticks)
  PUT    /cold/settings                 on/off, lines per agent, max lines, auto-adjust, ring time
  POST   /cold/lists/upload             CSV -> a new list (RUNNING: dialed as soon as it's on)
  POST   /cold/lists/{id}/pause|resume
  POST   /cold/lists/{id}/dnc-check     {date}: checked against the national DNC list (dials 31 days)
  POST   /cold/lists/{id}/agents        {agent_ids}: who takes this list's calls ([] = every agent)
  POST   /cold/numbers/rest             {number, days}: rest a caller ID (0 = use it again)
  DELETE /cold/lists/{id}               stop it for good
  GET    /cold/leads?status=&list_id=   the people on the lists (RECYCLED = the recycle queue)
  POST   /cold/leads/restart            recycle queue -> dial again from scratch

Carrier webhooks are the YES dialer's (/voice/telnyx/*): a cold call is marked
leg=cold / cold_lead_id and voice_dialer/webhooks.py hands it to calls.py.
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.cold_dialer import engine, lists
from app.core.database import get_db
from app.core.deps import get_tenant_id, require_role
from app.models.user import User

router = APIRouter(prefix="/cold", tags=["cold-calling"])
_require_power = require_role("super_admin", "head")   # head managers too (owner, 2026-12-02)
MAX_UPLOAD_BYTES = 30 * 1024 * 1024


async def _run(fn, *args):
    # Sync DB code stays off the event loop (see voice_dialer/router._run).
    return await run_in_threadpool(fn, *args)


async def _flush(events: list[dict]) -> None:
    from app.voice_dialer.router import _flush as flush

    await flush(events)


@router.get("/overview")
async def overview(period: str = Query("today"), date_from: str | None = Query(None, alias="from"),
                   date_to: str | None = Query(None, alias="to"), db: Session = Depends(get_db),
                   tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    """Live state + the call totals for a period (today / yesterday / week / month /
    all / custom from..to, Eastern days). Also nudges the dialer (no Celery locally)."""
    from app.voice_dialer import service

    await _flush(await _run(service.tick, db, tenant_id))
    return await _run(lists.overview, db, tenant_id, period, date_from, date_to)


@router.put("/settings")
async def settings(data: dict = Body(...), db: Session = Depends(get_db),
                   tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    try:
        return await _run(engine.update_settings, db, tenant_id, data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/lists/upload")
async def upload(file: UploadFile = File(...), name: str = Form(""), dnc_checked_on: str = Form(""),
                 agent_ids: str = Form(""), medicare_ok: str = Form(""),
                 db: Session = Depends(get_db),
                 tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_power)):
    if not (file.filename or "").lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="File must be a CSV")
    raw = await file.read()
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File is too large — up to 30 MB per upload.")
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File must be UTF-8 encoded")
    try:
        return await _run(lists.upload, db, tenant_id, content, name or file.filename or "list.csv", str(user.id),
                          dnc_checked_on or None, [x for x in agent_ids.split(",") if x.strip()],
                          medicare_ok.lower() in ("1", "true", "yes", "on"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/lists/{list_id}/dnc-check")
async def dnc_check(list_id: str, data: dict = Body(default={}), db: Session = Depends(get_db),
                    tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    try:
        return await _run(lists.mark_dnc_checked, db, tenant_id, list_id, data.get("date"))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/lists/{list_id}/agents")
async def list_agents(list_id: str, data: dict = Body(default={}), db: Session = Depends(get_db),
                      tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    """{"agent_ids": [...]} — who takes this list's calls; [] = every Power Dialer agent."""
    try:
        return await _run(lists.set_agents, db, tenant_id, list_id, data.get("agent_ids") or [])
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/numbers/rest")
async def rest_number(data: dict = Body(...), db: Session = Depends(get_db),
                      tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    try:
        return await _run(engine.rest_number, db, tenant_id, str(data.get("number") or ""), int(data.get("days") or 0))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="days must be a number")


@router.post("/lists/{list_id}/{action}")
async def list_action(list_id: str, action: str, db: Session = Depends(get_db),
                      tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    if action not in ("pause", "resume", "restore", "dial-again"):
        raise HTTPException(status_code=404, detail="Unknown action")
    try:
        if action == "restore":            # Undo remove
            return await _run(lists.restore, db, tenant_id, list_id)
        if action == "dial-again":         # the whole list over, once everyone was called
            return await _run(lists.dial_again, db, tenant_id, list_id)
        return await _run(lists.set_status, db, tenant_id, list_id, "PAUSED" if action == "pause" else "RUNNING")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/lists/{list_id}")
async def list_remove(list_id: str, db: Session = Depends(get_db),
                      tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    try:
        return await _run(lists.remove, db, tenant_id, list_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/leads")
async def leads(status: str | None = Query(None), list_id: str | None = Query(None),
                limit: int = Query(100), offset: int = Query(0), db: Session = Depends(get_db),
                tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    return await _run(lists.leads, db, tenant_id, status, list_id, limit, offset)


@router.post("/leads/restart")
async def restart(data: dict = Body(default={}), db: Session = Depends(get_db),
                  tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_power)):
    n = await _run(lists.restart_recycled, db, tenant_id, data.get("lead_ids"), data.get("list_id"))
    return {"restarted": n}
