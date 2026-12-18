"""Cold calling — the engine: how many lines, which leads, place the calls.

tick() runs every few seconds (the YES dialer's heartbeat calls it right after
its own work, so YES-replies always get agents first — rule 16):

  1. Housekeeping — calls whose final carrier event never came are closed.
  2. Queue check (rules 8-11) — count people waiting for an agent. Ringing
     cold lines beyond what the queue allows are hung up (rule 9).
  3. Lines (rule 1) — agents taking calls x lines-per-agent (eased off near
     3% abandoned), at most 5; 1 while one person waits; 0 at two.
  4. Leads — a set in progress first (rule 3: 3 dials in a row), then people
     who answered but never reached an agent, then new sets: one per lead per
     day (rule 4), in an hour of their day not tried before (rule 19), only
     9 am - 8 pm their time (rule 17).
  5. Dial — same caller ID for the whole set; machine detection on (rule 2) as a hint
     for the agent only, every pickup goes straight through (Stan, 2026-12-18).

Number protection (spam-flag research, 2026-11-24): every caller ID has a daily cap
(warm-up: a new number starts at 20), rested numbers are skipped (NumberBook); a
rejected call ends the day's attempt; Florida / Oklahoma leads get at most 3 dials in
any 24 hours; a list dials only within 31 days of its national DNC check.

What happens once a call is answered is in calls.py.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.cold_dialer import schedule
from app.compliance.sold import is_sold
from app.models.cold_dialer import ColdDialerSettings, ColdLead, ColdList
from app.models.sms import SmsLead, SmsQueueAgent, VoiceCallAttempt
from app.sms_queue.services import queue_service as qs
from app.voice_dialer import carrier, replies

logger = logging.getLogger(__name__)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

IN_FLIGHT = ("DIALING", "RINGING", "ANSWERED")
WAITING = ("HOLDING", "BRIDGING")
ABANDONED = ("ABANDONED", "AUTOMATION")   # a person answered and never reached an agent
LOST_EVENT_SECONDS = 60
ANSWER_STUCK_SECONDS = 30
# A held caller is "connecting" (BRIDGING) for a moment only. Still so after this long =
# stuck (e.g. the server restarted mid hand-off): it counts as waiting, and two of them
# stopped ALL dialing for good (rule 8). Closed by housekeeping.
BRIDGING_STUCK_SECONDS = 15 * 60
CANDIDATES = 200
STATS_DAYS = 30
ET = ZoneInfo("America/New_York")      # "today" for number caps and the DNC check


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _evt(to: str, id_, event: str, data: dict) -> dict:
    return {"to": to, "id": str(id_) if id_ else None, "event": event, "data": data}


# ---- settings --------------------------------------------------------------------------

def get_settings(db: Session, tenant_id) -> ColdDialerSettings:
    s = db.query(ColdDialerSettings).filter(ColdDialerSettings.tenant_id == tenant_id).first()
    if s is None:
        s = ColdDialerSettings(tenant_id=tenant_id)
        db.add(s)
        db.flush()
    return s


def settings_dict(s: ColdDialerSettings) -> dict:
    return {
        "enabled": bool(s.enabled),
        "lines_per_agent": float(s.lines_per_agent or 2.0),
        "max_lines": int(s.max_lines or schedule.DEFAULT_MAX_LINES),
        "auto_adjust": bool(s.auto_adjust),
        "ring_seconds": int(s.ring_seconds or 25),
        "dials_per_day": schedule.dials_per_day(s.dials_per_day),
        "number_daily_cap": int(s.number_daily_cap or schedule.NUMBER_CAP_DEFAULT),
        "warmup": bool(s.warmup if s.warmup is not None else True),
        "predial_after_min": int(s.predial_after_min or schedule.PREDIAL_AFTER_MIN),
        "long_call_min": int(s.long_call_min or schedule.LONG_CALL_MIN),
        "problem_predial_min": int(s.problem_predial_min or schedule.PROBLEM_PREDIAL_MIN),
        "long_call_alert_min": int(s.long_call_alert_min or schedule.LONG_CALL_ALERT_MIN),
    }


def update_settings(db: Session, tenant_id, data: dict) -> dict:
    s = get_settings(db, tenant_id)
    if "enabled" in data:
        s.enabled = bool(data["enabled"])
    if "auto_adjust" in data:
        s.auto_adjust = bool(data["auto_adjust"])
    if "warmup" in data:
        s.warmup = bool(data["warmup"])
    if "dials_per_day" in data:
        try:
            if int(data["dials_per_day"]) in schedule.DIALS_PER_DAY_CHOICES:
                s.dials_per_day = int(data["dials_per_day"])
        except (TypeError, ValueError):
            pass

    new: dict = {}

    def clamp(v, lo, hi, cast):
        try:
            return max(lo, min(hi, cast(v)))
        except (TypeError, ValueError):
            return None

    for key, lo, hi, cast in (("lines_per_agent", 1.0, 5.0, float),
                              ("max_lines", 1, schedule.MAX_LINES, int),
                              ("ring_seconds", 15, 45, int),
                              ("number_daily_cap", schedule.NUMBER_CAP_MIN, schedule.NUMBER_CAP_MAX, int),
                              ("predial_after_min", 1, 60, int), ("long_call_min", 1, 60, int),
                              ("problem_predial_min", 1, 90, int), ("long_call_alert_min", 1, 120, int)):
        if key in data:
            v = clamp(data[key], lo, hi, cast)
            if v is not None:
                new[key] = v
    t = {**settings_dict(s), **new}
    if not (t["predial_after_min"] < t["long_call_min"]):
        raise ValueError("\"Start next call at\" must be before \"Stop dialing after\".")
    for key, v in new.items():
        setattr(s, key, v)
    db.commit()
    return settings_dict(s)


def dials_for(db: Session, tenant_id) -> int:
    return schedule.dials_per_day(get_settings(db, tenant_id).dials_per_day)


def today_et(now: datetime | None = None) -> date:
    return (now or _now()).astimezone(ET).date()


def _day_start(now: datetime) -> datetime:
    local = now.astimezone(ET)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def rested(s: ColdDialerSettings, now: datetime) -> dict[str, datetime]:
    out = {}
    for n, until in (s.rested_numbers or {}).items():
        try:
            t = datetime.fromisoformat(until)
        except (TypeError, ValueError):
            continue
        if t > now:
            out[n] = t
    return out


def rest_number(db: Session, tenant_id, number: str, days: int) -> dict:
    """Rest a caller ID (not used for cold calls) for `days` days; 0 = use it again."""
    from app.voice_dialer import service as vs

    n = replies.normalize_phone(number)
    if not n or n not in vs.fleet_numbers():
        raise LookupError("Not one of our numbers")
    s = get_settings(db, tenant_id)
    now = _now()
    book = {k: v.isoformat() for k, v in rested(s, now).items()}
    days = max(0, min(30, int(days or 0)))
    if days:
        book[n] = (now + timedelta(days=days)).isoformat()
    else:
        book.pop(n, None)
    s.rested_numbers = book
    db.commit()
    return {"number": n, "rested_until": book.get(n)}


class NumberBook:
    """Our caller IDs right now: calls each made today (every dialer, outbound), its
    cap for today (warm-up for new numbers), which ones are resting and when each
    last dialed (the rotation, see pick)."""

    def __init__(self, db: Session, s: ColdDialerSettings, now: datetime, fleet: list[str] | None = None):
        from app.voice_dialer import service as vs

        self.fleet = vs.fleet_numbers() if fleet is None else fleet
        self.rested = rested(s, now)
        day0 = _day_start(now)
        self.used: dict[str, int] = {}
        self.first: dict[str, datetime] = {}
        self.last: dict[str, datetime] = {}
        if self.fleet:
            for n, today, first, last in (
                db.query(VoiceCallAttempt.from_number,
                         func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.created_at >= day0),
                         func.min(VoiceCallAttempt.created_at), func.max(VoiceCallAttempt.created_at))
                .filter(VoiceCallAttempt.from_number.in_(self.fleet), VoiceCallAttempt.direction == "outbound",
                        VoiceCallAttempt.status != "CANCELLED")
                .group_by(VoiceCallAttempt.from_number)
                .all()
            ):
                self.used[n] = int(today or 0)
                if first:
                    self.first[n] = first
                if last:
                    self.last[n] = last
        self._cap_setting = int(s.number_daily_cap or schedule.NUMBER_CAP_DEFAULT)
        self._warmup = bool(s.warmup if s.warmup is not None else True)
        self._day0 = day0

    def days_active(self, n: str) -> int:
        first = self.first.get(n)
        return max(0, (self._day0 - first).days + 1) if first and first < self._day0 else 0

    def cap(self, n: str) -> int:
        return schedule.number_cap(self._cap_setting, self.days_active(n), self._warmup)

    def ok(self, n: str) -> bool:
        return n not in self.rested and self.used.get(n, 0) < self.cap(n)

    def use(self, n: str) -> None:
        self.used[n] = self.used.get(n, 0) + 1
        newest = max(self.last.values(), default=_EPOCH)   # always the latest, even within one tick
        self.last[n] = max(_now(), newest + timedelta(microseconds=1))

    def pick(self, state: str | None = None, avoid: str | None = None) -> str | None:
        """Rotation (Stan, 2026-12-15): the number that has rested longest — never
        dialed first, then the oldest last dial (any dialer) — so our numbers take
        turns 1, 2, 3 … last, 1 … and none dials back to back. Only numbers under
        today's cap and not resting; from the client's state when we have one there
        (a Texas lead sees a Texas area code), else any. Only a NEW person gets a
        pick — someone we called before keeps their number (caller_id_for)."""
        from app.core.area_codes import state_of_number

        if not self.fleet:
            return "+15550000000" if carrier.simulating() else None
        usable = [n for n in self.fleet if self.ok(n)]
        if not usable:
            return None
        pool = [n for n in usable if state and state_of_number(n) == state.upper()] or usable
        pool = [n for n in pool if n != avoid] or pool
        return min(pool, key=lambda n: (self.last.get(n) or _EPOCH, n))


def enabled_tenants(db: Session) -> list[str]:
    return [str(r[0]) for r in db.query(ColdDialerSettings.tenant_id).filter(ColdDialerSettings.enabled.is_(True)).all()]


# ---- what's happening right now ---------------------------------------------------------

def cold_in_flight(db: Session, tenant_id) -> list[VoiceCallAttempt]:
    """Cold calls still ringing (or answered a moment ago), newest first."""
    return (
        db.query(VoiceCallAttempt)
        .filter(
            VoiceCallAttempt.tenant_id == tenant_id,
            VoiceCallAttempt.cold_lead_id.isnot(None),
            VoiceCallAttempt.direction == "outbound",
            VoiceCallAttempt.status.in_(IN_FLIGHT),
        )
        .order_by(VoiceCallAttempt.created_at.desc())
        .all()
    )


def waiting_counts(db: Session, tenant_id) -> tuple[int, int]:
    """(waiting for a COLD agent, of whom callers who rang US) — "the queue" of
    rules 8-11. Cold agents take our answered cold calls and callbacks from
    people we cold-called; a texting caller counts when no Auto dialer agent is
    taking calls (then cold agents take them — nobody is stranded) or when
    "Both calls" agents are on the line (they want the same agents, rule 16)."""
    from app.voice_dialer import inbound

    rows = (
        db.query(VoiceCallAttempt.direction, VoiceCallAttempt.cold_lead_id.isnot(None), func.count(VoiceCallAttempt.id))
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.status.in_(WAITING))
        .group_by(VoiceCallAttempt.direction, VoiceCallAttempt.cold_lead_id.isnot(None))
        .all()
    )
    # A texting caller / YES answer on hold wants the same agents (every dialer agent
    # takes YES calls, Stan 2026-12-09) -> cold dialing waits for them.
    texting = sum(n for d, is_cold, n in rows if not is_cold)
    cold_out = sum(n for d, is_cold, n in rows if is_cold and d == "outbound")
    cold_in = sum(n for d, is_cold, n in rows if is_cold and d == "inbound")
    return cold_out + cold_in + texting, cold_in + texting


def agents_taking_calls(db: Session, tenant_id) -> int:
    """Agents who chose "Cold calls" or "Both calls" in Lead Manager, line open — free or on a call.
    Lines are paced on these (predictive): a busy agent frees up soon, and the
    2-caller queue limit is the safety net."""
    from app.core.active_agents import active_user_clause
    from app.models.user import User

    return (
        db.query(func.count(SmsQueueAgent.id))
        .join(User, User.id == SmsQueueAgent.user_id)
        .filter(
            SmsQueueAgent.tenant_id == tenant_id,
            SmsQueueAgent.status.in_(("AVAILABLE", "ON_CALL")),
            SmsQueueAgent.voice_ready.is_(True),
            SmsQueueAgent.voice_mode.in_(("cold", "both")),   # chose "Cold calls" or "Both calls"
            SmsQueueAgent.voice_leg_uuid.isnot(None),
            func.lower(func.coalesce(User.role, "")).notin_(qs.ADMIN_ROLES),
            active_user_clause(),
        )
        .scalar()
        or 0
    )


def agent_capacity(db: Session, tenant_id, s: ColdDialerSettings | None = None,
                   now: datetime | None = None) -> dict:
    """Power Dialer agents by what they can take right now (Stan, 2026-11-26):
      free     — line open, not on a call, no lead to finish -> full lines
      predial  — on a call that is nearly over (schedule.predials) -> ONE line
      on_call  — every agent on a live call (predial ones included)
      wrapup   — hung up, still marking the disposition -> nothing until it's saved
    long_calls: agents on one call for long_call_alert_min+ (shown, never cut)."""
    from app.core.active_agents import active_user_clause
    from app.models.user import User

    s = s or get_settings(db, tenant_id)
    now = now or _now()
    rows = (
        db.query(SmsQueueAgent, User)
        .join(User, User.id == SmsQueueAgent.user_id)
        .filter(
            SmsQueueAgent.tenant_id == tenant_id,
            SmsQueueAgent.status.in_(("AVAILABLE", "ON_CALL")),
            SmsQueueAgent.voice_ready.is_(True),
            SmsQueueAgent.voice_mode.in_(("cold", "both")),
            SmsQueueAgent.voice_leg_uuid.isnot(None),
            func.lower(func.coalesce(User.role, "")).notin_(qs.ADMIN_ROLES),
            active_user_clause(),
        )
        .all()
    )
    live = {}
    if rows:
        for att in (db.query(VoiceCallAttempt)
                    .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.status == "CONNECTED",
                            VoiceCallAttempt.agent_user_id.in_([a.user_id for a, _ in rows]))
                    .all()):
            live[att.agent_user_id] = att
    t = settings_dict(s)
    out = {"total": len(rows), "free": 0, "predial": 0, "on_call": 0, "wrapup": 0, "long_calls": [],
           "agents": {}, "modes": {}}    # user id -> free | predial | busy | wrapup (per-list pacing)
    for agent, u in rows:
        call = live.get(agent.user_id)
        uid = str(agent.user_id)
        out["modes"][uid] = agent.voice_mode or "yes"
        if call is not None:
            out["on_call"] += 1
            out["agents"][uid] = "busy"
            talk = (now - (call.connected_at or call.answered_at or call.created_at)).total_seconds()
            if schedule.predials(talk, t["predial_after_min"], t["long_call_min"]):
                out["predial"] += 1
                out["agents"][uid] = "predial"
            if talk >= t["long_call_alert_min"] * 60:
                out["long_calls"].append({
                    "user_id": str(agent.user_id),
                    "name": f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email,
                    "minutes": int(talk // 60),
                })
        elif agent.current_lead_id or agent.status == "ON_CALL":
            out["wrapup"] += 1        # hung up, finishing the lead (disposition)
            out["agents"][uid] = "wrapup"
        else:
            out["free"] += 1
            out["agents"][uid] = "free"
    return out


def reserve_for_yes(db: Session, tenant_id, cap: dict) -> dict:
    """YES replies first (owner, 2026-12-08/09): while the Auto dialer has YES leads to
    dial or calls ringing, the Power Dialer agents it needs are not given cold lines
    (free or pre-dial). Before this a free agent got 1 YES call AND up to 3 cold lines
    in the same tick, a cold answer usually won the agent, and the YES replies piled up
    in "Waiting to call". Auto-dialer-only free agents cover the demand first, then
    "Both" agents, then Power-Dialer-only ones (the order service._MODE_RANK claims)."""
    both = [u for u, k in cap["agents"].items() if k in ("free", "predial")]
    if not both:
        return cap
    from app.voice_dialer import service as vs

    need = vs.yes_demand(db, tenant_id)
    if need <= 0:
        return cap
    need -= sum(1 for a in vs._ready_agents(db, tenant_id, "yes") if (a.voice_mode or "yes") == "yes")
    both.sort(key=lambda u: (cap["agents"][u] != "free", cap["modes"].get(u) != "both"))   # free, "both" first
    for u in both:
        if need <= 0:
            break
        cap[cap["agents"][u]] -= 1          # "free" or "predial" count
        cap["agents"][u] = "busy"
        need -= 1
    return cap


# ---- agents per list (Stan, 2026-11-30: Medicare agents -> Medicare lists, ACA -> ACA) ----

def list_agent_set(cl: ColdList | None) -> set[str] | None:
    """The agents who take this list's calls; None = every Power Dialer agent."""
    ids = getattr(cl, "agent_ids", None) if cl is not None else None
    return {str(x) for x in ids} if ids else None


