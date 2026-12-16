"""Leaderboard counts every product (Stan, 2026-12-07: Ancillary sales counted as nothing).
Local Postgres, rolled back."""
import uuid

import pytest

from app.compliance.router import deals_leaderboard
from app.models.compliance import Deal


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
        conn.execute(text("select 1 from deals limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="leaderboard-test")
    db.add(tenant)
    db.flush()
    u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
             first_name="Amy", last_name="T", role="agent", status="active")
    db.add(u)
    db.flush()
    a = Agent(tenant_id=tenant.id, user_id=u.id, status="active")
    db.add(a)
    db.flush()
    try:
        yield db, tenant, u, a
    finally:
        db.close()
        trans.rollback()
        conn.close()


def test_ancillary_sales_count(e):
    db, tenant, user, agent = e
    common = dict(tenant_id=tenant.id, agent_id=agent.id, carrier="X", carrier_key="x", state="FL", status="approved")
    db.add(Deal(aca_count=1, ancillary_count=0, **common))                 # ACA
    db.add(Deal(aca_count=0, ancillary_count=1, **common))                 # Ancillary only
    db.add(Deal(aca_count=0, dental_count=1, vision_count=1, **common))    # Dental + Vision
    db.flush()
    r = deals_leaderboard(from_=None, to=None, db=db, tenant_id=str(tenant.id), current_user=user)
    row = next(b for b in r["leaderboard"] if b["agent_id"] == str(agent.id))
    assert row["total_ancillary"] == 1 and row["total_aca"] == 1 and row["total_deals"] == 3
    assert r["totals"]["total_ancillary"] == 1


def test_only_agent_accounts_ranked(e):
    """Owner, 2026-12-16: admins / head managers and the test account are off the
    board, and their sales are out of its totals."""
    from app.models.agent import Agent
    from app.models.user import User
    db, tenant, amy, amy_agent = e

    def person(role, email=None):
        u = User(tenant_id=tenant.id, email=email or f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name=role, last_name="X", role=role, status="active")
        db.add(u)
        db.flush()
        a = Agent(tenant_id=tenant.id, user_id=u.id, status="active")
        db.add(a)
        db.flush()
        db.add(Deal(tenant_id=tenant.id, agent_id=a.id, carrier="X", carrier_key="x", state="FL", status="approved"))
        return a

    hidden = [person("super_admin"), person("head"), person("agent", email="John@gmail.com")]
    db.add(Deal(tenant_id=tenant.id, agent_id=amy_agent.id, carrier="X", carrier_key="x", state="FL", status="approved"))
    db.flush()
    r = deals_leaderboard(from_=None, to=None, db=db, tenant_id=str(tenant.id), current_user=amy)
    ids = {b["agent_id"] for b in r["leaderboard"]}
    assert str(amy_agent.id) in ids and not ids & {str(a.id) for a in hidden}
    assert r["totals"]["total_deals"] == 1
