"""A deal's effective date — when the plan starts (owner's spec, 2026-12-16).

Filled in from the Eastern date the sale was logged (HealthCare.gov Open
Enrollment calendar, Nov 1 - Jan 15; check the dates each fall):

    Nov 1  - Dec 15  -> Jan 1 of next year     (Open Enrollment, first deadline)
    Dec 16 - Dec 31  -> Feb 1 of next year     (after the Dec 15 deadline)
    Jan 1  - Jan 15  -> Feb 1 of this year     (end of Open Enrollment)
    Jan 16 - Oct 31  -> 1st of next month      (Special Enrollment Period)

Edit: an agent may pick the 1st of each of the 3 months after the log month
(the auto date is always one of them); an admin may pick any 1st of a month.
Every edit is logged (deal_effective_date_changes) and marks the deal 'edited'.
A household (one application_id) shares one date, so an edit moves all of it.
Migration 105 backfilled older deals with the same rules ('backfilled').
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from app.core.config import settings

AUTO, BACKFILLED, EDITED = "auto", "backfilled", "edited"
# Who may pick ANY 1st-of-month (corrections); same set as the All Deals Edit.
ADMIN_ROLES = ("admin", "tenant_admin", "super_admin", "dev")


def _first_of_next(d: date, months: int = 1) -> date:
    m = d.month - 1 + months
    return date(d.year + m // 12, m % 12 + 1, 1)


def auto_date(sold_on: date) -> date:
    m, day = sold_on.month, sold_on.day
    if m == 11 or (m == 12 and day <= 15):
        return date(sold_on.year + 1, 1, 1)
    if m == 12:
        return date(sold_on.year + 1, 2, 1)
    if m == 1 and day <= 15:
        return date(sold_on.year, 2, 1)
    return _first_of_next(sold_on)


def choices(sold_on: date) -> list[date]:
    """The 1st of each of the next 3 months — what an agent may pick."""
    return [_first_of_next(sold_on, n) for n in (1, 2, 3)]


def sold_on(logged_at: Optional[datetime]) -> date:
    """The Eastern calendar day a sale was logged (today when unknown)."""
    tz = ZoneInfo(settings.AGENT_TZ)
    if logged_at is None:
        return datetime.now(tz).date()
    if logged_at.tzinfo is None:
        logged_at = logged_at.replace(tzinfo=timezone.utc)
    return logged_at.astimezone(tz).date()


def is_admin(role: Optional[str]) -> bool:
    return role in ADMIN_ROLES


def check(new: date, sold: date, role: Optional[str]) -> Optional[str]:
    """Why `new` can't be saved (None = fine)."""
    if new.day != 1:
        return "The effective date must be the 1st of a month."
    if not is_admin(role) and new not in choices(sold):
        return "Pick one of the three dates offered."
    return None


def parse(value) -> Optional[date]:
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    s = str(value).strip()
    try:
        if "/" in s:                               # MM/DD/YYYY
            mm, dd, yy = s.split("/")
            return date(int(yy), int(mm), int(dd))
        return date.fromisoformat(s[:10])
    except (ValueError, TypeError):
        raise ValueError("Not a valid date.")


def options(sold: date, role: Optional[str], current: Optional[date] = None) -> dict:
    return {
        "sold_on": sold.isoformat(),
        "auto": auto_date(sold).isoformat(),
        "choices": [d.isoformat() for d in choices(sold)],
        "selected": (current or auto_date(sold)).isoformat(),
        "can_pick_any": is_admin(role),
    }


def household(db, deal) -> list:
    from app.models.compliance import Deal
    if not deal.application_id:
        return [deal]
    return (db.query(Deal)
            .filter(Deal.tenant_id == deal.tenant_id, Deal.application_id == deal.application_id)
            .all()) or [deal]


def change(db, deals: list, new: date, user_id) -> int:
    """Set `new` on each deal, logging old/new/who/when. Returns how many changed.
    The caller commits."""
    from app.models.compliance import DealEffectiveDateChange
    n = 0
    for d in deals:
        if d.effective_date == new:
            continue
        db.add(DealEffectiveDateChange(tenant_id=d.tenant_id, deal_id=d.id, old_date=d.effective_date,
                                       new_date=new, changed_by=user_id))
        d.effective_date, d.effective_date_source = new, EDITED
        n += 1
    return n


def history(db, deal_id) -> list[dict]:
    from app.models.compliance import DealEffectiveDateChange
    from app.models.user import User
    rows = (db.query(DealEffectiveDateChange, User)
            .outerjoin(User, User.id == DealEffectiveDateChange.changed_by)
            .filter(DealEffectiveDateChange.deal_id == deal_id)
            .order_by(DealEffectiveDateChange.changed_at.desc()).all())
    out = []
    for c, u in rows:
        name = (f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email) if u else "—"
        out.append({"old_date": c.old_date.isoformat() if c.old_date else None,
                    "new_date": c.new_date.isoformat(), "changed_by": name,
                    "changed_at": c.changed_at.isoformat() if c.changed_at else None})
    return out


def fields(deal) -> dict:
    """What every deal payload carries (DMI forms: coverage_year)."""
    eff = deal.effective_date
    return {"effective_date": eff.isoformat() if eff else None,
            "effective_date_source": deal.effective_date_source,
            "coverage_year": eff.year if eff else None}
