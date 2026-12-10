"""Cold calling — one call's life once the carrier reports on it.

  answered (our answer URL, leg=cold)
    free agent        -> straight to them (rule 5); the lead pops on their screen
    nobody free       -> the hold message at once (rule 6, "press 9 to opt out")
                         then hold music; the queue limit is enforced right
                         away (rule 9: other ringing lines are hung up)
    queue already full -> short sorry + opt-out, we call them back (counted as
                         abandoned — the race rule 9 exists to prevent)
  voicemail verdict  -> hang up, next dial of the set (rule 2/3); if it had been
                         put through to an agent already, the agent is freed
  no answer          -> next dial of the set, or tomorrow after the last
  busy / rejected    -> today's attempt ends: tomorrow, another hour
  hung up while waiting   -> abandoned, called back first
  5 min on hold (rule 7)  -> a recording offers a call-back time on the keypad
                             (1 within the hour, 2 later today, 3 tomorrow
                             morning, 4 tomorrow afternoon); pressing one is their
                             authorization to call back (time + choice saved)

Callbacks (rules 11-12): a person we cold-called who rings US back is an
inbound call carrying cold_lead_id. While they wait the dialer starts nothing
(rule 11), they hear the rule-12 hold message, and the same 5-minute offer.

Waiting callers are ordinary HOLDING rows: inbound.serve_holding() gives them
the next free agent — texting-campaign callers first, then cold callbacks, then
dialer answers (rules 13-14, inbound.holding()).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.cold_dialer import engine, schedule
from app.core.config import settings
from app.models.cold_dialer import ColdLead, ColdList
from app.models.sms import SmsLead, SmsQueueAgent, VoiceCallAttempt
from app.sms_queue.services import queue_service as qs
from app.voice_dialer import carrier

logger = logging.getLogger(__name__)

HOLD_MESSAGE = (
    "Thank you for answering, this is Insurance Alliance Group. All of our agents are currently busy "
    "helping other customers. Please stay on the line and the next available agent will be right with you. "
    "To opt out of future calls, press 9."
)
HOLD_AGAIN = "Thank you for holding. The next available agent will be right with you. To opt out of future calls, press 9."
# Rule 12 — someone we called rings us back.
CALLBACK_HOLD_MESSAGE = (
    "Thank you for calling Insurance Alliance Group. All of our agents are currently busy helping "
    "other customers. Please stay on the line and the next available agent will be right with you."
)
CALLBACK_HOLD_AGAIN = "Thank you for holding. The next available agent will be right with you."
# Rule 7 — five minutes on hold.
AUTOMATION_MESSAGE = (
    "We are sorry for the wait. All of our agents are still helping other customers. "
    "Let us call you back at a time that works for you. "
    "Press 1 for a call back within the hour. Press 2 for later today. "
    "Press 3 for tomorrow morning. Press 4 for tomorrow afternoon. "
    "By pressing a number, you authorize Insurance Alliance Group to call you back at this number."
)
AUTOMATION_OPTOUT = " To opt out of future calls, press 9."
# att.error on a held answer that detection called voicemail (kept on hold anyway).
AMD_ON_HOLD = "voicemail detector said machine while on hold"
CHOICE_DONE = "Thank you. A licensed agent from Insurance Alliance Group will call you back {label}. Goodbye."
FULL_MESSAGE = (
    "Thank you for answering, this is Insurance Alliance Group. All of our agents are currently busy "
    "helping other customers. We will call you back shortly. To opt out of future calls, press 9."
)
TIMEOUT_MESSAGE = (
    "Thank you for waiting. All of our agents are still busy helping other customers. "
    "We will call you back as soon as an agent is free. Goodbye."
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _evt(to: str, id_, event: str, data: dict) -> dict:
    return {"to": to, "id": str(id_) if id_ else None, "event": event, "data": data}


def _cold(db: Session, att: VoiceCallAttempt) -> ColdLead | None:
    if not att.cold_lead_id:
        return None
    return db.query(ColdLead).filter(ColdLead.id == att.cold_lead_id).first()


def _changed(tenant_id, reason: str) -> dict:
    return _evt("tenant", tenant_id, "cold:updated", {"reason": reason})


# ---- scripts --------------------------------------------------------------------------

def hold_script(att: VoiceCallAttempt, first: bool) -> list[dict]:
    """Rule 6: the message within 2 seconds of the answer, then hold music;
    every clip asks the hold webhook again (press 9 / hold limit)."""
    from app.voice_dialer import inbound
    from app.voice_dialer.service import _url

    if att.direction == "inbound":     # rule 12: they called us back
        text = CALLBACK_HOLD_MESSAGE if first else CALLBACK_HOLD_AGAIN
    else:
        text = HOLD_MESSAGE if first else HOLD_AGAIN
    return [
        {"action": "talk", "text": text, "language": "en-US", "bargeIn": True},
        {"action": "stream", "streamUrl": [inbound._music_url()], "bargeIn": True, "loop": 1},
        {"action": "input", "type": ["dtmf"], "dtmf": {"maxDigits": 1, "timeOut": 1},
         "eventUrl": [_url("hold", a=att.id)], "eventMethod": "POST"},
    ]


def automation_script(att: VoiceCallAttempt, again: bool = False) -> list[dict]:
    """Rule 7: the recording + the keypad call-back offer."""
    from app.voice_dialer.service import _url

    text = AUTOMATION_MESSAGE + (AUTOMATION_OPTOUT if att.direction != "inbound" else "")
    if again:
        text = "Sorry, we did not get that. " + text
    return [
        {"action": "talk", "text": text, "language": "en-US", "bargeIn": True},
        {"action": "input", "type": ["dtmf"], "dtmf": {"maxDigits": 1, "timeOut": 8},
         "eventUrl": [_url("cold-callback", a=att.id, n=1 if again else 0)], "eventMethod": "POST"},
    ]


def full_script(att: VoiceCallAttempt) -> list[dict]:
    from app.voice_dialer.service import _url

    return [
        {"action": "talk", "text": FULL_MESSAGE, "bargeIn": True, "language": "en-US"},
        {"action": "input", "type": ["dtmf"], "dtmf": {"maxDigits": 1, "timeOut": 6},
         "eventUrl": [_url("optout", a=att.id)], "eventMethod": "POST"},
    ]


# ---- the agent-side lead -----------------------------------------------------------------

def _sms_lead(db: Session, att: VoiceCallAttempt, cold: ColdLead) -> SmsLead:
    lead = sms_lead_for(db, cold)
    att.sms_lead_id = lead.id
    return lead


def sms_lead_for(db: Session, cold: ColdLead) -> SmsLead:
    """The lead card the agent works (Mark… results, notes, recording). Made
    the first time this person answers; source COLD, status COLD while not
    with an agent — so the SMS pool and the YES dialer never pick it up."""
    lead = db.query(SmsLead).filter(SmsLead.id == cold.sms_lead_id).first() if cold.sms_lead_id else None
    if lead is None:
        lst = db.query(ColdList.name).filter(ColdList.id == cold.list_id).first()
        details = dict(cold.details or {})
        fields = list(details.get("fields") or [])
        if lst:
            fields.insert(0, ["Cold call list", lst[0]])
        details["fields"] = fields
        name = f"{cold.first_name or ''} {cold.last_name or ''}".strip()
        lead = SmsLead(
            tenant_id=cold.tenant_id, phone_number=cold.phone_number, customer_name=name or "Unknown",
            source="COLD", priority="HOT", status="COLD", details=details, message_count=0,
        )
        db.add(lead)
        db.flush()
        cold.sms_lead_id = lead.id
    return lead


def find_for_phone(db: Session, tenant_id, phone: str) -> ColdLead | None:
    """The cold lead behind a caller's number: someone we already dialed."""
    from app.voice_dialer import replies

    return (
        db.query(ColdLead)
        .filter(ColdLead.tenant_id == tenant_id, ColdLead.total_dials > 0,
                ColdLead.status != "REMOVED",
                func.right(func.regexp_replace(ColdLead.phone_number, r"\D", "", "g"), 10) == replies.last10(phone))
        .order_by(ColdLead.last_dial_at.desc().nullslast())
        .first()
    )


