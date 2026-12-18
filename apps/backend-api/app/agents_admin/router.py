"""Agents page (super_admin): every user's live status, their day, and listening to
an agent at any time. Presence beats (POST /presence) come from every signed-in user.

Sync SQLAlchemy only runs in `def` routes (FastAPI's threadpool) or through `_run`
inside `async def` ones — never on the event loop (CLAUDE.md: that froze the app)."""
from typing import Optional

from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agents_admin import documents, service
from app.core.database import get_db
from app.core.deps import get_current_active_user, get_tenant_id, get_user_from_header_or_query, require_role
from app.models.user import User
from app.voice_dialer import monitor
from app.voice_dialer.router import _audit, _flush, _run, logout_route

router = APIRouter(tags=["agents-admin"])

_require_owner = require_role("super_admin", "head")   # + Head Manager (Stan, 2026-12-06)


class Beat(BaseModel):
    page: Optional[str] = Field(default=None, max_length=2000)
    title: Optional[str] = Field(default=None, max_length=2000)
    visible: bool = True


@router.post("/presence", status_code=204)
def presence_beat(body: Beat, db: Session = Depends(get_db), user: User = Depends(get_current_active_user)):
    """The page this user has open (apps/frontendall/presence.js)."""
    service.beat(db, user, body.page, body.title, body.visible)


@router.get("/agents-admin/agents")
def list_agents(
    period: str = Query("today"),
    date_from: Optional[str] = Query(None, alias="from"),
    date_to: Optional[str] = Query(None, alias="to"),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_owner),
):
    return service.listing(db, tenant_id, user, period, date_from, date_to)


@router.get("/agents-admin/agents/{user_id}")
def agent_detail(
    user_id: str,
    period: str = Query("today"),
    date_from: Optional[str] = Query(None, alias="from"),
    date_to: Optional[str] = Query(None, alias="to"),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_owner),
):
    out = service.detail(db, tenant_id, user, user_id, period, date_from, date_to)
    if out is None:
        raise HTTPException(status_code=404, detail="Not found")
    return out


@router.post("/agents-admin/agents/{user_id}/listen")
async def listen(
    user_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    user: User = Depends(_require_owner),
):
    """Ring this admin's browser in, muted, wherever the agent is (their own room
    between calls, the call's room during one) — and keep following them.
    Ends with POST /voice/dialer/monitor/{id}/end like any listen-in."""
    def go():
        target = service.target_user(db, tenant_id, user_id)
        if target is None:
            raise monitor.MonitorError("Agent not found", 404)
        return monitor.start_agent(db, tenant_id, user, target.id)

    try:
        data, events = await _run(go)
    except monitor.MonitorError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "agent_listen_started", {"agent_user_id": user_id}, "voice_call")
    await _flush(events)
    return data



# ---- Log out + Leads / Dialer (Stan, 2026-12-10; app/voice_dialer/signout.py) ------------

class LogoutBody(BaseModel):
    message: Optional[str] = Field(default=None, max_length=2000)
    force: bool = False   # hang up their call and sign out now


@router.post("/agents-admin/agents/{user_id}/logout")
async def logout_agent(user_id: str, body: LogoutBody = Body(default=LogoutBody()), db: Session = Depends(get_db),
                       tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    """Sign this person out of the portal now; on a call, once it is over and its result saved."""
    return await logout_route(db, tenant_id, user, user_id, body.message or "", body.force)


@router.post("/agents-admin/agents/{user_id}/logout/cancel")
async def cancel_logout(user_id: str, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                        user: User = Depends(_require_owner)):
    from app.voice_dialer import signout

    try:
        out = await _run(signout.cancel_logout, db, tenant_id, user_id)
    except signout.SignoutError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "admin_logout_cancelled", {"agent_user_id": user_id}, "sms_queue_agent")
    return out


class WorkBody(BaseModel):
    allowed: str = Field(..., max_length=10)          # both | sms | dialer
    today_only: bool = False


