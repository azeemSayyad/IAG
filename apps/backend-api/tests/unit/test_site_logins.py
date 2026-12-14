"""Contacts → Websites & passwords (2026-12-14). Local Postgres, rolled back."""
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.contacts import router as r
from app.models.site_login import SiteLogin
from app.schemas.contact import SiteLoginCreate, SiteLoginUpdate


def test_only_owner_routes():
    for route in r.router.routes:
        if "/logins" in route.path:
            assert any(d.call is r._require_owner for d in route.dependant.dependencies), route.path
    for role in ("agent", "head", "tenant_admin", "admin", "manager"):
        with pytest.raises(HTTPException):
            r._require_owner(SimpleNamespace(role=role))
    for role in ("super_admin", "dev"):
        assert r._require_owner(SimpleNamespace(role=role)).role == role


@pytest.fixture
def e():
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from site_logins limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="logins-test")
    db.add(tenant)
    db.flush()
    boss = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                first_name="Stan", last_name="L", role="super_admin", status="active")
    db.add(boss)
    db.commit()
    yield SimpleNamespace(db=db, tid=str(tenant.id), boss=boss)
    db.close()
    trans.rollback()
    conn.close()


def test_password_encrypted_hidden_and_revealed(e):
    out = r.create_login(SiteLoginCreate(name=" HealthSherpa ", url="https://healthsherpa.com",
                                         username="stan", password="s3cret!"), e.db, e.tid, e.boss)
    assert out.name == "HealthSherpa" and out.has_password and out.updated_by_name == "Stan L"
    assert "password" not in out.model_dump()
    row = e.db.get(SiteLogin, out.id)
    assert row.password_enc and "s3cret" not in row.password_enc
    assert r.reveal_password(out.id, e.db, e.tid, e.boss) == {"password": "s3cret!"}
    assert [x.id for x in r.list_logins(e.db, e.tid, e.boss)] == [out.id]

    # Edit without a password keeps it; "" clears it.
    r.update_login(out.id, SiteLoginUpdate(username="stan2"), e.db, e.tid, e.boss)
    assert r.reveal_password(out.id, e.db, e.tid, e.boss)["password"] == "s3cret!"
    r.update_login(out.id, SiteLoginUpdate(password=""), e.db, e.tid, e.boss)
    assert r.reveal_password(out.id, e.db, e.tid, e.boss)["password"] == ""

    r.delete_login(out.id, e.db, e.tid, e.boss)
    assert r.list_logins(e.db, e.tid, e.boss) == []
    with pytest.raises(HTTPException):
        r.reveal_password(out.id, e.db, e.tid, e.boss)


def test_other_tenant_cannot_see(e):
    out = r.create_login(SiteLoginCreate(name="Ambetter", password="x"), e.db, e.tid, e.boss)
    with pytest.raises(HTTPException):
        r.reveal_password(out.id, e.db, str(uuid.uuid4()), e.boss)
