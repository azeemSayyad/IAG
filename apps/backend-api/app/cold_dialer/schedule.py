"""Cold calling — the PDF's rules as plain functions (no database).

Everything here is pure, so tests/unit/test_cold_schedule.py checks each rule
directly. The engine (engine.py) only gathers the numbers and calls these.

PDF rule -> function
  1  up to 5 lines, lines per agent          lines_target(), effective_ratio()
  3  dials in a row = one attempt            DIALS_PER_SET (1 since Stan 2026-12-11), REDIAL_GAP_SECONDS
  4  attempts per day                        can_start_set(), ATTEMPTS_PER_DAY (2, 3 h apart)
  8  2 waiting -> no dialing                 lines_target(), ringing_allowed()
  9  ringing counts toward the 2; hang up    ringing_allowed()
 10  1 waiting -> only 1 line                lines_target(), ringing_allowed()
 11  a callback waiting -> no dialing        lines_target(inbound_waiting=...)
 17  9 am - 8 pm client time                 in_hours()
 19  next day, next hour                     can_start_set(), hour_bit()
 20  every hour tried -> recycle             all_hours_tried()
  7  5 min on hold -> pick a call-back time  CALLBACK_CHOICES, callback_time()
  number protection + laws (2026-11-24)      dials_per_day(), number_cap(), wait_for_24h_limit(),
                                             dnc_fresh(), looks_flagged()
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.voice_dialer import rules

HOUR_START = 9            # rule 17: first call at 9 am client time
HOUR_END = 20             # rule 17: nothing starts at / after 8 pm
HOURS = list(range(HOUR_START, HOUR_END))   # 9 .. 19 -> 11 hourly slots
ALL_HOURS_MASK = (1 << len(HOURS)) - 1

MAX_LINES = 5             # rule 1: never more than 5 calls at once (the hard ceiling)
DEFAULT_MAX_LINES = 3     # "Most lines at once" starts at 3 (owner, 2026-11-24); a manager may raise it to 5
QUEUE_LIMIT = 2           # rule 8: 2 waiting -> stop
DIALS_PER_SET = 1         # rule 3 was 3 in a row; Stan 2026-12-11: back-to-back redials look like a robocaller
ATTEMPTS_PER_DAY = 2      # Stan 2026-12-11: "call once, try again later in the day"
LATER_GAP_HOURS = 3       # the day's 2nd attempt comes at least this many hours after the 1st
REDIAL_GAP_SECONDS = 3    # rule 3 "in a row": the next dial of the set right after the last ends
ABANDON_LIMIT_PCT = 3.0   # rule 1
ABANDON_WARN_PCT = 2.0    # auto-adjust starts easing off here
HOLD_LIMIT_SECONDS = 300  # rule 7: 5 minutes on hold
# Voicemails reaching agents (Stan approved Azeem's plan, 2026-12-06). Our detector
# says "voicemail" ~3 s after pickup on average (28% by 2 s, 59% by 3 s, 76% by 4 s,
# production, 1,019 calls). On pickup the call waits up to ANSWER_WAIT_SECONDS in
# silence (2 s = the telemarketing rule's limit to reach an agent): "voicemail" ->
# hung up, "person" -> put through at once; else put through at 2 s anyway. Until
# VOICEMAIL_DROP_SECONDS after pickup a "voicemail" still hangs up (the agent's card
# stays hidden till then); later the agent decides (one-tap Voicemail).
ANSWER_WAIT_SECONDS = 2
# Stan's voicemail PDF (2026-12-10, settings.VOICE_HUMAN_GATE): only a "person"
# verdict is put through; the wait is capped here and no verdict by then = voicemail.
HUMAN_GATE_SECONDS = 5
# Someone who talked to an agent isn't cold called again from a new list for this long
# (Stan, 2026-12-06).
TALKED_DAYS = 30
VOICEMAIL_DROP_SECONDS = 4
# Caller ID: each person always sees the SAME number from us (Stan, 2026-12-11 — the
# old "new number every 2 days" rotation is what carriers flag). engine.caller_id_for.


# ---- client's clock ------------------------------------------------------------------

def primary_zone(state: str | None) -> ZoneInfo:
    """The zone used for the client's "day" and "hour" (rule 19). A state with
    two zones uses its main one; the calling window (in_hours) still checks all."""
    return ZoneInfo(rules.zones_for(state)[0])


def local_now(now: datetime, state: str | None) -> datetime:
    return now.astimezone(primary_zone(state))


def in_hours(now: datetime, state: str | None) -> bool:
    """Rule 17 — 9 am to 8 pm in EVERY zone of the client's state (unknown state:
    every US zone), the safe side."""
    return rules.in_call_window(now, state, HOUR_START, HOUR_END)


def hour_bit(hour: int) -> int:
    if hour < HOUR_START or hour >= HOUR_END:
        return 0
    return 1 << (hour - HOUR_START)


def all_hours_tried(mask: int) -> bool:
    """Rule 20."""
    return (mask & ALL_HOURS_MASK) == ALL_HOURS_MASK


def hours_tried_list(mask: int) -> list[int]:
    return [h for h in HOURS if mask & hour_bit(h)]


def next_hour_start(now: datetime, state: str | None) -> datetime:
    local = local_now(now, state)
    nxt = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return nxt.astimezone(timezone.utc)


def next_day_start(now: datetime, state: str | None) -> datetime:
    """Tomorrow at 9 am, client's clock (rule 18: pick up where it left off)."""
    tz = primary_zone(state)
    tomorrow = local_now(now, state).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(HOUR_START), tzinfo=tz).astimezone(timezone.utc)