def want_callback(cold: ColdLead | None, att: VoiceCallAttempt, when: datetime,
                  choice: str | None = None) -> None:
    """They wanted us and didn't reach anyone: call them back first, at `when`."""
    if cold is None:
        return
    ok = {"READY", "CALLBACK", "RECYCLED"} | ({"DIALING"} if att.direction != "inbound" else set())
    if cold.status not in ok:
        return
    cold.status = "CALLBACK"
    cold.next_dial_at = when
    if choice:
        cold.callback_choice = choice
        cold.callback_consent_at = _now()


# ---- answered -------------------------------------------------------------------------

def on_answer(db: Session, att: VoiceCallAttempt, leg: str, waited: bool = False) -> tuple[list[dict], list[dict]]:
    """Our answer URL: a pickup. The first time, the call waits up to
    schedule.ANSWER_WAIT_SECONDS in silence for the voicemail detector (Stan,
    2026-12-06): "voicemail" hangs up (on_event), "person" puts them through at
    once (on_event), and this URL is asked again when the wait is over
    (waited=True) -> put through whatever the detector has said."""
    from app.voice_dialer import service

    att.call_uuid = att.call_uuid or leg
    gate = settings.VOICE_HUMAN_GATE
    if att.status in engine.IN_FLIGHT and att.amd != "human" and (gate or not waited):
        now = _now()
        att.answered_at = att.answered_at or now
        wait = schedule.HUMAN_GATE_SECONDS if gate else schedule.ANSWER_WAIT_SECONDS
        left = wait - (now - att.answered_at).total_seconds()
        if left > 0.3:
            att.amd = att.amd or "waiting"
            db.commit()
            return [{"action": "pause", "length": max(1, round(left))},
                    {"action": "redirect", "url": service._url("answer", leg="cold", a=att.id, w=1)}], []
        if gate:
            return _not_confirmed(db, att)
    return _put_through(db, att, reply=True)