def allowed_agents(db: Session, cold_lead_id) -> set[str] | None:
    """Agents allowed to take a call with this cold lead (None = anyone)."""
    if not cold_lead_id:
        return None
    cl = (db.query(ColdList).join(ColdLead, ColdLead.list_id == ColdList.id)
          .filter(ColdLead.id == cold_lead_id).first())
    return list_agent_set(cl)


class AgentBudget:
    """Lines each Power Dialer agent can still cover this tick (free = the
    lines-per-agent ratio, about to finish a call = 1). A lead is dialed only when an
    agent of ITS list has room, so a list whose agents are all busy waits."""

    def __init__(self, kinds: dict[str, str], ratio: float, restricted: list[set[str]]):
        self.left = {u: (ratio if k == "free" else 1.0 if k == "predial" else 0.0) for u, k in kinds.items()}
        # Agents named on fewer lists are spent last by "all agents" lists.
        self.named = {u: sum(1 for r in restricted if u in r) for u in kinds}

    def take(self, allowed: set[str] | None) -> bool:
        pool = [u for u, v in self.left.items() if v > 0 and (allowed is None or u in allowed)]
        if not pool:
            return False
        u = max(pool, key=lambda x: (self.left[x], -self.named[x]) if allowed is None else (self.left[x], 0))
        self.left[u] -= 1
        return True


