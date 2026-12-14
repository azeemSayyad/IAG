"""Meetings on Google Meet (Stan, 2026-12-03) or Zoom inside the portal (2026-12-11).

super_admin creates a meeting with a pasted Google Meet link and invites everyone
or picked people; invited users see it, get a notification, and a reminder popup
from 10 minutes before (apps/frontendall/meeting-reminder.js polls /reminders).
Zoom meetings (provider "zoom", app/meetings/zoom.py) are created on our Zoom account by
the portal and joined inside the portal with the Meeting SDK (GET /{id}/zoom-join).
A meeting moves to Past when marked done, or by itself OVERRUN after its planned end.
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_active_user, get_tenant_id, require_role
from app.meetings import zoom
from app.models.meeting import Meeting
from app.models.user import User
from app.notifications.service import create_notification
from app.realtime.websocket import emit_to_user_room

router = APIRouter(prefix="/meetings", tags=["meetings"])

# Who manages meetings (create / edit / done / cancel, sees all, joins as host): super_admin
# and the Head Manager (owner, 2026-12-14). dev passes every gate.
MANAGERS = ("super_admin", "head")
_require_owner = require_role(*MANAGERS)

REMIND_BEFORE = timedelta(minutes=10)
OVERRUN = timedelta(minutes=30)   # still joinable this long after the planned end
PAST_LIMIT = 50


def clean_link(raw: str) -> str:
    """A Google Meet link, as https://meet.google.com/<code>. Anything else is refused:
    this link is opened by every invited person."""
    s = (raw or "").strip()
    if not re.match(r"^https?://", s, re.I):
        s = "https://" + s
    try:
        u = urlsplit(s)
        host = u.netloc.lower()
    except ValueError:
        host = ""
    if host != "meet.google.com" or not re.fullmatch(r"/([a-z]{3}-[a-z]{4}-[a-z]{3}|lookup/[\w-]{1,100})/?", u.path, re.I):
        raise ValueError("Paste a Google Meet link, like https://meet.google.com/abc-defg-hij")
    return "https://meet.google.com" + u.path.rstrip("/")


class MeetingIn(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    notes: Optional[str] = Field(default=None, max_length=2000)
    provider: Literal["meet", "zoom"] = "meet"
    link: str = Field(default="", max_length=300)   # Google Meet only; Zoom's comes from Zoom
    starts_at: AwareDatetime
    minutes: int = Field(default=60, ge=5, le=480)
    user_ids: Optional[list[UUID]] = None   # None = everyone

    @field_validator("title", mode="before")
    @classmethod
    def _title(cls, v):
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _link(self):
        self.link = clean_link(self.link) if self.provider == "meet" else ""
        return self


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _name(u: User) -> str:
    return f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email


def _users(db: Session, tenant_id):
    return db.query(User).filter(User.tenant_id == tenant_id, User.deleted_at.is_(None), User.status == "active")


def _invited(db: Session, m: Meeting) -> list[User]:
    q = _users(db, m.tenant_id)
    if m.user_ids is not None:
        q = q.filter(User.id.in_([UUID(x) for x in m.user_ids]))
    return q.order_by(User.first_name, User.last_name).all()


def _is_past(m: Meeting, now: datetime) -> bool:
    return m.ended_at is not None or now >= m.starts_at + timedelta(minutes=m.minutes) + OVERRUN


def _mine(db: Session, tenant_id, user: User):
    """Meetings this user is invited to or created."""
    return db.query(Meeting).filter(
        Meeting.tenant_id == tenant_id, Meeting.cancelled_at.is_(None),
        or_(Meeting.user_ids.is_(None), Meeting.user_ids.contains([str(user.id)]), Meeting.created_by == user.id),
    )


def _get(db: Session, tenant_id, meeting_id: UUID) -> Meeting:
    m = db.query(Meeting).filter(Meeting.id == meeting_id, Meeting.tenant_id == tenant_id,
                                 Meeting.cancelled_at.is_(None)).first()
    if not m:
        raise HTTPException(status_code=404, detail="Meeting not found")
    return m


def _zoom_or_503():
    if not zoom.ready():
        raise HTTPException(status_code=503, detail="Zoom isn't set up on the server yet")


def _out(m: Meeting, now: datetime, host: str = "") -> dict:
    is_zoom = m.provider == "zoom"
    return {
        "id": str(m.id), "title": m.title, "notes": m.notes, "link": m.link, "provider": m.provider,
        # Where "Join meeting" goes: Meet opens in a new tab; Zoom opens inside the portal.
        "join_url": f"/sms/#/meetings?join={m.id}" if is_zoom else m.link,
        "starts_at": m.starts_at.isoformat(), "minutes": m.minutes,
        "host": host, "everyone": m.user_ids is None,
        "past": _is_past(m, now), "live": not _is_past(m, now) and now >= m.starts_at,
    }


def _picked(db: Session, tenant_id, ids: Optional[list[UUID]]) -> Optional[list[str]]:
    if ids is None:
        return None
    found = [str(u.id) for u in _users(db, tenant_id).filter(User.id.in_(ids)).all()] if ids else []
    if not found:
        raise HTTPException(status_code=422, detail="Pick at least one person")
    return found


def _when(m: Meeting) -> str:
    t = m.starts_at.astimezone(ZoneInfo("America/New_York"))
    return f"{t:%a, %b} {t.day} at {t.hour % 12 or 12}:{t:%M %p} Eastern"


def _tell(db: Session, bg: BackgroundTasks, m: Meeting, sender: User, people: list[User], what: str) -> None:
    """One Notifications row each (not the sender) and a live nudge to everyone's open tabs."""
    # notifications.html renders the text as HTML.
    title = re.sub(r"[<>&]", "", f"{what}: {m.title}")[:200]
    for u in people:
        if u.id != sender.id:
            create_notification(db, m.tenant_id, u.id, type="appointment", title=title,
                                body=f"{_when(m)}. Open Meetings in the sidebar to see it.",
                                link="/sms/#/meetings", resource_type="meeting", resource_id=m.id, commit=False)
    _nudge(bg, m, people)