def _not_confirmed(db: Session, att: VoiceCallAttempt) -> tuple[list[dict], list[dict]]:
    """The gate's time is up and the detector never said "person" (silence,
    noise, no verdict): dropped as voicemail, never given to an agent. Locked,
    so a "person" verdict landing right now wins instead."""
    db.flush()
    db.refresh(att, with_for_update=True)
    if att.amd == "human" or att.status not in engine.IN_FLIGHT:
        return _put_through(db, att, reply=True)
    att.amd = "unknown"
    att.error = "no person confirmed"
    return [], _voicemail(db, att)


def _put_through(db: Session, att: VoiceCallAttempt, reply: bool) -> tuple[list[dict], list[dict]]:
    """Give an answered call to a free agent, else the hold queue (rules 5-8).
    reply=True: inside the call's answer webhook (the script is the reply);
    False: on a detector event (the call is moved with a transfer). The row is
    locked, so the 2 s timer and a "person" verdict can't both put it through."""
    from app.voice_dialer import inbound, service

    db.flush()                                  # keep what the caller just set (amd, call_uuid)
    db.refresh(att, with_for_update=True)
    if att.status == "CONNECTED":
        db.commit()
        return (service.room_only_script(att) if reply else []), []
    if att.status in ("HOLDING", "BRIDGING"):
        db.commit()
        return (hold_script(att, first=False) if reply else []), []
    if att.status not in engine.IN_FLIGHT:
        db.commit()
        return ([{"action": "talk", "text": "Goodbye."}] if reply else []), []
    cold = _cold(db, att)
    if cold is None or cold.status != "DIALING":
        att.status = "CANCELLED"
        att.ended_at = _now()
        db.commit()
        if not reply:
            carrier.hangup(att.call_uuid)
        return ([{"action": "talk", "text": "Goodbye."}] if reply else []), []
    now = _now()
    tenant_id = str(att.tenant_id)
    att.answered_at = att.answered_at or now
    att.human_at = att.human_at or now          # until detection says voicemail
    if att.amd == "waiting":
        att.amd = None                          # put through on the 2 s timer, no verdict yet
    lead = _sms_lead(db, att, cold)
    db.flush()

    def send(script: list[dict]) -> list[dict]:
        if reply:
            return script
        try:
            carrier.transfer(att.call_uuid, script)
        except Exception as exc:  # the call may be gone — its "completed" event closes it
            logger.info("cold dialer: put through by transfer failed: %s", exc)
        return []

    # Rule 5: a free agent -> put through now.
    agent = service._claim_agent(db, tenant_id, lead, mode="cold",   # only agents who chose Cold calls
                                 allowed=engine.allowed_agents(db, att.cold_lead_id),   # and this list's agents
                                 prefer_user_id=inbound.owner_for(db, tenant_id, att.phone_number))
    if agent is not None:
        att.cold_waited = False
        script: list[dict] | None = [] if reply else None
        events = inbound.connect(db, att, lead, agent, script)   # calls on_connected(); transfers when script is None
        if att.status != "CONNECTED":                             # the bridge failed
            lead.status = "COLD"
            events += after_miss(db, att, "FAILED")
            db.commit()
        return (script or []), events + [_changed(tenant_id, "connected")]

    waiting, _inbound = engine.waiting_counts(db, tenant_id)
    if waiting >= schedule.QUEUE_LIMIT:
        # Two already waiting (rule 8) — a third must never wait. Abandoned.
        att.status = "ABANDONED"
        att.cold_waited = True
        att.error = "queue full"
        cold.status = "CALLBACK"
        cold.next_dial_at = now + timedelta(minutes=2)
        db.commit()
        return send(full_script(att)), [_changed(tenant_id, "abandoned")]

    # Rule 6: hold message + music, wait for the next free agent.
    att.status = "HOLDING"
    att.cold_waited = True
    att.hold_for_user_id = None
    lead.status = "COLD"
    db.commit()
    events = enforce_queue_limit(db, tenant_id, waiting + 1)   # rules 9-10, right now
    return send(hold_script(att, first=True)), events + [_changed(tenant_id, "waiting")]