def list_abandon(db: Session, tenant_id, list_ids: list | None = None, days: int = STATS_DAYS) -> dict:
    """{list_id: (answered by a person, abandoned)} over the last `days` days.
    Abandoned = a person answered and never reached an agent (hung up while
    waiting, or dropped because the queue was full)."""
    since = _now() - timedelta(days=days)
    q = (
        db.query(
            ColdLead.list_id,
            func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.human_at.isnot(None)),
            func.count(VoiceCallAttempt.id).filter(VoiceCallAttempt.status.in_(ABANDONED)),
        )
        .join(ColdLead, ColdLead.id == VoiceCallAttempt.cold_lead_id)
        .filter(VoiceCallAttempt.tenant_id == tenant_id, VoiceCallAttempt.created_at >= since,
                VoiceCallAttempt.direction == "outbound")   # our calls only, not callbacks
    )
    if list_ids is not None:
        q = q.filter(ColdLead.list_id.in_(list_ids))
    return {str(lid): (int(a or 0), int(b or 0)) for lid, a, b in q.group_by(ColdLead.list_id).all()}


def worst_abandon_pct(db: Session, tenant_id) -> float:
    running = [r[0] for r in db.query(ColdList.id).filter(
        ColdList.tenant_id == tenant_id, ColdList.status == "RUNNING", ColdList.deleted_at.is_(None)).all()]
    if not running:
        return 0.0
    stats = list_abandon(db, tenant_id, running)
    return max((schedule.abandon_pct(a, b) for a, b in stats.values()), default=0.0)


