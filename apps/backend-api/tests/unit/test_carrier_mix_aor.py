"""Carrier mix + AOR check at Log Sale (owner's spec + Stan's answers, 2026-12-16).
Pure CSV tests + real-DB tests (local Postgres, rolled back)."""
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.compliance import aor

SHAUNTEZ = """state,carrier,sales_basis
GA,Anthem Blue Cross and Blue Shield,HealthSherpa AOR
GA,Alliant Health Plans,HealthSherpa AOR
TX,Blue Cross and Blue Shield of Texas,HealthSherpa AOR
TX,Wellpoint Insurance Company,HealthSherpa AOR
TX,CHRISTUS Health Plan,HealthSherpa AOR
TX,Oscar,HealthSherpa AOR
TX,Ambetter from Superior Health Plan,Not available
TX,Ambetter Health,Not available
TX,UnitedHealthcare,Not available
FL,Health First,Direct Appointment
"""


def test_parse_real_carrier_mix_maps_full_names():
    r = aor.parse_csv(SHAUNTEZ.encode())
    assert r["errors"] == []
    got = {(x["state"], x["carrier_in_file"]): (x["carrier"], x["sales_basis"]) for x in r["rows"]}
    assert got[("TX", "Blue Cross and Blue Shield of Texas")] == ("BCBS", "hs")
    assert got[("GA", "Anthem Blue Cross and Blue Shield")] == ("Anthem", "hs")   # Anthem, not BCBS
    assert got[("TX", "CHRISTUS Health Plan")] == ("Christus", "hs")
    assert got[("TX", "UnitedHealthcare")] == ("UHC", "not_available")
    assert got[("FL", "Health First")] == ("Health First", "direct")
    assert len(r["rows"]) == 10                                  # duplicates with the same answer kept
    assert any("Alliant" in w for w in r["warnings"])            # not on the dropdown: warned, kept


def test_parse_errors():
    assert aor.parse_csv(b"state,carrier\nTX,Oscar\n")["errors"][0].startswith("Missing column")
    r = aor.parse_csv(b"state,carrier,sales_basis\nZZ,Oscar,HealthSherpa AOR\nTX,Oscar,Maybe\n")
    assert len(r["errors"]) == 2
    r = aor.parse_csv(b"state,carrier,sales_basis\nTX,Oscar,HealthSherpa AOR\nTX,Oscar Health,Not available\n")
    assert "different sales_basis" in r["errors"][0]


@pytest.fixture
def e():
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.agent import Agent
    from app.models.compliance import Deal
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from agent_carrier_mixes limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="aor-test")
    db.add(tenant)
    db.flush()

    def person(role, first="Shauntez", last="Peters", npn="20405902"):
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name=first, last_name=last, role=role, status="active")
        db.add(u)
        db.flush()
        a = Agent(tenant_id=tenant.id, user_id=u.id, national_producer_number=npn)
        db.add(a)
        db.flush()
        return SimpleNamespace(user=u, agent=a)

    def deal(who, state="TX", carrier="Oscar", eap=False, aca=True, app_id=None, **kw):
        products = [{"product": "ACA", "carrier": carrier, "tier": "Silver"}] if aca else [{"product": "Dental"}]
        d = Deal(tenant_id=tenant.id, agent_id=who.agent.id, carrier=carrier if aca else "—", carrier_key="x",
                 state=state, aca_count=1 if aca else 0, dental_count=0 if aca else 1, products=products,
                 deal_source="eap" if eap else "carrier", application_id=app_id, customer_name="Jane Doe",
                 created_at=datetime.now(timezone.utc), **kw)
        db.add(d)
        db.flush()
        aor.stamp(db, d)
        db.commit()
        return d

    try:
        yield db, str(tenant.id), person, deal
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _upload(db, tid, who, text=SHAUNTEZ):
    aor.save(db, tid, who.user.id, aor.parse_csv(text.encode())["rows"], "cm.csv", None)


def test_all_aor_rows(e):
    db, tid, person, deal = e
    sp = person("agent")
    _upload(db, tid, sp)
    hs = deal(sp, "TX", "Oscar", eap=False)                  # CM decides, not the EAP box
    assert (hs.aor_status, hs.aor_basis, hs.aor_source) == ("pending", "hs", "cm")
    assert hs.aor_text == "HealthSherpa referral - submitted by Shauntez Peters (NPN: 20405902)"
    direct = deal(sp, "FL", "Health First", eap=True)
    assert direct.aor_text == "Shauntez Peters (NPN: 20405902)"
    na = deal(sp, "TX", "UHC")
    assert na.aor_basis == "not_on_cm" and "UHC in TX isn't on your carrier mix" in na.aor_text
    missing = deal(sp, "OH", "Oscar")                        # not listed at all
    assert missing.aor_basis == "not_on_cm"
    assert deal(sp, aca=False).aor_status is None            # no ACA: no check


def test_no_carrier_mix_uses_eap_box(e):
    db, tid, person, deal = e
    jo = person("agent", first="Jo", last="Lee", npn="111")
    assert deal(jo, eap=True).aor_text == "HealthSherpa referral - submitted by Jo Lee (NPN: 111)"
    d = deal(jo, eap=False)
    assert d.aor_text == "Jo Lee (NPN: 111)" and d.aor_source == "eap"


def test_answers_household_lock_and_alerts(e):
    from app.compliance import dmi_router
    from app.models.notification import Notification
    db, tid, person, deal = e
    sp, boss = person("agent"), person("super_admin", first="Stan", last="Lo")
    _upload(db, tid, sp)
    app_id = uuid.uuid4()
    a, b = deal(sp, app_id=app_id), deal(sp, app_id=app_id)
    assert aor.locked(db, b)
    with pytest.raises(HTTPException) as x:                  # DMI locked until answered
        dmi_router.prepare(a.id, "loss_of_coverage", {}, db=db, tenant_id=tid, user=sp.user)
    assert x.value.status_code == 409
    with pytest.raises(ValueError):
        aor.answer(db, a, "okay", sp.user)                   # okay only for not-on-CM
    status, alert = aor.answer(db, b, "no", sp.user)
    db.commit()
    assert status == "review" and alert == [str(boss.user.id)]
    db.refresh(a)
    assert a.aor_status == "review" and not aor.locked(db, a)   # one answer for the application
    n = db.query(Notification).filter(Notification.user_id == boss.user.id).one()
    assert n.type == "aor_review" and "AOR review" in n.title

    nc = deal(sp, "TX", "UHC")
    status, alert = aor.answer(db, nc, "okay", sp.user)
    assert status == "not_on_cm" and alert == []             # Stan: tag only, no bell
    ok = deal(sp)
    assert aor.answer(db, ok, "yes", sp.user) == ("confirmed", [])
    assert ok.aor_answered_by == sp.user.id and ok.aor_answered_at


def test_new_version_replaces_old(e):
    db, tid, person, deal = e
    sp = person("agent")
    _upload(db, tid, sp)
    _upload(db, tid, sp, "state,carrier,sales_basis\nTX,Oscar,Not available\n")
    assert len(aor.versions(db, tid, sp.user.id)) == 2
    assert deal(sp).aor_basis == "not_on_cm"