def _nudge(bg: BackgroundTasks, m: Meeting, people: list[User]) -> None:
    """Refresh open pages and reminder cards, the creator's too."""
    bg.add_task(_emit, {str(u.id) for u in people} | {str(m.created_by)})


async def _emit(user_ids: set[str]) -> None:
    for uid in user_ids:
        try:
            # An event name both socket layers already pass on (same as announcements).
            await emit_to_user_room(uid, "inapp_message", {"kind": "meeting"})
        except Exception:
            pass  # the pages poll as well


@router.get("")
def list_meetings(db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                  user: User = Depends(get_current_active_user)):
    """Invited users get theirs; super_admin gets all of them, with who is invited."""
    now = _now()
    owner = user.role in (*MANAGERS, "dev")
    q = (db.query(Meeting).filter(Meeting.tenant_id == tenant_id, Meeting.cancelled_at.is_(None))
         if owner else _mine(db, tenant_id, user))
    # Nothing that started over a day ago can still be open (max 8 h + OVERRUN).
    recent = q.filter(Meeting.starts_at > now - timedelta(days=1)).order_by(Meeting.starts_at).all()
    old = (q.filter(Meeting.starts_at <= now - timedelta(days=1))
           .order_by(Meeting.starts_at.desc()).limit(PAST_LIMIT).all())
    names = {str(u.id): _name(u) for u in db.query(User).filter(User.tenant_id == tenant_id).all()}

    def row(m: Meeting) -> dict:
        out = _out(m, now, names.get(str(m.created_by), ""))
        if owner:
            out["user_ids"] = m.user_ids
            out["people"] = [names[x] for x in (m.user_ids or []) if x in names]
        return out

    rows = [row(m) for m in recent]
    past = sorted([r for r in rows if r["past"]], key=lambda r: r["starts_at"], reverse=True)
    return {"can_manage": owner, "zoom_ready": owner and zoom.ready(), "upcoming": [r for r in rows if not r["past"]],
            "past": (past + [row(m) for m in old])[:PAST_LIMIT]}