# ---- tick ------------------------------------------------------------------------------

def _lock(tenant_id) -> bool:
    try:
        from app.core.redis import redis_service

        return bool(redis_service.client.set(f"cold:tick:{tenant_id}", "1", nx=True, px=4000))
    except Exception:
        return True


def _unlock(tenant_id) -> None:
    try:
        from app.core.redis import redis_service

        redis_service.client.delete(f"cold:tick:{tenant_id}")
    except Exception:
        pass


def tick(db: Session, tenant_id) -> list[dict]:
    if not _lock(tenant_id):
        return []
    try:
        return _tick(db, str(tenant_id))
    except Exception:
        db.rollback()
        logger.exception("cold dialer tick failed for tenant %s", tenant_id)
        return []
    finally:
        _unlock(tenant_id)


def _tick(db: Session, tenant_id: str) -> list[dict]:
    from app.cold_dialer import calls

    s = get_settings(db, tenant_id)
    events = _housekeeping(db, tenant_id, s)
    waiting, inbound_waiting = waiting_counts(db, tenant_id)
    events += calls.enforce_queue_limit(db, tenant_id, waiting)          # rule 9 (also on every answer)
    if not s.enabled or not carrier.available():
        db.commit()
        return events

    cap = reserve_for_yes(db, tenant_id, agent_capacity(db, tenant_id, s))
    ratio = schedule.effective_ratio(s.lines_per_agent, worst_abandon_pct(db, tenant_id), bool(s.auto_adjust))
    target = schedule.lines_target(cap["free"], ratio, waiting, inbound_waiting, s.max_lines, cap["predial"])
    flying = cold_in_flight(db, tenant_id)
    room = min(target - len(flying), _max_per_tick())
    if room <= 0:
        db.commit()
        return events
    from app.voice_dialer import service as vs

    if not vs._cps_slot(tenant_id):
        db.commit()
        return events
    budget = None
    lists = {str(cl.id): list_agent_set(cl) for cl in db.query(ColdList).filter(
        ColdList.tenant_id == tenant_id, ColdList.deleted_at.is_(None)).all()}
    if any(v is not None for v in lists.values()):
        # Some lists have their own agents: pace each list on ITS agents.
        budget = AgentBudget(cap["agents"], ratio, [v for v in lists.values() if v is not None])
        if flying:
            owner = dict(db.query(ColdLead.id, ColdLead.list_id)
                         .filter(ColdLead.id.in_([a.cold_lead_id for a in flying])).all())
            for a in flying:
                budget.take(lists.get(str(owner.get(a.cold_lead_id))))
    started = _dial_some(db, tenant_id, s, room, {a.phone_number for a in flying}, budget, lists)
    db.commit()
    if started:
        events.append(_evt("tenant", tenant_id, "cold:updated", {"reason": "dialing", "started": started}))
    return events


