"""Agents page (super_admin): every user's live status, their day, and listening to
an agent at any time. Presence beats (POST /presence) come from every signed-in user.

Sync SQLAlchemy only runs in `def` routes (FastAPI's threadpool) or through `_run`
inside `async def` ones — never on the event loop (CLAUDE.md: that froze the app)."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agents_admin import service
from app.core.database import get_db
from app.core.deps import get_current_active_user, get_tenant_id, require_role
from app.models.user import User
from app.voice_dialer import monitor
from app.voice_dialer.router import _audit, _flush, _run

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
