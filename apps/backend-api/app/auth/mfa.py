"""Two-step sign-in for super_admin accounts (migration 101).

Password first, then a 6-digit code from an authenticator app (Google
Authenticator, Microsoft Authenticator, Authy, 1Password …) — standard TOTP,
RFC 6238: SHA-1, 6 digits, 30-second steps. No SMS: weaker, and it would spend
our 10DLC numbers.

- First sign-in after this ships: the login answers with a QR code to scan; the
  first correct code switches it on and shows 8 one-time backup codes.
- Access / refresh tokens issued after the code carry "mfa": True. A super_admin
  token without it is refused everywhere (core.security.signed_out) — so the
  deploy signs every super_admin out once, and promoting someone to super_admin
  sends them through set-up on their next request.
- Lost phone: a backup code, or another super_admin presses "Reset 2-step" in
  Settings → Users (POST /admin/users/{id}/mfa-reset), or
  scripts/reset_mfa.py <email> on the server.
- Production: always on. Elsewhere SUPER_ADMIN_MFA=false turns it off (tests).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import HTTPException, status
from jose import JWTError, jwt

from app.core.config import settings

ISSUER = "IAG Portal"
STEP = 30
DIGITS = 6
WINDOW = 1                 # accept the previous / next 30 s step too (clock drift)
TICKET_MINUTES = 5         # time to type the code after the password
MAX_WRONG = 5              # wrong codes in a row -> password again
BACKUP_COUNT = 8


def required(user) -> bool:
    if (getattr(user, "role", None) or "") != "super_admin":
        return False
    if (settings.APP_ENV or "").lower() == "production":
        return True
    return bool(settings.SUPER_ADMIN_MFA)


def missing(payload: dict, user) -> bool:
    """A super_admin token that never went through the code screen."""
    return required(user) and not payload.get("mfa")


def enabled(user) -> bool:
    return bool(user.mfa_enabled_at and user.mfa_secret_enc)


# ---- TOTP -----------------------------------------------------------------

def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def code_at(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    num = struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF
    return str(num % 10 ** DIGITS).zfill(DIGITS)


def match_step(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """The step this code belongs to, or None. A step already used never matches again."""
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
    n = qr.getModuleCount()
    quiet = 4
    full = n + 2 * quiet
    path = "".join(
        f"M{c + quiet} {r + quiet}h1v1h-1z"
        for r in range(n) for c in range(n) if qr.isDark(r, c)
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 {full} {full}" shape-rendering="crispEdges">'
        f'<rect width="{full}" height="{full}" fill="#fff"/><path d="{path}" fill="#000"/></svg>'
    )


# ---- backup codes -----------------------------------------------------------

def _hash(code: str) -> str:
    clean = "".join(ch for ch in (code or "").lower() if ch.isalnum())
    return hashlib.sha256(clean.encode()).hexdigest()


def new_backup_codes() -> tuple[list[str], list[str]]:
    """(codes to show once, hashes to store)."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["".join(secrets.choice(alphabet) for _ in range(4)) + "-" +
             "".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(BACKUP_COUNT)]
    return codes, [_hash(c) for c in codes]


def use_backup_code(user, code: str) -> bool:
    hashes = list(user.mfa_backup_codes or [])
    h = _hash(code)
    for stored in hashes:
        if hmac.compare_digest(stored, h):
            hashes.remove(stored)
            user.mfa_backup_codes = hashes   # new list = SQLAlchemy sees the change
            return True
    return False


# ---- the ticket between the password and the code ---------------------------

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


def reset(user) -> None:
    """Turn two-step off for this person: they set it up again at their next sign-in."""
    user.mfa_secret_enc = None
    user.mfa_enabled_at = None
    user.mfa_last_step = None
    user.mfa_backup_codes = None
    user.mfa_failed = 0
    user.mfa_reset_at = datetime.now(timezone.utc)