def _max_per_tick() -> int:
    from app.voice_dialer.service import MAX_CALLS_PER_TICK

    return MAX_CALLS_PER_TICK


def _ignore_hours(tenant_id) -> bool:
    if not carrier.simulating():
        return False
    from app.voice_dialer import simulator

    return simulator.get_ignore_hours(tenant_id)


def _candidates(db: Session, tenant_id: str, now: datetime, list_ids: list | None = None) -> list[ColdLead]:
    from sqlalchemy import case

    today = today_et(now)
    q = db.query(ColdLead)
    if list_ids is not None:
        q = q.filter(ColdLead.list_id.in_(list_ids))
    return (
        q
        .join(ColdList, ColdList.id == ColdLead.list_id)
        .filter(
            ColdLead.tenant_id == tenant_id,
            ColdLead.status.in_(("READY", "CALLBACK")),
            (ColdLead.next_dial_at.is_(None)) | (ColdLead.next_dial_at <= now),
            ColdList.status == "RUNNING",
            ColdList.deleted_at.is_(None),
            # national DNC scrub at most 31 days old (schedule.dnc_fresh)
            ColdList.dnc_checked_on.isnot(None),
            ColdList.dnc_checked_on <= today,
            ColdList.dnc_checked_on >= today - timedelta(days=schedule.DNC_SCRUB_DAYS),
        )
        .order_by(
            case((ColdLead.set_dials > 0, 0), else_=1),        # a set in progress first (rule 3)
            case((ColdLead.status == "CALLBACK", 0), else_=1),  # then people who answered
            ColdList.created_at.asc(),
            ColdLead.row_no.asc(),
        )
        .limit(CANDIDATES)
        .all()
    )