@router.post("/agents-admin/agents/{user_id}/work")
async def set_work(user_id: str, body: WorkBody, db: Session = Depends(get_db),
                   tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    """Leads + Dialer / Leads only / Dialer only, just for today or until changed."""
    from app.voice_dialer import signout

    try:
        out, events = await _run(signout.set_work_allowed, db, tenant_id, user, user_id, body.allowed, body.today_only)
    except signout.SignoutError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "agent_work_allowed",
           {"agent_user_id": user_id, "allowed": body.allowed, "today_only": body.today_only}, "sms_queue_agent")
    await _flush(events)
    return out


class TransferBody(BaseModel):
    on: bool


@router.post("/agents-admin/agents/{user_id}/transfer")
async def set_transfer(user_id: str, body: TransferBody, db: Session = Depends(get_db),
                       tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    """May this agent transfer calls (to another agent or out to a number)?"""
    from app.voice_dialer import call_controls

    try:
        out = await _run(call_controls.set_can_transfer, db, tenant_id, user, user_id, body.on)
    except call_controls.ControlError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    _audit(tenant_id, user, "agent_can_transfer", {"agent_user_id": user_id, "on": body.on}, "sms_queue_agent")
    return out


# ---- Hiring documents per person (Stan, 2026-12-07) -------------------------------------

_DOC_ROLES = ("super_admin", "head", "dev")


def _file_user(user: User = Depends(get_user_from_header_or_query)) -> User:
    """Download links can't send a header: the token may ride in ?token= (same JWT)."""
    if (user.role or "").lower() not in _DOC_ROLES:
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    return user


def _file_response(found, download: bool):
    if found is None:
        raise HTTPException(status_code=404, detail="File not found")
    kind, payload, ctype, name = found
    if kind == "url":
        return RedirectResponse(payload)
    how = "attachment" if download else "inline"
    return Response(content=payload, media_type=ctype or "application/octet-stream",
                    headers={"Content-Disposition": f"{how}; filename*=UTF-8''{quote(name)}"})


@router.get("/agents-admin/agents/{user_id}/documents")
def agent_documents(user_id: str, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                    _u: User = Depends(_require_owner)):
    out = documents.listing(db, tenant_id, user_id)
    if out is None:
        raise HTTPException(status_code=404, detail="Not found")
    return out


@router.post("/agents-admin/agents/{user_id}/documents")
async def upload_agent_documents(user_id: str, files: list[UploadFile] = File(...),
                                 db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                                 user: User = Depends(_require_owner)):
    got = []
    for f in files[: documents.MAX_FILES + 1]:
        data = await f.read(documents.MAX_BYTES + 1)
        got.append((f.filename, f.content_type, data))
    try:
        return await _run(documents.save, db, tenant_id, user, user_id, got)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/agents-admin/documents/{doc_id}")
def delete_agent_document(doc_id: str, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                          _u: User = Depends(_require_owner)):
    if not documents.remove(db, tenant_id, doc_id):
        raise HTTPException(status_code=404, detail="File not found")
    return {"ok": True}


@router.get("/agents-admin/documents/{doc_id}/file")
def agent_document_file(doc_id: str, download: int = Query(0), db: Session = Depends(get_db),
                        user: User = Depends(_file_user)):
    return _file_response(documents.open_file(db, str(user.tenant_id), doc_id), bool(download))


@router.get("/agents-admin/agents/{user_id}/onboarding/{field}/file")
def agent_onboarding_file(user_id: str, field: str, download: int = Query(0), db: Session = Depends(get_db),
                          user: User = Depends(_file_user)):
    return _file_response(documents.open_onboarding(db, str(user.tenant_id), user_id, field), bool(download))


# ── Carrier mix (CM button; app/compliance/aor.py) ────────────────────────────

def _cm_target(db: Session, tenant_id: str, user_id: str) -> User:
    u = db.query(User).filter(User.tenant_id == tenant_id, User.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="Not found")
    return u


@router.get("/agents-admin/agents/{user_id}/carrier-mix")
def carrier_mix(user_id: str, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                _u: User = Depends(_require_owner)):
    from app.compliance import aor
    _cm_target(db, tenant_id, user_id)
    live = aor.current(db, tenant_id, user_id)
    return {"rows": [{**r, "label": aor.BASIS_LABELS.get(r["sales_basis"], r["sales_basis"]),
                      "in_dropdown": r["carrier"] in aor.ACA_CARRIERS}
                     for r in (live.rows if live else [])],
            "versions": aor.versions(db, tenant_id, user_id), "carriers": aor.ACA_CARRIERS}


@router.post("/agents-admin/agents/{user_id}/carrier-mix/preview")
async def carrier_mix_preview(user_id: str, file: UploadFile = File(...), db: Session = Depends(get_db),
                              tenant_id: str = Depends(get_tenant_id), _u: User = Depends(_require_owner)):
    """Read the CSV and show what would be saved (nothing is saved)."""
    from app.compliance import aor
    await _run(_cm_target, db, tenant_id, user_id)
    return aor.parse_csv(await file.read(2_000_001))


@router.post("/agents-admin/agents/{user_id}/carrier-mix")
async def carrier_mix_save(user_id: str, file: UploadFile = File(...), db: Session = Depends(get_db),
                           tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    """Save = the new live carrier mix; the old one stays in the history."""
    from app.compliance import aor
    data, name = await file.read(2_000_001), file.filename

    def work():
        _cm_target(db, tenant_id, user_id)
        got = aor.parse_csv(data)
        if got["errors"]:
            raise HTTPException(status_code=422, detail="Fix the file first: " + " ".join(got["errors"][:5]))
        aor.save(db, tenant_id, user_id, got["rows"], name, user.id)
        _audit(tenant_id, user, "carrier_mix_uploaded", {"agent_user_id": user_id, "rows": len(got["rows"])},
               resource_type="carrier_mix")
        return carrier_mix(user_id, db=db, tenant_id=tenant_id, _u=user)
    return await _run(work)


@router.get("/agents-admin/carrier-mix/template.csv")
def carrier_mix_template(_u: User = Depends(_file_user)):
    from app.compliance import aor
    return Response(aor.TEMPLATE, media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="carrier_mix_template.csv"'})


@router.get("/agents-admin/carrier-mix/{mix_id}.csv")
def carrier_mix_file(mix_id: str, db: Session = Depends(get_db), user: User = Depends(_file_user)):
    from app.compliance import aor
    from app.models.compliance import AgentCarrierMix
    m = db.query(AgentCarrierMix).filter(AgentCarrierMix.tenant_id == user.tenant_id,
                                         AgentCarrierMix.id == mix_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Not found")
    owner = db.query(User).filter(User.id == m.user_id).first()
    who = "".join(ch for ch in f"{owner.first_name or ''}{owner.last_name or ''}" if ch.isalnum()) if owner else "agent"
    day = m.uploaded_at.strftime("%Y-%m-%d") if m.uploaded_at else ""
    return Response(aor.to_csv(m.rows or []), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="CarrierMix_{who}_{day}.csv"'})


@router.post("/agents-admin/agents/{user_id}/carrier-mix/rows")
def carrier_mix_save_rows(user_id: str, body: dict = Body(...), db: Session = Depends(get_db),
                          tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    """Admin edits in the CM panel (Stan: agents' carriers change constantly): the edited
    rows go through the same checks as an upload and become the new live version."""
    import csv
    import io

    from app.compliance import aor
    _cm_target(db, tenant_id, user_id)
    rows = body.get("rows") or []
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=422, detail="Add at least one row.")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["state", "carrier", "sales_basis"])
    for r in rows[: aor.MAX_ROWS + 1]:
        basis = str(r.get("sales_basis") or "")
        w.writerow([str(r.get("state") or "").strip(), str(r.get("carrier_in_file") or r.get("carrier") or "").strip(),
                    aor.BASIS_LABELS.get(basis, basis)])
    got = aor.parse_csv(buf.getvalue().encode())
    if got["errors"]:
        raise HTTPException(status_code=422, detail=" ".join(got["errors"][:5]))
    aor.save(db, tenant_id, user_id, got["rows"], "Edited in the portal", user.id)
    _audit(tenant_id, user, "carrier_mix_edited", {"agent_user_id": user_id, "rows": len(got["rows"])},
           resource_type="carrier_mix")
    return carrier_mix(user_id, db=db, tenant_id=tenant_id, _u=user)
