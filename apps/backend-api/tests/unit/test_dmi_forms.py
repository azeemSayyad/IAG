"""DMI auto-fill forms (owner's spec, 2026-12-16). Local Postgres, rolled back."""
import base64
import io
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.compliance import dmi


def _png() -> str:
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGBA", (200, 60), (0, 0, 0, 0)).save(b, "PNG")
    return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()


def test_names_split_and_file_name():
    d = SimpleNamespace(customer_first_name=None, customer_last_name=None, customer_name="Mary Ann Smith")
    assert dmi.names(d) == ("Mary Ann", "Smith")
    d.customer_first_name, d.customer_last_name = "Mary", "Ann Smith"
    assert dmi.names(d) == ("Mary", "Ann Smith")
    vals = {"last_name": "Ann Smith", "first_name": "José", "coverage_year": "2027"}
    assert dmi.file_name(dmi.FORMS["income"], vals) == "DMI_Income_AnnSmith_Jos_2027.pdf"


def test_only_last4_of_ssn():
    d = SimpleNamespace(customer_ssn="123-45-6789", dmi_ssn_last4=None)
    assert dmi.ssn_last4(d) == "6789"
    d.customer_ssn = None
    d.dmi_ssn_last4 = "1111"
    assert dmi.ssn_last4(d) == "1111"


