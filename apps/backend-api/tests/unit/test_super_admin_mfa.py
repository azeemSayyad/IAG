"""Two-step sign-in for super_admin (2026-12-14, migration 101). Local Postgres, rolled back."""
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth import mfa
from app.auth.routers import auth as r
from app.core.config import settings
from app.core.security import decode_token, hash_password, signed_out
from app.schemas.auth import LoginRequest
from app.security.encryption import decrypt_value


def test_totp_matches_rfc6238_vector():
    # RFC 6238 appendix B, SHA-1 secret "12345678901234567890", T = 59 s -> 94287082 (8 digits).
    import base64
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert mfa.code_at(secret, 59 // 30) == "287082"
    assert mfa.match_step(secret, "287 082", None, now=59) == 1
    assert mfa.match_step(secret, "287082", 1, now=59) is None        # a code works once
    assert mfa.match_step(secret, "000000", None, now=59) is None


def test_only_super_admin_needs_it(monkeypatch):
    monkeypatch.setattr(settings, "SUPER_ADMIN_MFA", False)
    assert not mfa.required(SimpleNamespace(role="super_admin"))
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert mfa.required(SimpleNamespace(role="super_admin"))          # never off in production
    for role in ("agent", "head", "dev", "tenant_admin", "manager"):
        assert not mfa.required(SimpleNamespace(role=role))


def test_qr_is_svg():
    svg = mfa.qr_svg(mfa.otpauth_uri("a@b.c", mfa.new_secret()))
    assert svg.startswith("<svg") and "<path" in svg


@pytest.fixture
def e(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select mfa_secret_enc from users limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres (migration 101) not available: {exc}")
    monkeypatch.setattr(settings, "SUPER_ADMIN_MFA", True)
    monkeypatch.setattr(r, "log_login", lambda **k: None)
    monkeypatch.setattr(r, "log_audit_event", lambda **k: None)
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="mfa-test")
    db.add(tenant)
    db.flush()
    pw = hash_password("Secret123!")
    boss = User(tenant_id=tenant.id, email=f"boss-{uuid.uuid4().hex[:8]}@t.test", password_hash=pw,
                first_name="Stan", last_name="L", role="super_admin", status="active")
    agent = User(tenant_id=tenant.id, email=f"agent-{uuid.uuid4().hex[:8]}@t.test", password_hash=pw,
                 first_name="Amy", last_name="A", role="agent", status="active")
    db.add_all([boss, agent])
    db.commit()
    yield SimpleNamespace(db=db, boss=boss, agent=agent)
    db.close()
    trans.rollback()
    conn.close()


def _login(e, user):
    return r.login(LoginRequest(email=user.email, password="Secret123!"), e.db)


def _verify(e, ticket, code):
    return r.mfa_verify(r.MfaVerifyRequest(mfa_token=ticket, code=code), e.db)


def _now_code(user):
    secret = decrypt_value(user.mfa_secret_enc)
    return mfa.code_at(secret, int(time.time() // 30))


def test_agent_signs_in_with_password_only(e):
    out = _login(e, e.agent)
    assert out.access_token and not out.mfa_required


def test_setup_then_code_then_backup(e):
    first = _login(e, e.boss)
    assert first.mfa_required and first.mfa_setup and first.mfa_qr_svg and not first.access_token
    assert e.boss.mfa_secret_enc and first.mfa_secret not in e.boss.mfa_secret_enc   # stored encrypted
    assert e.boss.mfa_enabled_at is None

    with pytest.raises(HTTPException) as bad:
        _verify(e, first.mfa_token, "000000" if _now_code(e.boss) != "000000" else "111111")
    assert bad.value.status_code == 400

    done = _verify(e, first.mfa_token, _now_code(e.boss))
    assert done.access_token and len(done.backup_codes) == mfa.BACKUP_COUNT
    assert e.boss.mfa_enabled_at is not None
    payload = decode_token(done.access_token)
    assert payload["mfa"] is True and not signed_out(payload, e.boss)
    # Refresh keeps the mark.
    again = r.refresh_token(r.RefreshRequest(refresh_token=done.refresh_token), e.db)
    assert decode_token(again.access_token)["mfa"] is True

    # Next sign-in: no QR, the same code can't be used twice, a backup code works once.
    nxt = _login(e, e.boss)
    assert nxt.mfa_required and not nxt.mfa_setup and not nxt.mfa_qr_svg
    with pytest.raises(HTTPException):
        _verify(e, nxt.mfa_token, _now_code(e.boss))     # same 30 s step already used
    code = done.backup_codes[0]
    assert _verify(e, nxt.mfa_token, code.upper()).access_token
    with pytest.raises(HTTPException):
        _verify(e, _login(e, e.boss).mfa_token, code)
    assert len(e.boss.mfa_backup_codes) == mfa.BACKUP_COUNT - 1


def test_token_without_code_refused(e):
    from app.core.security import create_access_token
    payload = decode_token(create_access_token({"sub": str(e.boss.id)}))
    assert signed_out(payload, e.boss)                      # super_admin without the code
    assert not signed_out(decode_token(create_access_token({"sub": str(e.agent.id)})), e.agent)


def test_too_many_wrong_codes_needs_password_again(e):
    t = _login(e, e.boss).mfa_token
    wrong = "123456" if _now_code(e.boss) != "123456" else "654321"
    for _ in range(mfa.MAX_WRONG - 1):
        with pytest.raises(HTTPException) as x:
            _verify(e, t, wrong)
        assert x.value.status_code == 400
    with pytest.raises(HTTPException) as x:
        _verify(e, t, wrong)
    assert x.value.status_code == 401
    time.sleep(0.01)
    with pytest.raises(HTTPException) as x:
        _verify(e, t, _now_code(e.boss))                    # the old ticket is spent
    assert x.value.status_code == 401
    assert _verify(e, _login(e, e.boss).mfa_token, _now_code(e.boss)).access_token


def test_admin_reset_means_setup_again(e):
    first = _login(e, e.boss)
    _verify(e, first.mfa_token, _now_code(e.boss))
    mfa.reset(e.boss)
    e.db.commit()
    assert _login(e, e.boss).mfa_setup
