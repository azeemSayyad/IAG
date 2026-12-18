"""Call controls for an agent on a dialer call (Stan, 2026-12-18; migration 109).

Covers every call bridged into a call room: Auto Dialer, Power Dialer and inbound
callers (`service.call_room`). The client's PHONE leg sits in that room; the agent's
browser leg joins it (`service.agent_call_script`). The manual Dial drawer has no room
(the browser dials the phone directly): it keeps its own Mute + keypad only.

  Hold      the client stays in the room, held with music (carrier `hold`); the
            agent stays too. Resume = unheld. Mute stays in the browser (voice.ts).
  Transfer  BLIND, only if an admin allowed it for this agent (Agents page,
            `sms_queue_agents.can_transfer`):
            - to an agent: a FREE agent with an open line (claimed like the dialer
              claims one). Their line joins the call room, then ours leaves it —
              the client never moves, so the recording stays one file. The lead,
              its card and the client's callbacks move to the new agent; the first
              agent is free at once, no result to mark. `transferred_from_user_id`
              keeps who passed it on (sale credit: owner's call, see CLAUDE.md).
            - to a number: the client's leg leaves the room and dials it (our caller
              ID). The call is over for us (COMPLETED, `transferred_to`); the agent's
              line goes back to their own room and they mark a result as usual. The
              outside part is NOT recorded.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.sms import SmsAgentAction, SmsLead, SmsQueueAgent, VoiceCallAttempt
from app.models.user import User
from app.sms_queue.services import queue_service as qs
from app.voice_dialer import carrier, replies

logger = logging.getLogger(__name__)

TRANSFER_RING_SECONDS = 30


class ControlError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _evt(to: str, id_, event: str, data: dict) -> dict:
    return {"to": to, "id": str(id_), "event": event, "data": data}


def _name(u: User | None) -> str:
    if u is None:
        return "an agent"
    from app.agents_admin.service import name_of

    return name_of(u)


def _live(db: Session, tenant_id, user_id, lock: bool = False) -> VoiceCallAttempt | None:
    q = (db.query(VoiceCallAttempt)
         .filter(VoiceCallAttempt.tenant_id == tenant_id,
                 VoiceCallAttempt.agent_user_id == user_id,
                 VoiceCallAttempt.status == "CONNECTED")
         .order_by(VoiceCallAttempt.connected_at.desc()))
    if lock:
        q = q.with_for_update()
    return q.first()


def _music_url() -> str:
    from app.voice_dialer import inbound

    return inbound._music_url()


def _sim(att: VoiceCallAttempt) -> bool:
    return carrier.simulating() or str(att.call_uuid or "").startswith("sim-")


# ---- Permission (Agents page) ----------------------------------------------------------

def can_transfer(db: Session, tenant_id, user_id) -> bool:
    a = (db.query(SmsQueueAgent.can_transfer)
         .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.user_id == user_id).first())
    return bool(a and a[0])


def set_can_transfer(db: Session, tenant_id, admin, user_id, on: bool) -> dict:
    from app.agents_admin import service as agents

    if agents.target_user(db, tenant_id, user_id) is None:
        raise ControlError("User not found", 404)
    a = qs._get_or_create_agent(db, str(tenant_id), str(user_id))
    a.can_transfer = bool(on)
    a.can_transfer_set_by = admin.id
    a.can_transfer_set_at = _now()
    db.commit()
    return {"user_id": str(user_id), "can_transfer": a.can_transfer}


# ---- Hold --------------------------------------------------------------------------------

def set_hold(db: Session, tenant_id, user_id, on: bool) -> dict:
    from app.voice_dialer import service

    att = _live(db, tenant_id, user_id, lock=True)
    if att is None or not att.call_uuid:
        db.rollback()
        raise ControlError("You're not on a call", 409)
    if bool(att.on_hold_at) == bool(on):
        db.commit()
        return {"on_hold": bool(att.on_hold_at), "attempt_id": str(att.id)}
    if not _sim(att):
        try:
            carrier.hold(service.call_room(att), att.call_uuid, bool(on), _music_url())
        except carrier.TelnyxError as exc:
            db.rollback()
            logger.warning("call controls: hold=%s failed for %s: %s", on, att.id, exc)
            raise ControlError("The phone company didn't accept that — try again", 502)
    att.on_hold_at = _now() if on else None
    db.commit()
    return {"on_hold": bool(att.on_hold_at), "attempt_id": str(att.id)}


# ---- Transfer ----------------------------------------------------------------------------

def transfer_targets(db: Session, tenant_id, user_id) -> dict:
    """Agents who could take the call right now: line open, free, not me."""
    rows = (db.query(SmsQueueAgent, User)
            .join(User, User.id == SmsQueueAgent.user_id)
            .filter(SmsQueueAgent.tenant_id == tenant_id,
                    SmsQueueAgent.user_id != user_id,
                    SmsQueueAgent.voice_leg_uuid.isnot(None),
                    SmsQueueAgent.status.in_(("AVAILABLE", "ON_CALL")))
            .all())
    out = []
    for a, u in rows:
        free = a.status == "AVAILABLE" and a.current_lead_id is None
        out.append({"user_id": str(u.id), "name": _name(u), "free": free,
                    "status": "Free" if free else "On a call"})
    out.sort(key=lambda r: (not r["free"], r["name"].lower()))
    return {"can_transfer": can_transfer(db, tenant_id, user_id), "agents": out}


def _check(db: Session, tenant_id, user_id) -> VoiceCallAttempt:
    if not can_transfer(db, tenant_id, user_id):
        raise ControlError("Transfers aren't turned on for you — ask an admin", 403)
    att = _live(db, tenant_id, user_id, lock=True)
    if att is None or not att.call_uuid:
        db.rollback()
        raise ControlError("You're not on a call", 409)
    return att


def _unhold(att: VoiceCallAttempt) -> None:
    from app.voice_dialer import service

    if att.on_hold_at and not _sim(att):
        try:
            carrier.hold(service.call_room(att), att.call_uuid, False, _music_url())
        except carrier.TelnyxError as exc:
            logger.info("call controls: unhold before transfer: %s", exc)
    att.on_hold_at = None


def _park(agent_leg: str | None, user_id) -> None:
    """Move an agent's line back to their own room."""
    from app.voice_dialer import service

    if not agent_leg or str(agent_leg).startswith("sim-"):
        return
    try:
        carrier.transfer(agent_leg, service.agent_room_script(user_id))
    except Exception as exc:  # noqa: BLE001 — the browser reopens its line by itself
        logger.info("call controls: park agent line: %s", exc)