def in_drop_window(att: VoiceCallAttempt, now: datetime) -> bool:
    """A "voicemail" verdict still hangs up a call already put through (to an agent
    or the hold queue) until VOICEMAIL_DROP_SECONDS after pickup; the agent's card
    stays hidden till then (service.card_wait). Later the agent decides."""
    start = att.answered_at or att.connected_at
    return start is None or (now - start).total_seconds() < schedule.VOICEMAIL_DROP_SECONDS


def on_connected(db: Session, att: VoiceCallAttempt) -> None:
    """A person is with an agent: the dialing plan for them is over."""
    cold = _cold(db, att)
    if cold is None:
        return
    if att.error == AMD_ON_HOLD:
        att.error = None            # an agent took it: detection was wrong
    cold.status = "REACHED"
    cold.reached_at = cold.reached_at or _now()
    cold.next_dial_at = None
    cold.last_result = "REACHED"
    db.commit()


def enforce_queue_limit(db: Session, tenant_id, waiting: int) -> list[dict]:
    """Rule 9 — ringing lines count toward the 2-call limit: hang up the newest
    ringing cold calls beyond what the queue allows (1 waiting -> 1 may ring;
    2 waiting -> none). Those dials don't count against the lead's set."""
    allowed = schedule.ringing_allowed(waiting)
    if allowed is None:
        return []
    ringing = [a for a in engine.cold_in_flight(db, tenant_id) if a.status in ("DIALING", "RINGING")]
    extra = ringing[allowed:] if allowed < len(ringing) else []
    if not extra:
        return []
    now = _now()
    for att in extra:
        att.status = "CANCELLED"
        att.error = "queue limit — hung up before anyone answered"
        att.ended_at = now
        cold = _cold(db, att)
        if cold is not None and cold.status == "DIALING":
            if cold.last_result == "CALLBACK":
                cold.status = "CALLBACK"
            else:
                cold.set_dials = max(0, (cold.set_dials or 1) - 1)   # give the dial back
                if cold.set_dials == 0:      # the set never really started: today is still theirs
                    cold.set_date = cold.set_hour = cold.set_from = None
                cold.status = "READY"
            cold.next_dial_at = now + timedelta(seconds=schedule.REDIAL_GAP_SECONDS)
    db.commit()
    for att in extra:
        if att.call_uuid:
            carrier.hangup(att.call_uuid)
    return [_changed(tenant_id, "queue_limit")]