@router.get("/people")
def people(db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
           _: User = Depends(_require_owner)):
    return [{"id": str(u.id), "name": _name(u), "role": u.role}
            for u in _users(db, tenant_id).order_by(User.first_name, User.last_name).all()]


@router.get("/reminders")
def reminders(db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
              user: User = Depends(get_current_active_user)):
    """Meetings starting within 10 minutes, or running now (until the planned end)."""
    now = _now()
    rows = (_mine(db, tenant_id, user)
            .filter(Meeting.ended_at.is_(None), Meeting.starts_at <= now + REMIND_BEFORE,
                    Meeting.starts_at > now - timedelta(days=1))
            .order_by(Meeting.starts_at).all())
    return [{**_out(m, now), "starts_in": int((m.starts_at - now).total_seconds())}
            for m in rows if now < m.starts_at + timedelta(minutes=m.minutes)]


@router.get("/open")
def open_meetings(db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
                  user: User = Depends(get_current_active_user)):
    """This user's meetings that aren't over yet: the sidebar count, the "you're invited"
    popup (who created it and when) and the reminder card (`remind`)."""
    now = _now()
    rows = [m for m in (_mine(db, tenant_id, user)
                        .filter(Meeting.ended_at.is_(None), Meeting.starts_at > now - timedelta(days=1))
                        .order_by(Meeting.starts_at).all()) if not _is_past(m, now)]
    hosts = {m.created_by for m in rows}
    names = {u.id: _name(u) for u in db.query(User).filter(User.id.in_(hosts)).all()} if hosts else {}
    return [{**_out(m, now, names.get(m.created_by, "")),
             "starts_in": int((m.starts_at - now).total_seconds()),
             "created_at": m.created_at.isoformat() if m.created_at else None,
             "by_me": m.created_by == user.id,
             "remind": m.starts_at <= now + REMIND_BEFORE and now < m.starts_at + timedelta(minutes=m.minutes)}
            for m in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_meeting(body: MeetingIn, bg: BackgroundTasks, db: Session = Depends(get_db),
                   tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    if body.starts_at < _now() - timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="That time has already passed")
    m = Meeting(tenant_id=tenant_id, title=body.title, notes=(body.notes or "").strip() or None, link=body.link,
                starts_at=body.starts_at, minutes=body.minutes, provider=body.provider,
                user_ids=_picked(db, tenant_id, body.user_ids), created_by=user.id)
    if body.provider == "zoom":
        _zoom_or_503()
        try:
            z = zoom.create(body.title, body.starts_at, body.minutes)
        except zoom.ZoomError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        m.zoom_meeting_id, m.zoom_passcode, m.link = z["id"], z["password"], z["join_url"][:500]
    db.add(m)
    db.flush()
    _tell(db, bg, m, user, _invited(db, m), "New meeting")
    db.commit()
    return _out(m, _now(), _name(user))


@router.put("/{meeting_id}")
def update_meeting(meeting_id: UUID, body: MeetingIn, bg: BackgroundTasks, db: Session = Depends(get_db),
                   tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    m = _get(db, tenant_id, meeting_id)
    if _is_past(m, _now()):
        raise HTTPException(status_code=409, detail="This meeting is over")
    moved = body.starts_at != m.starts_at
    if moved and body.starts_at < _now() - timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="That time has already passed")
    if body.provider != m.provider:
        raise HTTPException(status_code=422, detail="Can't switch between Zoom and Google Meet. Cancel it and create a new one.")
    is_zoom = m.provider == "zoom"
    new_link = not is_zoom and body.link != m.link
    if is_zoom and (moved or body.title != m.title or body.minutes != m.minutes):
        _zoom_or_503()
        try:
            zoom.update(m.zoom_meeting_id, body.title, body.starts_at, body.minutes)
        except zoom.ZoomError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
    before = {u.id: u for u in _invited(db, m)}
    m.title, m.notes = body.title, (body.notes or "").strip() or None
    if not is_zoom:
        m.link = body.link
    m.starts_at, m.minutes = body.starts_at, body.minutes
    m.user_ids = _picked(db, tenant_id, body.user_ids)
    db.flush()
    after = _invited(db, m)
    ids = {u.id for u in after}
    _tell(db, bg, m, user, [u for u in after if u.id not in before], "New meeting")
    _tell(db, bg, m, user, [u for i, u in before.items() if i not in ids], "You are no longer invited")
    stayed = [u for u in after if u.id in before]
    if moved or new_link:
        _tell(db, bg, m, user, stayed, "Meeting time changed" if moved else "New meeting link")
    else:
        _nudge(bg, m, stayed)
    db.commit()
    return _out(m, _now())


@router.post("/{meeting_id}/done")
def mark_done(meeting_id: UUID, bg: BackgroundTasks, db: Session = Depends(get_db),
              tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    m = _get(db, tenant_id, meeting_id)
    if m.starts_at > _now():
        raise HTTPException(status_code=409, detail="This meeting hasn't started. Cancel it instead.")
    m.ended_at = m.ended_at or _now()
    _nudge(bg, m, _invited(db, m))
    db.commit()
    return _out(m, _now())


@router.delete("/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_meeting(meeting_id: UUID, bg: BackgroundTasks, db: Session = Depends(get_db),
                   tenant_id: str = Depends(get_tenant_id), user: User = Depends(_require_owner)):
    """Cancel an open meeting (invited people are told), or remove a past one quietly."""
    m = _get(db, tenant_id, meeting_id)
    if not _is_past(m, _now()):
        _tell(db, bg, m, user, _invited(db, m), "Meeting cancelled")
        if m.provider == "zoom" and m.zoom_meeting_id and zoom.ready():
            zoom.delete(m.zoom_meeting_id)
    m.cancelled_at = _now()
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{meeting_id}/zoom-join")
def zoom_join(meeting_id: UUID, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
              user: User = Depends(get_current_active_user), guest: bool = False):
    """What the browser SDK needs to join one Zoom meeting: only for people invited (or a
    super_admin), only while it's open. A super_admin joins as host (ZAK) unless `guest`:
    our one Zoom host can run one meeting at a time, so when another is still going the page
    asks again with guest=1 and joins as a participant."""
    owner = user.role in (*MANAGERS, "dev")
    q = db.query(Meeting).filter(Meeting.id == meeting_id, Meeting.tenant_id == tenant_id,
                                 Meeting.cancelled_at.is_(None))
    m = (q if owner else _mine(db, tenant_id, user).filter(Meeting.id == meeting_id)).first()
    if not m or m.provider != "zoom" or not m.zoom_meeting_id:
        raise HTTPException(status_code=404, detail="Meeting not found")
    if _is_past(m, _now()):
        raise HTTPException(status_code=409, detail="This meeting is over")
    _zoom_or_503()
    zak = ""
    if owner and not guest:
        try:
            zak = zoom.zak()
        except zoom.ZoomError:
            pass   # joins as a participant instead
    return {
        "sdk_key": zoom.settings.ZOOM_SDK_KEY,
        "signature": zoom.signature(m.zoom_meeting_id, host=bool(zak)),
        "meeting_number": m.zoom_meeting_id, "password": m.zoom_passcode or "",
        "user_name": _name(user), "user_email": user.email or "", "zak": zak,
        "title": m.title, "host": bool(zak),
        # Zoom's own link: "Open in Zoom app" (the desktop app is smoother for big trainings).
        "join_url": m.link if (m.link or "").startswith("https://") else "",
    }