def can_start_set(now: datetime, state: str | None, set_date: date | None, hours_mask: int,
                  day_sets: int = ATTEMPTS_PER_DAY, set_hour: int | None = None) -> tuple[bool, datetime | None]:
    """May a NEW attempt start for this lead right now?

    (True, None) — yes. (False, when) — not now; look again at `when`.
      rule 17: outside 9-8          -> next hour
      rule 4:  today's attempts done -> tomorrow 9 am (ATTEMPTS_PER_DAY a day,
               the 2nd at least LATER_GAP_HOURS after the 1st — Stan 2026-12-11)
      rule 19: this hour was tried  -> next hour (every attempt uses a new hour,
               so in the end every hour from 9 am to 7 pm is covered)"""
    local = local_now(now, state)
    if set_date is not None and local.date() <= set_date:
        if local.date() < set_date or int(day_sets or 0) >= ATTEMPTS_PER_DAY or set_hour is None:
            return False, next_day_start(now, state)
        later = set_hour + LATER_GAP_HOURS
        if later >= HOUR_END:
            return False, next_day_start(now, state)
        if local.hour < later:
            at = datetime.combine(local.date(), time(later), tzinfo=primary_zone(state))
            return False, at.astimezone(timezone.utc)
    if not in_hours(now, state):
        if local.hour >= HOUR_END:
            return False, next_day_start(now, state)
        if local.hour < HOUR_START:
            opens = datetime.combine(local.date(), time(HOUR_START), tzinfo=primary_zone(state))
            return False, opens.astimezone(timezone.utc)
        return False, next_hour_start(now, state)  # a two-zone state: the other zone isn't open yet
    if hours_mask & hour_bit(local.hour):
        return False, next_hour_start(now, state)
    return True, None


# ---- pacing ---------------------------------------------------------------------------

def effective_ratio(lines_per_agent: float, abandon_pct: float, auto_adjust: bool = True) -> float:
    """Rule 1 — lines per agent, eased off as the 30-day abandon rate nears 3%:
    at/over 3% -> 1 line per agent; 2-3% -> halfway down; under 2% -> as set."""
    ratio = max(1.0, min(float(MAX_LINES), float(lines_per_agent or 1.0)))
    if not auto_adjust:
        return ratio
    if abandon_pct >= ABANDON_LIMIT_PCT:
        return 1.0
    if abandon_pct >= ABANDON_WARN_PCT:
        return 1.0 + (ratio - 1.0) / 2
    return ratio


def lines_target(free_agents: int, ratio: float, waiting: int, inbound_waiting: int = 0,
                 max_lines: int = MAX_LINES, predial: int = 0) -> int:
    """How many cold calls may be dialing at once right now.

    free_agents = on the line and free; predial = agents on a call whose call is
    nearly over (predials()) — ONE line each (Stan, 2026-11-26).
      nobody free or nearly free     -> 0
      a callback waiting  (rule 11)  -> 0 until the queue is empty
      2+ waiting          (rule 8)   -> 0
      1 waiting           (rule 10)  -> 1
      0 waiting           (rule 1)   -> free x ratio + predial, at most 5"""
    if (free_agents <= 0 and predial <= 0) or inbound_waiting > 0 or waiting >= QUEUE_LIMIT:
        return 0
    if waiting == 1:
        return 1
    cap = max(0, min(MAX_LINES, int(max_lines or MAX_LINES)))
    return max(0, min(cap, math.ceil(max(0, free_agents) * ratio) + max(0, predial)))


# Pre-dial window for an agent on a call, in minutes of talk time (Stan, 2026-12-10,
# was 5-7 and 13+ since 2026-11-26): ONE line from 15 min (the call is nearly over),
# none from 20 min — when every agent is past 20 min nothing is dialed until one is
# free. A free agent gets dialing again at once (the disposition triggers the dialer).
PREDIAL_AFTER_MIN = 15
LONG_CALL_MIN = 20
PROBLEM_PREDIAL_MIN = 90      # no longer used (kept for the settings column)
LONG_CALL_ALERT_MIN = 20


def predials(talk_seconds: float, after_min: int = PREDIAL_AFTER_MIN, long_min: int = LONG_CALL_MIN,
             problem_min: int | None = None) -> bool:
    """Is this call nearly over, so one line may already ring for the agent?
      0 - 15 min  no   (talking)
      15 - 20 min yes  (nearly done)
      20 min +    no   (a long call: wait until they are free)"""
    m = max(0.0, float(talk_seconds)) / 60
    return after_min <= m < long_min


