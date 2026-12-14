"""Second sign-in step (migrations 101 + 103).

- super_admin (Stan, 2026-12-14): a 6-digit code TEXTED to their phone
  (users.preferences.personal_phone, Settings → Users → Sign-in phone).
- dev (our developer is outside the US — US texting can't reach him): an
  AUTHENTICATOR APP only (TOTP, RFC 6238: QR code at first sign-in, then the
  app's 6-digit code). No backup codes; lost phone = scripts/login_code.py
  <email> --reset-app, then a new QR code at the next sign-in.
- Everyone else: password only.

Texted code:
- Lives 10 minutes, works once; a new sign-in replaces it (not texted again within
  30 s). Stored encrypted (not hashed) so a developer can read it out.
- Sending: the provider chosen in Settings → Texting first, then the other one
  (Telnyx / Engage Cloud via sms_gateway.send). This is the ONE place that falls
  back between providers on purpose — campaigns never do. Login codes skip
  Pause sending, the daily cap and DNC: they go to our own admin.
- No phone on file, or no provider could send = the page says "contact the
  developer"; the developer runs scripts/login_code.py <email> (shows the
  current code; --phone sets the number).

Both: 5 wrong codes = password again. Tokens issued after the code carry
"mfa": True; a super_admin / dev token without it is refused everywhere
(core.security.signed_out). Production: always on. Elsewhere SUPER_ADMIN_MFA=false
turns it off (tests). Outside production a simulated text prints the code to the log.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import struct
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import HTTPException, status
from jose import JWTError, jwt

from app.core.config import settings
from app.security.encryption import decrypt_value, encrypt_value

log = logging.getLogger(__name__)

DIGITS = 6
CODE_MINUTES = 10          # how long a texted code works
TICKET_MINUTES = 30        # the code screen stays open (time for the developer to help)
MAX_WRONG = 5              # wrong codes in a row -> password again
RESEND_SECONDS = 30        # a new sign-in can't text again sooner than this


class NotSent(Exception):
    pass


SMS = "sms"     # super_admin
APP = "app"     # dev
_METHODS = {"super_admin": SMS, "dev": APP}


def method(user) -> str | None:
    """How this person proves it's them after the password: "sms", "app" or None."""
    m = _METHODS.get(getattr(user, "role", None) or "")
    if m is None:
        return None
    if _production():
        return m
    return m if settings.SUPER_ADMIN_MFA else None


def required(user) -> bool:
    return method(user) is not None


def _production() -> bool:
    return (settings.APP_ENV or "").lower() == "production"


def missing(payload: dict, user) -> bool:
    """A super_admin / dev token that never went through the code screen."""
    return required(user) and not payload.get("mfa")


# ---- authenticator app (dev) -------------------------------------------------------

ISSUER = "IAG Portal"
STEP = 30
WINDOW = 1                 # also the previous / next 30 s step (clock drift)


