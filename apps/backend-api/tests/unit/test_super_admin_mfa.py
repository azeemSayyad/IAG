"""Second sign-in step (2026-12-14, migrations 101 + 103): texted code for super_admin,
authenticator app for dev. Local Postgres, rolled back; the texting gateway is faked."""
import base64
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth import mfa
from app.auth.routers import auth as r
from app.core.config import settings
from app.core.security import create_access_token, decode_token, hash_password, signed_out
from app.schemas.auth import LoginRequest
from app.voice_dialer import sms_gateway as gw


def test_who_needs_what(monkeypatch):
    monkeypatch.setattr(settings, "SUPER_ADMIN_MFA", False)
    assert not mfa.required(SimpleNamespace(role="super_admin"))
    monkeypatch.setattr(settings, "APP_ENV", "production")              # never off in production
    assert mfa.method(SimpleNamespace(role="super_admin")) == mfa.SMS
    assert mfa.method(SimpleNamespace(role="dev")) == mfa.APP
    for role in ("agent", "head", "tenant_admin", "manager"):
        assert not mfa.required(SimpleNamespace(role=role))


def test_totp_matches_rfc6238_vector():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert mfa.code_at(secret, 59 // 30) == "287082"                 # RFC 6238 appendix B, T = 59 s
    assert mfa.match_step(secret, "287 082", None, now=59) == 1
    assert mfa.match_step(secret, "287082", 1, now=59) is None         # a code works once
    assert mfa.qr_svg(mfa.otpauth_uri("a@b.c", secret)).startswith("<svg")


class FakeGateway:
    """Telnyx + Engage as the gateway sees them; `down` = providers whose send fails."""

    def __init__(self, monkeypatch, active="telnyx", ready=("telnyx", "engage"), down=()):
        self.sent, self.down = [], set(down)
        nums = {"telnyx": ["+15615550001"], "engage": ["+15615550002"]}
        monkeypatch.setattr(gw, "active", lambda db, tid: active)
        monkeypatch.setattr(gw, "provider_ready", lambda p: p in ready)
        monkeypatch.setattr(gw, "provider_numbers", lambda p: nums[p])
        monkeypatch.setattr(gw, "provider_for", lambda n: "engage" if n == nums["engage"][0] else "telnyx")

        def send(*, from_, to, text, webhook_url=None):
            p = gw.provider_for(from_)
            if p in self.down:
                raise gw.SendError(f"{p} refused", provider=p)
            self.sent.append((p, to, text))
            return gw.Sent(p, "id-" + uuid.uuid4().hex, False)

        monkeypatch.setattr(gw, "send", send)

    def last_code(self):
        return self.sent[-1][2].split("code: ")[1][:6]


@pytest.fixture
def e(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select mfa_code_enc from users limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres (migration 103) not available: {exc}")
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
                first_name="Stan", last_name="L", role="super_admin", status="active",
                preferences={"personal_phone": "(561) 398-4653"})
    agent = User(tenant_id=tenant.id, email=f"agent-{uuid.uuid4().hex[:8]}@t.test", password_hash=pw,
                 first_name="Amy", last_name="A", role="agent", status="active")
    dev = User(tenant_id=tenant.id, email=f"dev-{uuid.uuid4().hex[:8]}@t.test", password_hash=pw,
               first_name="Sayyad", last_name="A", role="dev", status="active",
               preferences={"personal_phone": "(561) 398-4653"})
    db.add_all([boss, agent, dev])
    db.commit()
    yield SimpleNamespace(db=db, boss=boss, agent=agent, dev=dev)
    db.close()
    trans.rollback()
    conn.close()


def _login(e, user):
    return r.login(LoginRequest(email=user.email, password="Secret123!"), e.db)


def _verify(e, ticket, code):
    return r.mfa_verify(r.MfaVerifyRequest(mfa_token=ticket, code=code), e.db)


def _wrong(code):
    return "000000" if code != "000000" else "111111"


def test_agent_signs_in_with_password_only(e, monkeypatch):
    gwf = FakeGateway(monkeypatch)
    out = _login(e, e.agent)
    assert out.access_token and not out.mfa_required and not gwf.sent


def test_code_texted_then_signed_in(e, monkeypatch):
    gwf = FakeGateway(monkeypatch)
    first = _login(e, e.boss)
    assert first.mfa_required and first.mfa_sent and not first.access_token
    assert first.mfa_phone.endswith("4653")
    assert gwf.sent[0][0] == "telnyx" and gwf.sent[0][1] == "+15613984653"
    code = gwf.last_code()
    assert code not in (e.boss.mfa_code_enc or "")                  # stored encrypted

    with pytest.raises(HTTPException) as bad:
        _verify(e, first.mfa_token, _wrong(code))
    assert bad.value.status_code == 400

    done = _verify(e, first.mfa_token, code)
    payload = decode_token(done.access_token)
    assert payload["mfa"] is True and not signed_out(payload, e.boss)
    again = r.refresh_token(r.RefreshRequest(refresh_token=done.refresh_token), e.db)
    assert decode_token(again.access_token)["mfa"] is True
    with pytest.raises(HTTPException):                               # a code works once
        _verify(e, first.mfa_token, code)


def test_falls_back_to_the_other_provider(e, monkeypatch):
    gwf = FakeGateway(monkeypatch, active="telnyx", down=("telnyx",))
    out = _login(e, e.boss)
    assert out.mfa_sent and [s[0] for s in gwf.sent] == ["engage"]
    assert _verify(e, out.mfa_token, gwf.last_code()).access_token


def test_no_provider_then_developer_reads_code(e, monkeypatch):
    FakeGateway(monkeypatch, ready=("telnyx",), down=("telnyx",))
    out = _login(e, e.boss)
    assert out.mfa_required and not out.mfa_sent                    # page: contact the developer
    code = mfa.current_code(e.boss)                                  # what scripts/login_code.py prints
    assert code and _verify(e, out.mfa_token, code).access_token


def test_no_phone_on_file(e, monkeypatch):
    FakeGateway(monkeypatch)
    e.boss.preferences = {}
    e.db.commit()
    with pytest.raises(HTTPException) as x:
        _login(e, e.boss)
    assert x.value.status_code == 403 and "developer" in x.value.detail


def test_resign_in_within_30s_does_not_text_again(e, monkeypatch):
    gwf = FakeGateway(monkeypatch)
    _login(e, e.boss)
    code = gwf.last_code()
    second = _login(e, e.boss)
    assert len(gwf.sent) == 1 and second.mfa_sent
    assert _verify(e, second.mfa_token, code).access_token


def test_expired_code_refused(e, monkeypatch):
    gwf = FakeGateway(monkeypatch)
    t = _login(e, e.boss).mfa_token
    e.boss.mfa_code_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    e.db.commit()
    with pytest.raises(HTTPException) as x:
        _verify(e, t, gwf.last_code())
    assert x.value.status_code == 401


def test_token_without_code_refused(e):
    assert signed_out(decode_token(create_access_token({"sub": str(e.boss.id)})), e.boss)
    assert not signed_out(decode_token(create_access_token({"sub": str(e.agent.id)})), e.agent)


def test_too_many_wrong_codes_needs_password_again(e, monkeypatch):
    gwf = FakeGateway(monkeypatch)
    t = _login(e, e.boss).mfa_token
    code = gwf.last_code()
    for _ in range(mfa.MAX_WRONG - 1):
        with pytest.raises(HTTPException) as x:
            _verify(e, t, _wrong(code))
        assert x.value.status_code == 400
    with pytest.raises(HTTPException) as x:
        _verify(e, t, _wrong(code))
    assert x.value.status_code == 401
    with pytest.raises(HTTPException) as x:
        _verify(e, t, code)                                          # spent
    assert x.value.status_code == 401


def test_profile_save_keeps_the_phone(e):
    r.update_profile(r.UpdateProfileRequest(preferences={"theme": "dark", "personal_phone": "+15550000000"}),
                     e.boss, e.db)
    assert e.boss.preferences == {"theme": "dark", "personal_phone": "(561) 398-4653"}


def _app_code(user):
    from app.security.encryption import decrypt_value
    return mfa.code_at(decrypt_value(user.mfa_secret_enc), int(time.time() // 30))


def test_dev_uses_the_authenticator_app_never_a_text(e, monkeypatch):
    gwf = FakeGateway(monkeypatch)
    first = _login(e, e.dev)
    assert first.mfa_method == "app" and first.mfa_setup and first.mfa_qr_svg and first.mfa_secret
    assert not gwf.sent                                              # never texted, phone or not
    assert e.dev.mfa_enabled_at is None
    with pytest.raises(HTTPException) as bad:
        _verify(e, first.mfa_token, _wrong(_app_code(e.dev)))
    assert bad.value.status_code == 400
    done = _verify(e, first.mfa_token, _app_code(e.dev))
    assert decode_token(done.access_token)["mfa"] is True and e.dev.mfa_enabled_at
    assert signed_out(decode_token(create_access_token({"sub": str(e.dev.id)})), e.dev)

    nxt = _login(e, e.dev)                                           # set up: no QR again
    assert nxt.mfa_method == "app" and not nxt.mfa_setup and not nxt.mfa_qr_svg
    with pytest.raises(HTTPException):
        _verify(e, nxt.mfa_token, _app_code(e.dev))                  # same 30 s step: used

    mfa.reset_app(e.dev)                                             # lost phone (script --reset-app)
    e.db.commit()
    assert _login(e, e.dev).mfa_setup


def test_dev_hidden_from_agents_page(e):
    from app.agents_admin.service import _users
    ids = {u.id for u in _users(e.db, e.boss.tenant_id, e.boss.id)}
    assert e.agent.id in ids and e.dev.id not in ids