def _caller_id(db: Session, tenant_id: str, state: str | None = None, avoid: str | None = None,
               book: NumberBook | None = None) -> str | None:
    """A number for a new pick (see NumberBook.pick). `avoid`: the number they had
    before (rotation), skipped when there is another one to use. None = every number
    is at today's cap or resting."""
    book = book or NumberBook(db, get_settings(db, tenant_id), _now())
    return book.pick(state, avoid)


def _last_number(db: Session, lead: ColdLead) -> str | None:
    """The number this person was really dialed from last (not lines cut before ringing),
    on any list — they keep hearing the same caller ID after a re-upload."""
    row = (
        db.query(VoiceCallAttempt.from_number)
        .filter(VoiceCallAttempt.tenant_id == lead.tenant_id, VoiceCallAttempt.phone_number == lead.phone_number,
                VoiceCallAttempt.cold_lead_id.isnot(None), VoiceCallAttempt.direction == "outbound",
                VoiceCallAttempt.status != "CANCELLED", VoiceCallAttempt.from_number.isnot(None))
        .order_by(VoiceCallAttempt.created_at.desc())
        .first()
    )
    return row[0] if row else None


def caller_id_for(db: Session, tenant_id: str, lead: ColdLead, kind: str,
                  book: NumberBook | None = None) -> str | None:
    """Which of our numbers calls this lead: ALWAYS the number they heard from us
    before (Stan, 2026-12-11: carriers flag rotating caller IDs) — a new person gets
    one from their state when we can (least used today). Only a number that is no
    longer ours or is resting is replaced. One at today's cap -> sticky_waits()."""
    book = book or NumberBook(db, get_settings(db, tenant_id), _now())
    fleet = set(book.fleet)
    if kind == "set" and lead.set_from and (lead.set_from in fleet or not fleet) and lead.set_from not in book.rested:
        return lead.set_from
    last = _last_number(db, lead)
    if last and last in fleet and last not in book.rested:
        return last if book.ok(last) else None
    return _caller_id(db, tenant_id, state=lead.state, avoid=last, book=book)


def sticky_full(db: Session, lead: ColdLead, book: NumberBook) -> bool:
    """Their own caller ID is ours, not resting, but at today's cap: they wait for
    tomorrow rather than hear a different number."""
    last = _last_number(db, lead)
    return bool(last and last in set(book.fleet) and last not in book.rested and not book.ok(last))


def _recent_dials(db: Session, lead: ColdLead, now: datetime) -> list[datetime]:
    """Our dials to this person in the last 24 hours (FL / OK limit) — by phone number,
    so every list and dialer counts (a re-upload can't start the count over)."""
    return [t for (t,) in db.query(VoiceCallAttempt.created_at).filter(
        VoiceCallAttempt.tenant_id == lead.tenant_id,
        VoiceCallAttempt.phone_number == lead.phone_number, VoiceCallAttempt.direction == "outbound",
        VoiceCallAttempt.status != "CANCELLED", VoiceCallAttempt.created_at > now - timedelta(hours=24)).all()]


def _busy_elsewhere(db: Session, tenant_id: str, phone: str) -> bool:
    """Their number is being worked right now by the texting side (YES dialer
    or an agent): never call them twice."""
    from app.voice_dialer import service as vs

    lead = vs.find_lead(db, tenant_id, phone)
    return bool(lead and lead.source != "COLD" and lead.status in ("IN_PROGRESS", "ASSIGNED", "DIALING", "READY_TO_CALL"))