# ---- carrier events ----------------------------------------------------------------------

def on_event(db: Session, att: VoiceCallAttempt, payload: dict) -> list[dict]:
    from app.voice_dialer import monitor, service

    status = str(payload.get("status") or "").lower()
    leg = payload.get("uuid") or payload.get("call_uuid")
    if leg and not att.call_uuid:
        att.call_uuid = leg
    now = _now()
    tenant_id = str(att.tenant_id)

    if status == "started":
        db.commit()
        return []
    if status == "unknown":
        # The detector couldn't tell (silence / noise). Gate on: only a confirmed
        # person reaches an agent, so it's dropped like a voicemail.
        if settings.VOICE_HUMAN_GATE:
            if att.status in engine.IN_FLIGHT:
                att.amd = "unknown"
                att.error = "no person confirmed"
                return _voicemail(db, att)
            db.commit()
            return []
        status = "human"
    if status == "human":
        db.flush()
        db.refresh(att, with_for_update=True)   # vs the gate's timer (_not_confirmed)
        waiting = att.amd == "waiting"
        att.amd = "human"
        if waiting and att.status in engine.IN_FLIGHT:
            return _put_through(db, att, reply=False)[1]   # a person: no need to wait the full 2 s
        db.commit()
        return []
    if status == "ringing":
        if att.status == "DIALING":
            att.status = "RINGING"
        db.commit()
        return []
    if status == "answered":
        if att.status in ("DIALING", "RINGING"):
            att.status = "ANSWERED"
            att.answered_at = att.answered_at or now
        db.commit()
        return []
    if status == "machine":
        att.amd = "machine"
        return _voicemail(db, att)

    final = service.END_STATUS.get(status)
    if final is None:
        db.commit()
        return []
    duration = payload.get("duration")
    try:
        att.duration_seconds = int(duration) if duration not in (None, "") else att.duration_seconds
    except (TypeError, ValueError):
        pass
    att.ended_at = att.ended_at or now
    if att.status in ("HOLDING", "BRIDGING") and att.error == AMD_ON_HOLD and att.direction == "outbound":
        # Detection said voicemail while it waited, and it hung up on its own:
        # a machine after all — the normal plan, not an abandoned person.
        att.status = "MACHINE"
        att.human_at = None
        att.cold_waited = None
        events = after_miss(db, att, "MACHINE")
        db.commit()
        return events + [_changed(tenant_id, "voicemail")]
    if att.status in ("HOLDING", "BRIDGING"):
        # Hung up while waiting for an agent (an answer of ours: abandoned; a
        # caller: missed). Either way they wanted us — call back first.
        att.status = "MISSED" if att.direction == "inbound" else "ABANDONED"
        att.error = "hung up while waiting"
        want_callback(_cold(db, att), att, now + timedelta(minutes=2))
        db.commit()
        return [_changed(tenant_id, "abandoned")]
    if att.status == "AUTOMATION":
        att.status = call_status_closed(att)  # hung up during the offer: already set to call back
        db.commit()
        return [_changed(tenant_id, "abandoned")]
    if att.status == "CONNECTED":
        att.status = "COMPLETED"
        events = monitor.end_for_attempts(db, [att.id])
        db.commit()
        service._return_agent_line(db, att)
        return events + [_evt("user", att.agent_user_id, "voice:ended",
                              {"attempt_id": str(att.id), "sms_lead_id": str(att.sms_lead_id)})]
    if att.status in engine.IN_FLIGHT:
        att.status = final
        events = after_miss(db, att, final)
        db.commit()
        return events
    db.commit()
    return []