def app_enabled(user) -> bool:
    return bool(user.mfa_enabled_at and user.mfa_secret_enc)


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def code_at(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    num = struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF
    return str(num % 10 ** DIGITS).zfill(DIGITS)


def match_step(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """The 30 s step this app code belongs to, or None. A step already used never matches again."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != DIGITS:
        return None
    cur = int((now if now is not None else time.time()) // STEP)
    for step in range(cur - WINDOW, cur + WINDOW + 1):
        if last_step is not None and step <= last_step:
            continue
        if hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def otpauth_uri(email: str, secret: str) -> str:
    label = quote(f"{ISSUER}:{email}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}&digits={DIGITS}&period={STEP}"


def qr_svg(text: str, size: int = 200) -> str:
    """A small black-on-white SVG QR code (reportlab's encoder, already a dependency)."""
    from reportlab.graphics.barcode import qrencoder as q

    qr = q.QRCode(None, q.QRErrorCorrectLevel.M)
    qr.addData(text)
    qr.make()
    n, quiet = qr.getModuleCount(), 4
    full = n + 2 * quiet
    path = "".join(f"M{c + quiet} {r + quiet}h1v1h-1z"
                   for r in range(n) for c in range(n) if qr.isDark(r, c))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
            f'viewBox="0 0 {full} {full}" shape-rendering="crispEdges">'
            f'<rect width="{full}" height="{full}" fill="#fff"/><path d="{path}" fill="#000"/></svg>')


def start_app_setup(user) -> str:
    """A fresh key to scan; not on until the first correct code."""
    secret = new_secret()
    user.mfa_secret_enc = encrypt_value(secret)
    user.mfa_enabled_at = None
    user.mfa_last_step = None
    return secret


def check_app(user, typed: str) -> bool:
    """Right app code: records the step (a code works once) and switches the app on."""
    if not user.mfa_secret_enc:
        return False
    step = match_step(decrypt_value(user.mfa_secret_enc), typed, user.mfa_last_step)
    if step is None:
        return False
    user.mfa_last_step = step
    if not user.mfa_enabled_at:
        user.mfa_enabled_at = datetime.now(timezone.utc)
    return True


def reset_app(user) -> None:
    user.mfa_secret_enc = None
    user.mfa_enabled_at = None
    user.mfa_last_step = None
    user.mfa_failed = 0
    user.mfa_reset_at = datetime.now(timezone.utc)


# ---- phone --------------------------------------------------------------------

def phone_of(user) -> str | None:
    from app.voice_dialer.replies import normalize_phone

    prefs = user.preferences if isinstance(user.preferences, dict) else {}
    return normalize_phone(prefs.get("personal_phone"))


def masked(phone: str) -> str:
    return "•••-•••-" + phone[-4:]


# ---- texted code (super_admin) -------------------------------------------------------------------

def new_code(user, minutes: int = CODE_MINUTES) -> str:
    code = "".join(secrets.choice("0123456789") for _ in range(DIGITS))
    user.mfa_code_enc = encrypt_value(code)
    user.mfa_code_expires_at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    user.mfa_failed = 0
    return code


def current_code(user) -> str | None:
    if not user.mfa_code_enc or not user.mfa_code_expires_at:
        return None
    if user.mfa_code_expires_at <= datetime.now(timezone.utc):
        return None
    return decrypt_value(user.mfa_code_enc)


def check_code(user, typed: str) -> bool:
    code = current_code(user)
    typed = "".join(ch for ch in (typed or "") if ch.isdigit())
    return bool(code) and len(typed) == DIGITS and hmac.compare_digest(code, typed)


def clear_code(user) -> None:
    user.mfa_code_enc = None
    user.mfa_code_expires_at = None
    user.mfa_failed = 0


def wait_seconds(user) -> int:
    """Seconds before another code may be texted (0 = now)."""
    at = user.mfa_code_sent_at
    if at is None:
        return 0
    left = RESEND_SECONDS - (datetime.now(timezone.utc) - at).total_seconds()
    return max(0, int(left + 0.999))


# ---- sending, with fallback between texting providers -----------------------------

def _order(db, tenant_id) -> list[str]:
    from app.voice_dialer import sms_gateway as gw

    try:
        first = gw.active(db, tenant_id)
    except Exception:  # settings row unreadable: still try every provider
        first = gw.TELNYX
    return [first] + [p for p in gw.PROVIDERS if p != first]


def send_code(db, user, phone: str, code: str) -> str:
    """Text the code. Returns the provider that took it; raises NotSent when none could."""
    from app.voice_dialer import sms_gateway as gw

    text = f"IAG Portal sign-in code: {code}. It expires in {CODE_MINUTES} minutes. Never share it."
    problems = []
    for p in _order(db, user.tenant_id):
        if not gw.provider_ready(p):
            problems.append(f"{gw.LABELS[p]}: not set up")
            continue
        nums = [n for n in gw.provider_numbers(p) if gw.provider_for(n) == p]
        if not nums:
            problems.append(f"{gw.LABELS[p]}: no sending number")
            continue
        try:
            sent = gw.send(from_=nums[0], to=phone, text=text)
        except Exception as exc:  # SendError or anything unexpected: try the next one
            problems.append(f"{gw.LABELS[p]}: {exc}")
            continue
        user.mfa_code_sent_at = datetime.now(timezone.utc)
        if sent.simulated and not _production():
            log.warning("Sign-in code for %s (simulated %s text, not delivered): %s",
                        user.email, gw.LABELS[p], code)
        return sent.provider
    log.error("Sign-in code for %s could not be texted: %s", user.email, "; ".join(problems))
    raise NotSent("; ".join(problems))


# ---- the ticket between the password and the code ---------------------------------

def ticket(user) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": str(user.id), "type": "mfa", "iat": time.time(),
         "exp": now + timedelta(minutes=TICKET_MINUTES)},
        settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM,
    )


def read_ticket(token: str) -> dict:
    try:
        payload = jwt.decode(token or "", settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        payload = {}
    if payload.get("type") != "mfa" or not payload.get("sub"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="This sign-in expired. Enter your password again.")
    return payload


def ticket_spent(payload: dict, user) -> bool:
    at = user.mfa_reset_at
    return at is not None and float(payload.get("iat") or 0) < at.timestamp()