def _dial_some(db: Session, tenant_id: str, s: ColdDialerSettings, room: int, busy_phones: set,
               budget: "AgentBudget | None" = None, lists: dict | None = None) -> int:
    now = _now()
    ignore_hours = _ignore_hours(tenant_id)
    dials = schedule.dials_per_day(s.dials_per_day)
    book = NumberBook(db, s, now)
    started = 0
    only = None
    if budget is not None:   # only lists with an agent who can take a call now (else others starve)
        only = [lid for lid, who in (lists or {}).items()
                if any(v > 0 and (who is None or u in who) for u, v in budget.left.items())]
        if not only:
            return 0
    for lead in _candidates(db, tenant_id, now, only):
        if started >= room:
            break
        phone = lead.phone_number
        if phone in busy_phones:
            continue
        if qs.is_dnc(db, tenant_id, phone):
            lead.status = "DNC"
            lead.next_dial_at = None
            continue
        if is_sold(db, tenant_id, phone):
            lead.status = "SOLD"            # already a client: never dialed again
            lead.next_dial_at = None
            continue
        if _busy_elsewhere(db, tenant_id, phone):
            lead.next_dial_at = now + timedelta(minutes=10)
            continue
        if not ignore_hours and not schedule.in_hours(now, lead.state):
            ok, when = schedule.can_start_set(now, lead.state, None, 0)
            lead.next_dial_at = when
            continue
        local = schedule.local_now(now, lead.state)
        if lead.status == "CALLBACK":
            kind = "callback"            # answered, never reached anyone: one dial, ahead of new sets
        elif lead.set_dials and lead.set_date == local.date() and lead.set_dials < dials:
            kind = "set"                 # rule 3: the next dial of today's set
        else:
            if lead.set_dials:           # a set cut short (hours ended / new day): it still counts
                finish_set(lead, now)
                if lead.status != "READY":
                    continue
            if ignore_hours:             # simulator testing outside 9-8: only the once-a-day rule
                ok = lead.set_date is None or local.date() > lead.set_date
                when = schedule.next_day_start(now, lead.state)
            else:
                ok, when = schedule.can_start_set(now, lead.state, lead.set_date, lead.hours_tried,
                                                  lead.day_sets, lead.set_hour)
            if not ok:
                lead.next_dial_at = when
                continue
            kind = "new"
        if kind != "set" and not ignore_hours:
            # Florida / Oklahoma: at most 3 dials to a person in any 24 hours — the whole
            # new attempt (or the one callback dial) must fit.
            wait = schedule.wait_for_24h_limit(lead.state, _recent_dials(db, lead, now),
                                               dials if kind == "new" else 1, now)
            if wait:
                lead.next_dial_at = wait
                continue
        frm = caller_id_for(db, tenant_id, lead, kind, book)
        if not frm and sticky_full(db, lead, book):
            lead.next_dial_at = schedule.next_day_start(now, lead.state)   # their number is full today
            continue
        if not frm:
            if book.fleet:
                logger.info("cold dialer: every number is at today's cap or resting")
            else:
                logger.warning("cold dialer: no caller ID (no caller ID numbers on the calling carrier)")
            break
        if budget is not None and not budget.take(lists.get(str(lead.list_id))):
            continue
        claimed = (
            db.query(ColdLead)
            .filter(ColdLead.id == lead.id, ColdLead.status.in_(("READY", "CALLBACK")))
            .update({"status": "DIALING", "updated_at": now}, synchronize_session=False)
        )
        if claimed != 1:
            continue
        db.refresh(lead)
        if kind == "new":
            lead.set_dials = 0
            lead.day_sets = (lead.day_sets or 0) + 1 if lead.set_date == local.date() else 1
            lead.set_date = local.date()
            lead.set_hour = local.hour
            lead.set_from = frm
        if kind == "callback":
            lead.last_result = "CALLBACK"   # missed() reads this: a callback dial isn't part of a set
        else:
            lead.set_dials = (lead.set_dials or 0) + 1
        lead.total_dials = (lead.total_dials or 0) + 1
        lead.last_dial_at = now
        lead.next_dial_at = None
        att = VoiceCallAttempt(
            tenant_id=tenant_id, cold_lead_id=lead.id, sms_lead_id=lead.sms_lead_id,
            phone_number=phone, from_number=frm, direction="outbound", status="DIALING", created_at=now,
        )
        db.add(att)
        db.commit()
        if not _place_call(db, att, lead, s):
            continue
        busy_phones.add(phone)
        book.use(frm)
        started += 1
    return started


def _place_call(db: Session, att: VoiceCallAttempt, lead: ColdLead, s: ColdDialerSettings) -> bool:
    from app.cold_dialer import calls
    from app.voice_dialer.service import _url

    try:
        att.call_uuid = carrier.create_call(
            to=replies.digits_only(att.phone_number),
            from_=replies.digits_only(att.from_number),
            answer_url=_url("answer", leg="cold", a=att.id),
            event_url=_url("event", a=att.id),
            ring_seconds=int(s.ring_seconds or 25),
            detect=True,                      # rule 2: always listen for voicemail
            hint_only=True,                   # ...but only as a hint for the agent (2026-12-18)
        )
        db.commit()
        return True
    except Exception as exc:
        att.status = "FAILED"
        att.error = str(exc)[:500]
        att.ended_at = _now()
        calls.after_miss(db, att, "FAILED")
        db.commit()
        logger.warning("cold dialer: create call failed: %s", exc)
        return False