def transfer_to_agent(db: Session, tenant_id, user_id, target_id) -> tuple[dict, list[dict]]:
    from app.voice_dialer import inbound, service

    tenant_id = str(tenant_id)
    if str(target_id) == str(user_id):
        raise ControlError("Pick another agent")
    att = _check(db, tenant_id, user_id)
    lead = db.query(SmsLead).filter(SmsLead.id == att.sms_lead_id).first() if att.sms_lead_id else None
    if lead is None:
        db.rollback()
        raise ControlError("This call has no lead to pass on", 409)
    target_user = db.query(User).filter(User.id == target_id, User.tenant_id == tenant_id).first()
    if target_user is None:
        db.rollback()
        raise ControlError("Agent not found", 404)

    # Claim them the way the dialer does: only a free agent with an open line.
    n = (db.query(SmsQueueAgent)
         .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.user_id == target_user.id,
                 SmsQueueAgent.status == "AVAILABLE", SmsQueueAgent.current_lead_id.is_(None),
                 SmsQueueAgent.voice_leg_uuid.isnot(None))
         .update({"current_lead_id": lead.id, "status": "ON_CALL", "updated_at": _now()},
                 synchronize_session=False))
    if n != 1:
        db.rollback()
        raise ControlError(f"{_name(target_user)} isn't free any more — pick someone else", 409)
    target = (db.query(SmsQueueAgent)
              .filter(SmsQueueAgent.tenant_id == tenant_id, SmsQueueAgent.user_id == target_user.id).first())
    _unhold(att)
    att_id = att.id
    db.commit()   # keep the claim; no row lock held over the carrier call

    att = db.query(VoiceCallAttempt).filter(VoiceCallAttempt.id == att_id).with_for_update().first()
    if att is None or att.status != "CONNECTED" or str(att.agent_user_id) != str(user_id):
        target.current_lead_id = None
        target.status = "AVAILABLE"
        db.commit()
        raise ControlError("The call ended before it could be transferred", 409)
    if not _sim(att):
        try:
            # Their line into the call room first, so the client is never alone.
            carrier.transfer(target.voice_leg_uuid, service.agent_call_script(target.user_id, att))
        except Exception as exc:  # noqa: BLE001
            logger.warning("call controls: transfer to %s failed: %s", target.user_id, exc)
            target.current_lead_id = None
            target.status = "AVAILABLE"
            db.commit()
            raise ControlError(f"Couldn't reach {_name(target_user)}'s line — the call is still yours", 502)

    now = _now()
    me = qs._get_or_create_agent(db, tenant_id, str(user_id))
    my_leg = me.voice_leg_uuid
    att.transferred_from_user_id = me.user_id
    att.transferred_at = now
    att.transferred_to = None
    att.agent_user_id = target.user_id
    lead.assigned_agent_id = target.user_id
    lead.accepted_at = now
    if str(me.current_lead_id) == str(lead.id):
        me.current_lead_id = None
    if me.status == "ON_CALL":
        me.status = "AVAILABLE"
    db.add(SmsAgentAction(tenant_id=tenant_id, user_id=target.user_id, sms_lead_id=lead.id, action="KEEP"))
    db.commit()
    _park(my_leg, me.user_id)
    inbound.set_owner(db, tenant_id, att.phone_number, target.user_id)   # their callbacks go to the new agent
    db.commit()

    me_user = db.query(User).filter(User.id == user_id).first()
    card = service.lead_card(db, lead, att)
    card["card_in"] = 0
    card["transferred_by"] = _name(me_user)
    return {"ok": True, "to": _name(target_user)}, [
        _evt("user", target.user_id, "voice:connected", card),
        _evt("agent", target.user_id, "sms:lead_accepted", card),
        _evt("user", user_id, "voice:ended", {"attempt_id": str(att.id), "reason": "transferred",
                                             "to": _name(target_user)}),
        _evt("agent", user_id, "sms:queue_updated", {"reason": "transferred"}),
        _evt("tenant", tenant_id, "sms:queue_updated", {"reason": "transferred"}),
        _evt("tenant", tenant_id, "voice:dialer_updated", {"reason": "transferred"}),
    ]