def test_decode_png_rejects_other_files():
    assert dmi.decode_png(_png()).startswith(dmi.PNG_MAGIC)
    with pytest.raises(ValueError):
        dmi.decode_png(base64.b64encode(b"GIF89a....").decode())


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
        conn.execute(text("select 1 from deal_dmi_forms limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="dmi-test")
    db.add(tenant)
    db.flush()

    def person(role, npn="12345678"):
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name="Jane", last_name="Agent", role=role, status="active")
        db.add(u)
        db.flush()
        a = Agent(tenant_id=tenant.id, user_id=u.id, national_producer_number=npn)
        db.add(a)
        db.flush()
        return SimpleNamespace(user=u, agent=a)

    def deal(who, app_id=None, at=datetime(2026, 12, 16, 15, tzinfo=timezone.utc), **kw):
        base = dict(tenant_id=tenant.id, agent_id=who.agent.id, carrier="X", carrier_key="x", state="FL",
                    customer_name="Maria Rodriguez", customer_first_name="Maria", customer_last_name="Rodriguez",
                    customer_dob="1985-04-12", ffm_id="7123456789", effective_date=date(2027, 2, 1),
                    application_id=app_id, created_at=at)
        base.update(kw)
        d = Deal(**base)
        db.add(d)
        db.commit()
        return d

    try:
        yield db, str(tenant.id), person, deal
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _r():
    from app.compliance import dmi_router
    return dmi_router


def test_full_flow_income(e):
    db, tid, person, deal = e
    r = _r()
    jane = person("agent")
    d = deal(jane)
    info = r.deal_dmi(d.id, db=db, tenant_id=tid, user=jane.user)
    p = info["people"][0]
    assert info["owner_is_me"] and not info["owner_has_signature"]
    assert p["forms"]["income"] == {"ask": ["income"], "blocked": ["Agent signature"]}
    r.save_signature({"typed_name": "Jane Agent", "style": "vibes", "png": _png()}, db=db, user=jane.user)
    p = r.deal_dmi(d.id, db=db, tenant_id=tid, user=jane.user)["people"][0]
    assert p["forms"]["income"] == {"ask": ["income"], "blocked": []}
    assert p["forms"]["loss_of_coverage"] == {"ask": [], "blocked": []}
    assert p["forms"]["medicare_medicaid"]["ask"] == ["ssn_last4"]

    with pytest.raises(HTTPException):
        r.prepare(d.id, "income", {"income": "0"}, db=db, tenant_id=tid, user=jane.user)
    ok = r.prepare(d.id, "income", {"income": "17,000"}, db=db, tenant_id=tid, user=jane.user)
    assert ok["ok"] and d.dmi_income == 17000

    resp = r.download(d.id, "income", db=db, user=jane.user)
    assert resp.body.startswith(b"%PDF")
    assert resp.headers["content-disposition"] == 'attachment; filename="DMI_Income_Rodriguez_Maria_2027.pdf"'
    from pypdf import PdfReader
    text = PdfReader(io.BytesIO(resp.body)).pages[0].extract_text()
    for want in ("Maria", "Rodriguez", "04/12/1985", "7123456789", "2027", "$17,000", "Jane Agent",
                 "12345678", "Insurance Alliance Group", "866-663-6583"):
        assert want in text
    hist = r.deal_dmi(d.id, db=db, tenant_id=tid, user=jane.user)["history"]
    assert [(h["kind"], h["by"]) for h in hist] == [("income", "Jane Agent")]


def test_medicare_ssn_last4_saved_and_only_last4_printed(e):
    db, tid, person, deal = e
    r = _r()
    jane = person("agent")
    r.save_signature({"typed_name": "Jane Agent", "png": _png()}, db=db, user=jane.user)
    d = deal(jane, customer_ssn=None)
    assert r.prepare(d.id, "medicare_medicaid", {}, db=db, tenant_id=tid, user=jane.user).status_code == 422
    with pytest.raises(HTTPException):
        r.prepare(d.id, "medicare_medicaid", {"ssn_last4": "12"}, db=db, tenant_id=tid, user=jane.user)
    r.prepare(d.id, "medicare_medicaid", {"ssn_last4": "6789"}, db=db, tenant_id=tid, user=jane.user)
    assert d.dmi_ssn_last4 == "6789"
    d2 = deal(jane, customer_ssn="123-45-9999")
    from pypdf import PdfReader
    text = PdfReader(io.BytesIO(r.download(d2.id, "medicare_medicaid", db=db, user=jane.user).body)).pages[0].extract_text()
    assert "9999" in text and "123-45" not in text and "123459999" not in text


def test_nothing_half_filled_and_scope(e):
    db, tid, person, deal = e
    r = _r()
    jane, other, boss = person("agent", npn=None), person("agent"), person("super_admin")
    d = deal(jane, ffm_id=None, effective_date=None)
    with pytest.raises(HTTPException) as x:
        r.download(d.id, "loss_of_coverage", db=db, user=jane.user)
    assert x.value.status_code == 422 and "FFM ID" in x.value.detail and "Agent NPN" in x.value.detail
    with pytest.raises(HTTPException) as x:
        r.deal_dmi(d.id, db=db, tenant_id=tid, user=other.user)          # not their deal
    assert x.value.status_code == 403
    info = r.deal_dmi(d.id, db=db, tenant_id=tid, user=boss.user)         # admin: allowed, signed by Jane
    assert not info["owner_is_me"] and info["owner_name"] == "Jane Agent"


def test_household_primary_first_and_dob_popup(e):
    db, tid, person, deal = e
    r = _r()
    jane = person("agent")
    app_id = uuid.uuid4()
    first = deal(jane, app_id)
    second = deal(jane, app_id, at=datetime(2026, 12, 16, 15, 1, tzinfo=timezone.utc),
                  customer_name="Luis Rodriguez", customer_first_name="Luis", customer_dob=None)
    people = r.deal_dmi(second.id, db=db, tenant_id=tid, user=jane.user)["people"]
    assert [(p["name"], p["primary"]) for p in people] == [("Maria Rodriguez", True), ("Luis Rodriguez", False)]
    assert "dob" in people[1]["forms"]["loss_of_coverage"]["ask"]
    r.prepare(second.id, "loss_of_coverage", {"dob": "07/04/2010"}, db=db, tenant_id=tid, user=jane.user)
    assert second.customer_dob == "2010-07-04"
