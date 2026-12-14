"""
Admin Router

Endpoints:
- POST /admin/campaigns — Create campaign
- GET /admin/campaigns — List campaigns
- GET /admin/campaigns/{id} — Get campaign
- PATCH /admin/campaigns/{id} — Update campaign
- DELETE /admin/campaigns/{id} — Delete campaign
- GET /admin/campaigns/{id}/performance — Campaign performance
- GET /admin/analytics/overview — Tenant analytics overview
- GET /admin/analytics/agents — Agent analytics
- GET /admin/analytics/campaigns — Campaign analytics
- GET /admin/analytics/trends — Daily trends
- GET /admin/analytics/ai — AI performance metrics
- GET /admin/analytics/ai/prompts — Best performing prompts
- GET /admin/analytics/ai/timing — Best outreach timing
- GET /admin/analytics/ai/objections — Objection patterns
"""

from typing import Optional
from uuid import UUID
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_tenant_id, get_current_active_user, require_role, ADMIN_OR_HEAD
from app.models.user import User
from app.auth.avatar import resolve_avatar_url
from app.admin.services.campaigns import (
    create_campaign,
    update_campaign,
    get_campaign,
    list_campaigns,
    delete_campaign,
    get_campaign_performance,
)
from app.admin.services.analytics import (
    get_tenant_analytics,
    get_agent_analytics,
    get_campaign_analytics,
    get_daily_trends,
)
from app.admin.services.ai_analytics import (
    get_ai_performance_metrics,
    get_best_performing_prompts,
    get_best_outreach_timing,
    get_objection_patterns,
)

router = APIRouter(prefix="/admin", tags=["admin"])


class CampaignCreate(BaseModel):
    name: str
    description: Optional[str] = None
    tone: str = "friendly"
    prompt_template: Optional[str] = None
    objection_prompts: dict = {}
    max_retries: int = 3
    retry_delay_hours: int = 24
    retry_tones: list = ["friendly", "professional", "urgent"]
    booking_enabled: bool = True
    slot_duration_minutes: int = 15
    max_days_ahead: int = 3
    business_hours_start: int = 10
    business_hours_end: int = 21
    target_sources: list = []
    target_states: list = []
    min_lead_score: int = 0
    max_lead_score: int = 100


class CampaignUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    tone: Optional[str] = None
    prompt_template: Optional[str] = None
    objection_prompts: Optional[dict] = None
    max_retries: Optional[int] = None
    retry_delay_hours: Optional[int] = None
    retry_tones: Optional[list] = None
    booking_enabled: Optional[bool] = None
    target_sources: Optional[list] = None
    target_states: Optional[list] = None
    min_lead_score: Optional[int] = None
    max_lead_score: Optional[int] = None