# ---- the dialing plan after a call that reached nobody ----------------------------------

def finish_set(lead: ColdLead, now: datetime) -> None:
    """An attempt is over (rules 3-4): mark its hour as tried (rule 19); every
    hour tried -> recycle queue (rule 20); else the day's 2nd attempt 3 h later,
    or tomorrow (schedule.can_start_set)."""
    if lead.set_hour is not None:
        lead.hours_tried = (lead.hours_tried or 0) | schedule.hour_bit(lead.set_hour)
    lead.days_tried = (lead.days_tried or 0) + 1
    lead.set_dials = 0
    if schedule.all_hours_tried(lead.hours_tried or 0):
        lead.status = "RECYCLED"
        lead.recycled_at = now
        lead.next_dial_at = None
        return
    lead.status = "READY"
    ok, when = schedule.can_start_set(now, lead.state, lead.set_date, lead.hours_tried or 0,
                                      lead.day_sets or 0, lead.set_hour)
    lead.next_dial_at = when or now     # later today (2nd attempt) or tomorrow


def missed(lead: ColdLead, result: str, now: datetime, dials: int = schedule.DIALS_PER_SET) -> None:
    """A dial reached nobody (voicemail, no answer, busy, failed). Busy / rejected =
    they saw it and said no: today's attempt ends (calling right back is what gets
    numbers reported as spam) — tomorrow, another hour."""
    was_callback = lead.last_result == "CALLBACK"
    lead.last_result = result
    if lead.status not in ("DIALING",):
        return  # opted out / removed meanwhile
    if was_callback:
        lead.status = "READY"            # the extra callback dial is over; the plan carries on
        lead.next_dial_at = now
        return
    if result == "BUSY":
        lead.day_sets = schedule.ATTEMPTS_PER_DAY   # they declined: no second try today either
    if result == "BUSY" or (lead.set_dials or 0) >= dials:
        finish_set(lead, now)
        return
    lead.status = "READY"                # rule 3: the next dial of the set, right away
    lead.next_dial_at = now + timedelta(seconds=schedule.REDIAL_GAP_SECONDS)


# ---- housekeeping ----------------------------------------------------------------------

def _housekeeping(db: Session, tenant_id: str, s: ColdDialerSettings) -> list[dict]:
    from app.cold_dialer import calls

    now = _now()
    events: list[dict] = []
    hangups: list[str | None] = []
    cutoff = now - timedelta(seconds=int(s.ring_seconds or 25) + LOST_EVENT_SECONDS)
    for att in (
        db.query(VoiceCallAttempt)
        .filter(
            VoiceCallAttempt.tenant_id == tenant_id,
            VoiceCallAttempt.cold_lead_id.isnot(None),
            VoiceCallAttempt.direction == "outbound",
            ((VoiceCallAttempt.status.in_(("DIALING", "RINGING"))) & (VoiceCallAttempt.created_at < cutoff))
            | ((VoiceCallAttempt.status == "ANSWERED")
               & (VoiceCallAttempt.answered_at < now - timedelta(seconds=ANSWER_STUCK_SECONDS))),
        )
        .all()
    ):
        hangups.append(att.call_uuid)
        att.status = "NO_ANSWER"
        att.error = "no final event from the carrier"
        att.ended_at = now
        events += calls.after_miss(db, att, "NO_ANSWER")
    # Waiting longer than the hold limit and the hold webhook never came back.
    for att in (
        db.query(VoiceCallAttempt)
        .filter(
            VoiceCallAttempt.tenant_id == tenant_id,
            VoiceCallAttempt.cold_lead_id.isnot(None),
            VoiceCallAttempt.status == "HOLDING",
            VoiceCallAttempt.answered_at < now - timedelta(seconds=schedule.HOLD_LIMIT_SECONDS + 15),
        )
        .all()
    ):
        events += calls.hold_timed_out(db, att, transfer=True)
    # Stuck "connecting" (any dialer's caller: every one of them holds cold dialing back).
    for att in (
        db.query(VoiceCallAttempt)
        .filter(
            VoiceCallAttempt.tenant_id == tenant_id,
            VoiceCallAttempt.status == "BRIDGING",
            func.coalesce(VoiceCallAttempt.answered_at, VoiceCallAttempt.created_at)
            < now - timedelta(seconds=BRIDGING_STUCK_SECONDS),
        )
        .all()
    ):
        hangups.append(att.call_uuid)
        att.status = "MISSED" if att.direction == "inbound" else "ABANDONED"
        att.error = "stuck connecting to an agent — closed"
        att.ended_at = now
        if att.cold_lead_id:
            calls.want_callback(db.get(ColdLead, att.cold_lead_id), att, now)
        events.append(calls._changed(tenant_id, "stuck"))
    db.commit()
    for leg in hangups:
        if leg:
            carrier.hangup(leg)
    return events
