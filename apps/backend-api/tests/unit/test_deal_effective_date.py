"""Deal effective date (owner's spec, 2026-12-16): auto rules, edit choices, the
edit log, household moves together. Rule tests are pure; the rest use local
Postgres, rolled back."""
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.compliance import effective_date as eff


# ── rules (one date in each, plus the edges) ─────────────────────────────────
@pytest.mark.parametrize("sold,expected", [
    (date(2026, 11, 1), date(2027, 1, 1)),     # Nov 1 - Dec 15 -> Jan 1 next year
    (date(2026, 11, 20), date(2027, 1, 1)),
    (date(2026, 12, 15), date(2027, 1, 1)),
    (date(2026, 12, 16), date(2027, 2, 1)),    # Dec 16 - Dec 31 -> Feb 1 next year
    (date(2026, 12, 31), date(2027, 2, 1)),
    (date(2027, 1, 1), date(2027, 2, 1)),      # Jan 1 - Jan 15 -> Feb 1 this year
    (date(2027, 1, 15), date(2027, 2, 1)),
    (date(2027, 1, 16), date(2027, 2, 1)),     # Jan 16 - Oct 31 -> 1st of next month
    (date(2027, 6, 10), date(2027, 7, 1)),
    (date(2027, 10, 31), date(2027, 11, 1)),
])
def test_auto_rules(sold, expected):
    assert eff.auto_date(sold) == expected


def test_choices_are_next_three_firsts_and_hold_the_auto_date():
    assert eff.choices(date(2026, 11, 20)) == [date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)]
    d = date(2026, 1, 1)
    while d < date(2028, 1, 1):          # every day of two years
        assert eff.auto_date(d) in eff.choices(d)
        d = date.fromordinal(d.toordinal() + 1)


def test_check_agent_vs_admin():
    sold = date(2026, 11, 20)
    assert eff.check(date(2026, 12, 1), sold, "agent") is None
    assert eff.check(date(2027, 3, 1), sold, "agent")             # outside the 3
    assert eff.check(date(2027, 3, 1), sold, "super_admin") is None
    assert eff.check(date(2026, 12, 2), sold, "super_admin")      # never a non-1st


def test_sold_on_is_the_eastern_day():
    # 02:00 UTC on Dec 16 = 21:00 Eastern on Dec 15 -> still the Jan 1 rule.
    assert eff.sold_on(datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)) == date(2026, 12, 15)


# ── edit endpoint (real DB) ───────────────────────────────────────────────────
@pytest.fixture
def e():
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.agent import Agent
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from deal_effective_date_changes limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="effective-date-test")
    db.add(tenant)
    db.flush()

    def user(role):
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name="Ann", last_name="Lee", role=role, status="active")
        db.add(u)
        db.flush()
        a = Agent(tenant_id=tenant.id, user_id=u.id)
        db.add(a)
        db.flush()
        return SimpleNamespace(user=u, agent=a)

    def deal(who, app_id=None):
        from app.models.compliance import Deal
        sold = datetime(2026, 11, 20, 17, 0, tzinfo=timezone.utc)
        d = Deal(tenant_id=tenant.id, agent_id=who.agent.id, carrier="X", carrier_key="x", state="FL",
                 created_at=sold, application_id=app_id,
                 effective_date=eff.auto_date(eff.sold_on(sold)), effective_date_source=eff.AUTO)
        db.add(d)
        db.commit()
        return d

    try:
        yield db, str(tenant.id), user, deal
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _put(db, tid, who, d, value):
    from app.compliance.router import set_effective_date
    return set_effective_date(d.id, {"effective_date": value}, db=db, tenant_id=tid, current_user=who.user)


def test_agent_edit_logged_and_moves_household(e):
    db, tid, user, deal = e
    sam = user("agent")
    app_id = uuid.uuid4()
    a, b = deal(sam, app_id), deal(sam, app_id)
    view = _put(db, tid, sam, a, "12/01/2026")
    assert view["effective_date"] == "2026-12-01" and view["effective_date_source"] == "edited"
    assert view["coverage_year"] == 2026 and view["household"] == 2
    assert view["choices"] == ["2026-12-01", "2027-01-01", "2027-02-01"] and not view["can_pick_any"]
    h = view["history"][0]
    assert (h["old_date"], h["new_date"], h["changed_by"]) == ("2027-01-01", "2026-12-01", "Ann Lee")
    db.refresh(b)
    assert b.effective_date == date(2026, 12, 1) and b.effective_date_source == "edited"


def test_agent_limits_and_admin_any_first(e):
    db, tid, user, deal = e
    sam, other, boss = user("agent"), user("agent"), user("super_admin")
    d = deal(sam)
    with pytest.raises(HTTPException) as x:
        _put(db, tid, sam, d, "2027-03-01")          # not one of the 3
    assert x.value.status_code == 422
    with pytest.raises(HTTPException) as x:
        _put(db, tid, other, d, "2026-12-01")        # someone else's deal
    assert x.value.status_code == 403
    with pytest.raises(HTTPException):
        _put(db, tid, boss, d, "")                   # never blank
    assert _put(db, tid, boss, d, "2027-03-01")["effective_date"] == "2027-03-01"
    with pytest.raises(HTTPException):
        _put(db, tid, boss, d, "2027-03-02")         # admins: still a 1st