# Campaign endpoints
@router.post("/campaigns")
def create_campaign_endpoint(
    request: CampaignCreate,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Create a new campaign."""
    campaign = create_campaign(db, tenant_id, request.model_dump())
    return {"id": str(campaign.id), "name": campaign.name}


@router.get("/campaigns")
def list_campaigns_endpoint(
    status: Optional[str] = None,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """List all campaigns."""
    campaigns = list_campaigns(db, tenant_id, status)
    return {
        "campaigns": [
            {
                "id": str(c.id),
                "name": c.name,
                "status": c.status,
                "tone": c.tone,
                "total_leads": c.total_leads,
                "total_contacted": c.total_contacted,
                "total_replied": c.total_replied,
                "total_booked": c.total_booked,
                "total_won": c.total_won,
            }
            for c in campaigns
        ]
    }


@router.get("/campaigns/{campaign_id}")
def get_campaign_endpoint(
    campaign_id: UUID,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get a campaign by ID."""
    campaign = get_campaign(db, campaign_id, tenant_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


@router.patch("/campaigns/{campaign_id}")
def update_campaign_endpoint(
    campaign_id: UUID,
    request: CampaignUpdate,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Update a campaign."""
    campaign = update_campaign(db, campaign_id, tenant_id, request.model_dump(exclude_unset=True))
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return {"id": str(campaign.id), "name": campaign.name}


@router.delete("/campaigns/{campaign_id}")
def delete_campaign_endpoint(
    campaign_id: UUID,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Delete a campaign."""
    if not delete_campaign(db, campaign_id, tenant_id):
        raise HTTPException(status_code=404, detail="Campaign not found")
    return {"message": "Campaign deleted"}


@router.get("/campaigns/{campaign_id}/performance")
def campaign_performance_endpoint(
    campaign_id: UUID,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get campaign performance metrics."""
    return get_campaign_performance(db, campaign_id, tenant_id)


# Analytics endpoints
@router.get("/analytics/overview")
def analytics_overview(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get tenant analytics overview."""
    return get_tenant_analytics(db, tenant_id, start_date, end_date)


@router.get("/analytics/agents")
def analytics_agents(
    agent_id: Optional[UUID] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get agent analytics."""
    return {"agents": get_agent_analytics(db, tenant_id, agent_id, start_date, end_date)}


@router.get("/analytics/campaigns")
def analytics_campaigns(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get campaign analytics."""
    return {"campaigns": get_campaign_analytics(db, tenant_id, start_date, end_date)}


@router.get("/analytics/trends")
def analytics_trends(
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get daily trends."""
    return {"trends": get_daily_trends(db, tenant_id, days)}


@router.get("/analytics/ai")
def ai_analytics(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get AI performance metrics."""
    return get_ai_performance_metrics(db, tenant_id, start_date, end_date)


@router.get("/analytics/ai/prompts")
def ai_prompts(
    limit: int = Query(5, ge=1, le=20),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get best performing prompts."""
    return {"prompts": get_best_performing_prompts(db, tenant_id, limit)}


@router.get("/analytics/ai/timing")
def ai_timing(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get best outreach timing."""
    return get_best_outreach_timing(db, tenant_id)


@router.get("/analytics/ai/objections")
def ai_objections(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(get_current_active_user),
):
    """Get objection patterns."""
    return get_objection_patterns(db, tenant_id)


# ===== User management (admin-only): create users, set/reset passwords =====
# Admin (tenant_admin / super_admin) can add system users and (re)set their
# passwords so every login has its own unique password.

from app.core.security import hash_password
from app.models.agent import Agent
from app.core.agent_profile import ensure_agent_profile, sync_profile_status

# IAG runs with three roles: "agent", "head" (Head Manager) and "super_admin".
# A Head Manager is an admin everywhere except company Expenses, Contacts and
# editing the Training program, and unlike an admin it also works the SMS queue.
# The legacy lead/manager/tenant_admin roles are still understood by the gates
# (so an old row keeps working until it is reassigned) but can no longer be
# assigned.
_ALLOWED_NEW_ROLES = {"agent", "head", "super_admin"}


def _assignable_roles(current_user: User) -> set[str]:
    """Roles the current user is allowed to assign when creating/updating a user.

    Only a "dev" can create or promote users to the "dev" role — admins cannot.
    A Head Manager onboards agents only — it can never mint or promote a
    Head Manager or Super Admin.
    """
    if current_user.role == "head":
        return {"agent"}
    roles = set(_ALLOWED_NEW_ROLES)
    if current_user.role == "dev":
        roles.add("dev")
    return roles


def _ensure_can_manage(current_user: User, user: User) -> None:
    """A Head Manager may only touch agent accounts (password, role/status, remove)."""
    if current_user.role == "head" and user.role != "agent":
        raise HTTPException(status_code=403, detail="Head Managers can only manage agents")

# EVERY user gets an agent profile now (see app/core/agent_profile.py) so any
# role can log its own deals. Only these roles get a ROUTABLE one — the rest are
# created inactive so lead distribution and booking never hand them a customer.
_AGENT_ROLES = {"agent", "lead", "manager"}


class CreateUserRequest(BaseModel):
    email: str
    password: str
    first_name: str
    last_name: str
    role: str = "agent"
    personal_phone: Optional[str] = None   # agent's personal work number (AI never uses it)


class SetPasswordRequest(BaseModel):
    password: str


class UpdateUserRequest(BaseModel):
    role: Optional[str] = None
    status: Optional[str] = None   # active | suspended
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    personal_phone: Optional[str] = None   # "" clears; a super_admin's sign-in code goes here


def _leave_sms_queue(db: Session, user: User) -> None:
    """A disabled user goes OFFLINE in the SMS queue immediately, and any lead
    they were only OFFERED (not yet accepted) returns to the pool for someone else."""
    from app.models.sms import SmsLead, SmsQueueAgent
    row = db.query(SmsQueueAgent).filter(SmsQueueAgent.user_id == user.id).first()
    if row:
        row.status, row.queue_position, row.current_lead_id = "OFFLINE", None, None
        row.voice_ready = False
    db.query(SmsLead).filter(
        SmsLead.assigned_agent_id == user.id, SmsLead.status == "ASSIGNED"
    ).update({SmsLead.status: "QUEUED", SmsLead.assigned_agent_id: None}, synchronize_session=False)


@router.get("/users")
def list_users(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """List all users in the tenant (admin only)."""
    q = db.query(User).filter(User.tenant_id == tenant_id, User.deleted_at.is_(None))
    # Dev accounts are managed only by devs — hide them from non-dev admins so
    # they can't see, edit, or remove a dev (mirrors the hidden "Dev" role option).
    if current_user.role != "dev":
        q = q.filter(User.role != "dev")
    # A Head Manager only onboards/manages agents, so it only sees agents.
    if current_user.role == "head":
        q = q.filter(User.role == "agent")
    users = q.order_by(User.created_at.desc()).all()
    return {
        "items": [
            {
                "id": str(u.id),
                "email": u.email,
                "first_name": u.first_name,
                "last_name": u.last_name,
                "role": u.role,
                "status": u.status,
                "avatar_url": resolve_avatar_url(u),
                # Where a super_admin's sign-in code is texted (app/auth/mfa.py).
                "personal_phone": (u.preferences or {}).get("personal_phone") if isinstance(u.preferences, dict) else None,
            }
            for u in users
        ],
        "total": len(users),
    }


@router.post("/users", status_code=201)
def create_user(
    request: CreateUserRequest,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Create a system user (admin only) with a unique password."""
    role = (request.role or "agent").strip()
    if role not in _assignable_roles(current_user):
        raise HTTPException(status_code=422, detail=f"Invalid role: {role}")
    if len(request.password or "") < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters")
    email = request.email.strip().lower()
    existing = db.query(User).filter(User.email == email).first()
    if existing and existing.deleted_at is None:
        raise HTTPException(status_code=409, detail="A user with that email already exists")

    prefs = {}
    if request.personal_phone:
        # Admin-assigned personal work number. Stored on the USER, never on the
        # AI sender pool — the AI never uses it for outbound. Agent can't edit it.
        prefs["personal_phone"] = request.personal_phone.strip()

    if existing is not None:
        # The email belongs to a user that was removed (soft-deleted; users.email
        # is globally unique so a fresh INSERT would 500). Re-adding the same
        # email means "bring this login back" — revive the row as a new account.
        if str(existing.tenant_id) != str(tenant_id):
            raise HTTPException(status_code=409, detail="A user with that email already exists")
        existing.deleted_at = None
        existing.password_hash = hash_password(request.password)
        existing.first_name = request.first_name.strip()
        existing.last_name = request.last_name.strip()
        existing.role = role
        existing.status = "active"
        existing.preferences = prefs
        existing.failed_login_attempts = 0
        existing.locked_until = None
        sync_profile_status(db, existing)   # profile exists for every role; routable only for operators
        db.commit()
        db.refresh(existing)
        return {"id": str(existing.id), "email": existing.email, "role": existing.role}

    user = User(
        tenant_id=tenant_id,
        email=email,
        password_hash=hash_password(request.password),
        first_name=request.first_name.strip(),
        last_name=request.last_name.strip(),
        role=role,
        status="active",
        preferences=prefs,
    )
    db.add(user)
    db.flush()

    # Every role gets an agent profile so it can log its own deals; only
    # operator roles get a routable (active) one.
    ensure_agent_profile(db, user, commit=False)
    db.commit()
    db.refresh(user)
    return {"id": str(user.id), "email": user.email, "role": user.role}


@router.post("/users/{user_id}/password")
def set_user_password(
    user_id: UUID,
    request: SetPasswordRequest,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Reset a user's password (admin only)."""
    if len(request.password or "") < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters")
    user = db.query(User).filter(
        User.id == user_id, User.tenant_id == tenant_id, User.deleted_at.is_(None)
    ).first()
    if not user or (user.role == "dev" and current_user.role != "dev"):
        raise HTTPException(status_code=404, detail="User not found")
    _ensure_can_manage(current_user, user)
    user.password_hash = hash_password(request.password)
    db.commit()
    return {"id": str(user.id), "status": "password_updated"}


@router.patch("/users/{user_id}")
def update_user(
    user_id: UUID,
    request: UpdateUserRequest,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Update a user's name, role and/or status (admin only)."""
    user = db.query(User).filter(
        User.id == user_id, User.tenant_id == tenant_id, User.deleted_at.is_(None)
    ).first()
    if not user or (user.role == "dev" and current_user.role != "dev"):
        raise HTTPException(status_code=404, detail="User not found")
    _ensure_can_manage(current_user, user)
    if str(user.id) == str(current_user.id) and (request.role or request.status):
        raise HTTPException(status_code=409, detail="You cannot change your own role or status")

    # Name: the first name is required (users.first_name is NOT NULL); the last
    # name may be blank. Allowed on your own account too.
    if request.first_name is not None:
        first = " ".join(request.first_name.split())
        if not first:
            raise HTTPException(status_code=422, detail="First name is required")
        if len(first) > 100:
            raise HTTPException(status_code=422, detail="First name is too long (100 max)")
        user.first_name = first
    if request.last_name is not None:
        last = " ".join(request.last_name.split())
        if len(last) > 100:
            raise HTTPException(status_code=422, detail="Last name is too long (100 max)")
        user.last_name = last

    if request.personal_phone is not None:
        # A super_admin's sign-in code is texted here (app/auth/mfa.py): only
        # super_admin / dev may change THEIR number, and it is audited.
        from app.core.audit import log_audit_event
        from app.voice_dialer.replies import normalize_phone

        if user.role == "super_admin" and current_user.role not in ("super_admin", "dev"):
            raise HTTPException(status_code=403, detail="Only a Super Admin can change this phone")
        raw = request.personal_phone.strip()
        phone = normalize_phone(raw) if raw else ""
        if raw and not phone:
            raise HTTPException(status_code=422, detail="Enter a US mobile number, e.g. +1 561 555 0123")
        prefs = dict(user.preferences) if isinstance(user.preferences, dict) else {}
        if phone:
            prefs["personal_phone"] = phone
        else:
            prefs.pop("personal_phone", None)
        user.preferences = prefs
        log_audit_event(tenant_id=str(tenant_id), user_id=str(current_user.id), action="set_personal_phone",
                        resource_type="user", resource_id=str(user.id),
                        details={"last4": phone[-4:] if phone else None})

    if request.role is not None:
        role = request.role.strip()
        if role not in _assignable_roles(current_user):
            raise HTTPException(status_code=422, detail=f"Invalid role: {role}")
        user.role = role
        # Every role keeps a profile (so past deals still resolve); changing role
        # only changes whether it is routable.
        sync_profile_status(db, user)

    if request.status is not None:
        st = request.status.strip().lower()
        if st not in ("active", "suspended"):
            raise HTTPException(status_code=422, detail="status must be active or suspended")
        user.status = st
        # Suspended users stop receiving leads. Re-activating a user must NOT make
        # an admin routable — sync_profile_status re-derives it from the role.
        sync_profile_status(db, user)
        if st != "active":
            _leave_sms_queue(db, user)

    db.commit()
    db.refresh(user)
    return {"id": str(user.id), "role": user.role, "status": user.status,
            "first_name": user.first_name, "last_name": user.last_name,
            "personal_phone": (user.preferences or {}).get("personal_phone")
            if isinstance(user.preferences, dict) else None}


@router.delete("/users/{user_id}", status_code=204)
def delete_user(
    user_id: UUID,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Soft-delete a user (admin only). Also deactivates their Agent record so
    they stop receiving leads/booking."""
    if str(user_id) == str(current_user.id):
        raise HTTPException(status_code=409, detail="You cannot remove your own account")
    user = db.query(User).filter(
        User.id == user_id, User.tenant_id == tenant_id, User.deleted_at.is_(None)
    ).first()
    if not user or (user.role == "dev" and current_user.role != "dev"):
        raise HTTPException(status_code=404, detail="User not found")
    _ensure_can_manage(current_user, user)
    user.deleted_at = datetime.now(timezone.utc)
    agent = db.query(Agent).filter(Agent.user_id == user.id).first()
    if agent:
        agent.status = "inactive"
    _leave_sms_queue(db, user)
    db.commit()
    return None


# --- Per-agent caller ID numbers (Sinch) ---

@router.get("/numbers")
def list_agent_numbers(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """List agents with their assigned caller ID numbers (admin view)."""
    from app.models.agent import Agent
    agents = db.query(Agent).filter(Agent.tenant_id == tenant_id).all()
    items = []
    for a in agents:
        u = db.query(User).filter(User.id == a.user_id).first()
        items.append({
            "agent_id": str(a.id),
            "user_id": str(a.user_id),
            "name": (f"{u.first_name} {u.last_name}".strip() if u else str(a.id)),
            "email": (u.email if u else None),
            "caller_number": a.caller_number,
        })
    return {"items": items, "total": len(items)}


@router.post("/users/{user_id}/caller-number")
def set_caller_number(
    user_id: UUID,
    request: dict,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: User = Depends(require_role(*ADMIN_OR_HEAD)),
):
    """Assign or change an agent's caller ID number (admin only).

    Accepts E.164 (e.g. +12125551001) or blank to clear. Enforces one number per
    agent within the tenant (no two agents share a caller ID)."""
    import re
    from app.models.agent import Agent

    number = (request.get("caller_number") or "").strip()
    if number:
        if not re.match(r"^\+?[1-9]\d{6,15}$", number.replace(" ", "").replace("-", "")):
            raise HTTPException(status_code=422, detail="Enter a valid phone number in E.164 format, e.g. +12125551001")
        number = number.replace(" ", "").replace("-", "")
        if not number.startswith("+"):
            number = "+" + number

    agent = db.query(Agent).filter(Agent.user_id == user_id, Agent.tenant_id == tenant_id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found for this user")

    if number:
        clash = db.query(Agent).filter(
            Agent.tenant_id == tenant_id, Agent.caller_number == number, Agent.id != agent.id
        ).first()
        if clash:
            raise HTTPException(status_code=409, detail="That number is already assigned to another agent")

    agent.caller_number = number or None
    db.commit()
    return {"agent_id": str(agent.id), "user_id": str(user_id), "caller_number": agent.caller_number}