def _voicemail(db: Session, att: VoiceCallAttempt) -> list[dict]:
    """Rule 2 — voicemail: hang up at once and move on."""
    from app.voice_dialer import service

    now = _now()
    tenant_id = str(att.tenant_id)
    events: list[dict] = []
    freed = False
    if att.status == "CONNECTED":
        if not in_drop_window(att, now):
            # The agent is already talking to them (card showing). Detection often
            # calls a person a machine — never cut it; the agent marks Voicemail.
            db.commit()
            return []
        events += _free_agent(db, att)         # put through on pickup, card still hidden
        freed = True
    elif att.status in ("HOLDING", "BRIDGING") and not in_drop_window(att, now):
        # Maybe a person on hold, maybe a machine: keep them waiting for an agent.
        # Noted, so if it hangs up while waiting it counts as voicemail, not as an
        # abandoned person to call back first.
        att.error = AMD_ON_HOLD
        db.commit()
        return []
    elif att.status not in engine.IN_FLIGHT + ("HOLDING", "BRIDGING"):
        db.commit()
        return []  # a long call: the agent decides (they can mark Voicemail)
    att.status = "MACHINE"
    att.human_at = None
    att.cold_waited = None
    att.answered_at = att.answered_at or now
    att.ended_at = now
    events += after_miss(db, att, "MACHINE")
    db.commit()
    if freed and att.agent_user_id:
        service._return_agent_line(db, att)   # agent out first, so they stop hearing the greeting
    carrier.hangup(att.call_uuid)
    return events + [_changed(tenant_id, "voicemail")]


def _free_agent(db: Session, att: VoiceCallAttempt) -> list[dict]:
    agent_id = att.agent_user_id
    lead = db.query(SmsLead).filter(SmsLead.id == att.sms_lead_id).first() if att.sms_lead_id else None
    if lead is not None and lead.status == "IN_PROGRESS":
        lead.status = "COLD"
        lead.assigned_agent_id = None
        lead.accepted_at = None
    cold = _cold(db, att)
    if cold is not None and cold.status == "REACHED":
        cold.status = "DIALING"     # after_miss carries on with the set
        cold.reached_at = None
    if not agent_id:
        return []
    agent = qs._get_or_create_agent(db, str(att.tenant_id), str(agent_id))
    if lead is not None and str(agent.current_lead_id) == str(lead.id):
        agent.current_lead_id = None
    if agent.status == "ON_CALL":
        agent.status = "AVAILABLE"
    return [
        _evt("user", agent_id, "voice:ended", {"attempt_id": str(att.id), "reason": "voicemail"}),
        _evt("agent", agent_id, "sms:queue_updated", {"reason": "voicemail_dropped"}),
    ]


def after_miss(db: Session, att: VoiceCallAttempt, result: str) -> list[dict]:
    """The call reached nobody: next dial of the set / tomorrow / recycle."""
    cold = _cold(db, att)
    if cold is None or att.direction == "inbound":
        return []  # a callback from them isn't one of our dials
    engine.missed(cold, result, _now(), engine.dials_for(db, att.tenant_id))
    return [_changed(att.tenant_id, "missed")]


# ---- waiting ---------------------------------------------------------------------------

def on_hold_input(db: Session, att: VoiceCallAttempt, digits: str | None) -> tuple[list[dict], list[dict]]:
    """Every hold clip ends here: pressed 9 / hold limit / next clip."""
    from app.voice_dialer import service

    if att.status != "HOLDING":
        if att.status == "CONNECTED":
            return service.room_only_script(att), []
        return [{"action": "talk", "text": "Goodbye."}], []
    if (digits or "").strip() == "9":
        return opt_out(db, att), [_changed(att.tenant_id, "opted_out")]
    held = (_now() - (att.answered_at or att.created_at)).total_seconds()
    if held >= schedule.HOLD_LIMIT_SECONDS:
        events = hold_timed_out(db, att, transfer=False)
        if events:
            return automation_script(att), events
        return [{"action": "talk", "text": TIMEOUT_MESSAGE, "language": "en-US"}], []
    return hold_script(att, first=False), []