def transfer_external(db: Session, tenant_id, user_id, number_raw: str) -> tuple[dict, list[dict]]:
    from app.voice_dialer import monitor, service

    tenant_id = str(tenant_id)
    to = replies.normalize_phone(number_raw)
    if not to:
        raise ControlError("Enter a valid US phone number")
    att = _check(db, tenant_id, user_id)
    if replies.last10(to) == replies.last10(att.phone_number):
        db.rollback()
        raise ControlError("That's the client's own number")
    caller_id = att.from_number or next(iter(carrier.numbers()), None)
    script = [
        {"action": "talk", "text": "Please hold while we transfer your call.", "language": "en-US"},
        {"action": "connect", "from": caller_id, "timeout": TRANSFER_RING_SECONDS,
         "endpoint": [{"type": "phone", "number": to}]},
    ]
    if not _sim(att):
        try:
            carrier.transfer(att.call_uuid, script)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.warning("call controls: transfer out to %s failed: %s", to, exc)
            raise ControlError("The phone company didn't accept the transfer — the call is still yours", 502)

    now = _now()
    att.on_hold_at = None
    att.transferred_from_user_id = att.agent_user_id
    att.transferred_to = to
    att.transferred_at = now
    att.status = "COMPLETED"    # the client left our room: the call is over for us
    att.ended_at = now
    if att.connected_at:
        att.duration_seconds = int((now - att.connected_at).total_seconds())
    events = monitor.end_for_attempts(db, [att.id])
    me = qs._get_or_create_agent(db, tenant_id, str(user_id))
    my_leg = me.voice_leg_uuid
    db.commit()
    _park(my_leg, me.user_id)   # the room empties and its recording lands
    return {"ok": True, "to": to}, events + [
        _evt("user", user_id, "voice:ended", {"attempt_id": str(att.id), "reason": "transferred_out", "to": to}),
        _evt("tenant", tenant_id, "voice:dialer_updated", {"reason": "transferred_out"}),
    ]