def ringing_allowed(waiting: int) -> int | None:
    """Rule 9 — ringing lines count toward the 2-call limit: with W waiting,
    at most 2 - W may still ring (None = no limit while nobody waits)."""
    if waiting <= 0:
        return None
    return max(0, QUEUE_LIMIT - waiting)


def abandon_pct(answered: int, abandoned: int) -> float:
    return round(abandoned / answered * 100, 2) if answered else 0.0


# ---- rule 7: call-back time picked on the keypad ------------------------------------------

CALLBACK_CHOICES = {
    "1": ("HOUR", "within the hour"),
    "2": ("TODAY", "later today"),
    "3": ("TOMORROW_AM", "tomorrow morning"),
    "4": ("TOMORROW_PM", "tomorrow afternoon"),
}


def callback_time(choice: str, now: datetime, state: str | None) -> datetime:
    """When to call back for a keypad choice. A time outside 9-8 their time is
    moved to the next opening by the engine (rule 17)."""
    tz = primary_zone(state)
    tomorrow = local_now(now, state).date() + timedelta(days=1)
    if choice == "HOUR":
        return now + timedelta(minutes=15)
    if choice == "TODAY":
        return now + timedelta(hours=3)
    if choice == "TOMORROW_AM":
        return datetime.combine(tomorrow, time(10), tzinfo=tz).astimezone(timezone.utc)
    if choice == "TOMORROW_PM":
        return datetime.combine(tomorrow, time(14), tzinfo=tz).astimezone(timezone.utc)
    return now + timedelta(minutes=2)


# ---- number protection + calling laws (spam-flag research, 2026-11-24) ----------------------
#
# Carriers' analytics (Hiya / TNS / First Orion) flag a number on BEHAVIOUR: calls per
# number per day, calling the same person again and again, quick hang-ups, spam reports.
# Rotating to fresh numbers makes it worse, so we cap and warm up numbers instead.

DIALS_PER_DAY_CHOICES = (1, 2, 3)     # dials in a row per attempt: 1 (Stan 2026-12-11), 2 or 3 (the old PDF rule)
NUMBER_CAP_DEFAULT = 50               # calls per caller ID per day
NUMBER_CAP_MIN, NUMBER_CAP_MAX = 10, 200   # Stan 2026-12-10: 50 per number; admin may raise up to 200
WARMUP_START = 20                     # a brand-new number's first day
WARMUP_DAYS = 14                      # ... grows to the full cap over two weeks
DNC_SCRUB_DAYS = 31                   # FTC TSR 16 CFR 310.4(b)(3)(iv)
# Florida (Fla. Stat. 501.616) and Oklahoma (OTSA): at most 3 calls to a person about the
# same subject in any 24 hours, from ANY of our numbers, no consent exception.
STRICT_24H_STATES = {"FL": 3, "OK": 3}


def dials_per_day(setting: int | None) -> int:
    v = int(setting or DIALS_PER_SET)
    return v if v in DIALS_PER_DAY_CHOICES else DIALS_PER_SET


def number_cap(cap: int | None, days_active: int | None, warmup: bool = True) -> int:
    """Calls a caller ID may make today. With warm-up a new number (no calls before
    today: days_active 0) starts at 20 and grows evenly to the cap over 14 days."""
    full = max(NUMBER_CAP_MIN, min(NUMBER_CAP_MAX, int(cap or NUMBER_CAP_DEFAULT)))
    if not warmup or days_active is None or days_active >= WARMUP_DAYS:
        return full
    start = min(WARMUP_START, full)
    return start + (full - start) * max(0, int(days_active)) // WARMUP_DAYS


def wait_for_24h_limit(state: str | None, recent: list[datetime], need: int, now: datetime) -> datetime | None:
    """FL / OK: `need` more dials must fit within 3 per rolling 24 hours (our dials
    to this person in `recent`). None = fine now; else the earliest time they fit."""
    limit = STRICT_24H_STATES.get((state or "").upper())
    if not limit:
        return None
    window = sorted(t for t in recent if t > now - timedelta(hours=24))
    over = len(window) + max(1, need) - limit
    if over <= 0:
        return None
    return window[min(over, len(window)) - 1] + timedelta(hours=24, seconds=1)


def dnc_fresh(checked_on: date | None, today: date) -> bool:
    """The list's national Do-Not-Call scrub is at most 31 days old."""
    return checked_on is not None and checked_on <= today and (today - checked_on).days <= DNC_SCRUB_DAYS


def looks_flagged(recent_calls: int, recent_humans: int, base_calls: int, base_humans: int) -> bool:
    """Early warning of a spam label: people suddenly stop picking up. The last 2 days'
    live-answer rate under half of the 2 weeks before (enough calls on both sides)."""
    if recent_calls < 20 or base_calls < 40 or base_humans <= 0:
        return False
    return (recent_humans / recent_calls) < 0.5 * (base_humans / base_calls)