def hold_timed_out(db: Session, att: VoiceCallAttempt, transfer: bool) -> list[dict]:
    """Rule 7 — 5 minutes on hold: out of the queue (the dialer may carry on),
    counted as abandoned / missed, and the recording with the keypad call-back
    offer plays (automation_script). They are called back first either way;
    a key press sets the time and records their authorization."""
    n = (
        db.query(VoiceCallAttempt)
        .filter(VoiceCallAttempt.id == att.id, VoiceCallAttempt.status == "HOLDING")
        .update({"status": "AUTOMATION", "error": "hold limit (5 min) — call-back offer", "ended_at": _now()},
                synchronize_session=False)
    )
    db.commit()
    if n != 1:
        return []
    db.refresh(att)
    want_callback(_cold(db, att), att, _now() + timedelta(minutes=2))
    db.commit()
    if transfer:
        try:
            carrier.transfer(att.call_uuid, automation_script(att))
        except Exception as exc:
            logger.info("cold: call-back offer: %s", exc)
            carrier.hangup(att.call_uuid)
    return [_changed(att.tenant_id, "hold_timeout")]


def on_callback_choice(db: Session, att: VoiceCallAttempt, digits: str | None, retry: bool) -> list[dict]:
    """The keypad answer to the rule-7 offer."""
    d = (digits or "").strip()[:1]
    if d == "9" and att.direction != "inbound":
        return opt_out(db, att)
    picked = schedule.CALLBACK_CHOICES.get(d)
    if picked is None:
        if not retry:
            return automation_script(att, again=True)
        return [{"action": "talk", "text": TIMEOUT_MESSAGE, "language": "en-US"}]
    code, label = picked
    cold = _cold(db, att)
    if cold is not None:
        when = schedule.callback_time(code, _now(), cold.state)
        if cold.status in ("CALLBACK", "READY", "RECYCLED"):
            cold.status = "CALLBACK"
            cold.next_dial_at = when
        cold.callback_choice = code
        cold.callback_consent_at = _now()
    att.error = f"hold limit — picked call-back: {label} (authorized)"
    if att.status == "AUTOMATION":
        att.status = call_status_closed(att)
    db.commit()
    return [{"action": "talk", "text": CHOICE_DONE.format(label=label), "language": "en-US"}]


def call_status_closed(att: VoiceCallAttempt) -> str:
    """What an AUTOMATION row becomes once the offer is over."""
    return "MISSED" if att.direction == "inbound" else "ABANDONED"


def opt_out(db: Session, att: VoiceCallAttempt) -> list[dict]:
    """Pressed 9: Do-Not-Call, never dialed again."""
    qs.add_to_dnc(db, str(att.tenant_id), att.phone_number, "OPTED_OUT")
    if att.status in ("HOLDING", "BRIDGING"):
        att.status = "COMPLETED"
    elif att.status == "AUTOMATION":
        att.status = call_status_closed(att)
    att.error = "opted out (pressed 9)"
    att.ended_at = att.ended_at or _now()
    cold = _cold(db, att)
    if cold is not None:
        cold.status = "DNC"
        cold.next_dial_at = None
        cold.last_result = "OPTED_OUT"
    db.commit()
    return [{"action": "talk", "text": "You have been removed from our call list. Goodbye.", "language": "en-US"}]


# ---- agent marked Voicemail ------------------------------------------------------------------

def requeue_voicemail(db: Session, lead: SmsLead) -> bool:
    """The agent marked a cold call 'Voicemail' (detection let one through): the
    lead goes back to the dialing plan instead of being closed."""
    cold = db.query(ColdLead).filter(ColdLead.sms_lead_id == lead.id).first()
    if cold is None or cold.status != "REACHED":
        return False
    lead.status = "COLD"
    lead.assigned_agent_id = None
    lead.accepted_at = None
    cold.status = "DIALING"
    cold.reached_at = None
    engine.missed(cold, "MACHINE", _now(), engine.dials_for(db, cold.tenant_id))
    return True
