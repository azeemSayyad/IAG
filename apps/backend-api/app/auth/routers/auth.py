from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_role
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
    create_refresh_token,
    create_password_reset_token,
    decode_password_reset_token,
    check_signed_out,
    decode_token,
    get_current_user,
    check_account_lockout,
    record_failed_login,
    reset_failed_login,
)
from app.models.user import User
from app.models.tenant import Tenant
from app.core.audit import log_login, log_create
from typing import Optional
from pydantic import BaseModel
from app.auth.avatar import store_avatar, clear_avatar, migrate_inline_avatar, user_response
from app.auth import mfa
from app.core.audit import log_audit_event
from app.schemas.auth import (
    LoginRequest,
    RegisterRequest,
    TokenResponse,
    RefreshRequest,
    PasswordResetRequest,
    PasswordResetConfirm,
    ChangePasswordRequest,
    UserResponse,
)


class UpdateProfileRequest(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    preferences: Optional[dict] = None
    avatar_url: Optional[str] = None  # image data URL, uploaded to S3 ("" clears it)

class LoginResponse(BaseModel):
    """Tokens — or, for a super_admin, the two-step code screen (app/auth/mfa.py)."""
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    mfa_required: bool = False
    mfa_token: Optional[str] = None       # short ticket for POST /auth/mfa/verify
    mfa_method: Optional[str] = None      # "sms" (super_admin) | "app" (dev)
    mfa_phone: Optional[str] = None       # sms: "•••-•••-4653", where the code went
    mfa_sent: bool = False                # sms: False = no provider could text it -> contact the developer
    mfa_setup: bool = False               # app: first time — scan the QR code
    mfa_secret: Optional[str] = None      # app: the key to type in if they can't scan
    mfa_qr_svg: Optional[str] = None


class MfaVerifyRequest(BaseModel):
    mfa_token: str
    code: str


router = APIRouter(prefix="/auth", tags=["auth"])


def _tokens(user: User, mfa_passed: bool = False) -> dict:
    token_data = {"sub": str(user.id), "tenant_id": str(user.tenant_id), "role": user.role}
    if mfa_passed:
        token_data["mfa"] = True
    return {
        "access_token": create_access_token(token_data),
        "refresh_token": create_refresh_token(token_data),
    }


def _normalise_email(value: str | None) -> str:
    """Emails are STORED lowercased (bootstrap_admin + admin create-user both
    call .lower()), so every lookup must lower-case too. Without this a user
    who types "Admin@iag.com" — or whose browser autofill capitalises the first
    letter — gets "Invalid credentials" for a password that is perfectly correct.
    """
    return (value or "").strip().lower()

# Self-service signup is CLOSED. This route used to be fully unauthenticated and
# handed anyone on the internet a brand-new tenant plus a tenant_admin account on
# it — a public admin-account factory the moment the API has a domain. Nothing in
# the portal calls it; real accounts are created by an existing admin through
# POST /admin/users, and the very first one by scripts/bootstrap_admin.py.
#
# It is gated to "dev" rather than deleted so the tenant-provisioning logic stays
# available for onboarding a new tenant, and so existing tests keep a way in.
@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
def register(
    request: RegisterRequest,
    db: Session = Depends(get_db),
    _: User = Depends(require_role("dev")),
):
    # Check if email already exists
    email = _normalise_email(request.email)
    existing = db.query(User).filter(User.email == email).first()
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")

    # Create tenant
    tenant = Tenant(name=request.company_name)
    db.add(tenant)
    db.flush()

    # Create user as tenant_admin
    user = User(
        tenant_id=tenant.id,
        email=email,
        password_hash=hash_password(request.password),
        first_name=request.first_name,
        last_name=request.last_name,
        role="tenant_admin",
        status="active",
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    # Audit log
    log_create(
        tenant_id=str(tenant.id),
        user_id=str(user.id),
        resource_type="user",
        resource_id=str(user.id),
        details={"action": "register", "company": request.company_name},
    )

    token_data = {"sub": str(user.id), "tenant_id": str(user.tenant_id), "role": user.role}
    return TokenResponse(
        access_token=create_access_token(token_data),
        refresh_token=create_refresh_token(token_data),
    )


@router.post("/login", response_model=LoginResponse)
def login(request: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(
        User.email == _normalise_email(request.email), User.deleted_at.is_(None)
    ).first()
    if not user or not verify_password(request.password, user.password_hash):
        if user:
            record_failed_login(user, db)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    # Account lockout disabled per product decision — no auto-lock after failed
    # attempts. A successful login still resets the failed-attempt counter below.
    # check_account_lockout(user)

    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account inactive")

    # Reset failed attempts on successful login
    reset_failed_login(user, db)

    # super_admin (texted code) / dev (authenticator app): a second step comes next.
    if mfa.method(user) == mfa.SMS:
        return _start_code(db, user)
    if mfa.method(user) == mfa.APP:
        return _start_app(db, user)

    user.last_login_at = datetime.now(timezone.utc)
    db.commit()

    # Audit log
    log_login(tenant_id=str(user.tenant_id), user_id=str(user.id))

    return LoginResponse(**_tokens(user))


_DEV_HELP = "Please contact the developer for help signing in."


def _start_app(db: Session, user: User) -> LoginResponse:
    """dev: the authenticator app's code; the first time, a QR code to scan."""
    out = LoginResponse(mfa_required=True, mfa_method=mfa.APP, mfa_token=mfa.ticket(user))
    if not mfa.app_enabled(user):
        secret = mfa.start_app_setup(user)
        out.mfa_setup = True
        out.mfa_secret = secret
        out.mfa_qr_svg = mfa.qr_svg(mfa.otpauth_uri(user.email, secret))
    db.commit()
    return out


def _start_code(db: Session, user: User) -> LoginResponse:
    """Text a fresh sign-in code (app/auth/mfa.py). No phone on file = 403 with the
    developer note; no provider could send = the code screen with mfa_sent False
    (the developer reads the code out with scripts/login_code.py)."""
    phone = mfa.phone_of(user)
    if not phone:
        db.commit()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="No phone number is on your account for the sign-in code. " + _DEV_HELP)
    out = LoginResponse(mfa_required=True, mfa_method=mfa.SMS, mfa_token=mfa.ticket(user),
                        mfa_phone=mfa.masked(phone))
    if mfa.current_code(user) and mfa.wait_seconds(user) > 0:
        out.mfa_sent = True                      # texted moments ago: keep that code
        db.commit()
        return out
    code = mfa.new_code(user)
    try:
        mfa.send_code(db, user, phone, code)
        out.mfa_sent = True
    except mfa.NotSent as exc:
        log_audit_event(tenant_id=str(user.tenant_id), user_id=str(user.id), action="mfa_code_not_sent",
                        resource_type="user", resource_id=str(user.id), details={"why": str(exc)[:500]})
    db.commit()
    return out


@router.post("/mfa/verify", response_model=LoginResponse)
def mfa_verify(request: MfaVerifyRequest, db: Session = Depends(get_db)):
    """The texted code (super_admin) or the authenticator app's code (dev), after the password."""
    ticket = mfa.read_ticket(request.mfa_token)
    user = db.query(User).filter(User.id == ticket["sub"], User.deleted_at.is_(None)).first()
    if not user or user.status != "active":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="This sign-in expired. Enter your password again.")
    if mfa.ticket_spent(ticket, user):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Too many wrong codes. Enter your password again.")
    how = mfa.method(user)
    if how is None:                              # role changed since the password: just sign in
        ok = True
    elif how == mfa.APP:
        if not user.mfa_secret_enc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="This sign-in expired. Enter your password again.")
        ok = mfa.check_app(user, request.code)
    else:
        if not mfa.current_code(user):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="The code expired. Enter your password again for a new one.")
        ok = mfa.check_code(user, request.code)

    if not ok:
        user.mfa_failed = (user.mfa_failed or 0) + 1
        if user.mfa_failed >= mfa.MAX_WRONG:
            # This code and every open code screen for this person are spent.
            mfa.clear_code(user)
            user.mfa_reset_at = datetime.now(timezone.utc)
            db.commit()
            log_audit_event(tenant_id=str(user.tenant_id), user_id=str(user.id),
                            action="mfa_too_many_wrong", resource_type="user", resource_id=str(user.id))
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="Too many wrong codes. Enter your password again.")
        db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="That code didn't work. Use the newest code in your app."
                            if how == mfa.APP else "That code didn't work. Check the text and try again.")

    mfa.clear_code(user)                         # a code works once
    user.last_login_at = datetime.now(timezone.utc)
    db.commit()
    log_login(tenant_id=str(user.tenant_id), user_id=str(user.id))
    return LoginResponse(**_tokens(user, mfa_passed=True))


@router.post("/refresh", response_model=TokenResponse)
def refresh_token(request: RefreshRequest, db: Session = Depends(get_db)):
    payload = decode_token(request.refresh_token)
    if payload.get("type") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    user_id = payload.get("sub")
    user = db.query(User).filter(User.id == user_id, User.deleted_at.is_(None)).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    # An admin signed them out (Agents page): the refresh token dies too.
    check_signed_out(payload, user)

    # Keep the two-step mark (a super_admin refresh token without it was refused above).
    return TokenResponse(**_tokens(user, mfa_passed=bool(payload.get("mfa"))))


@router.post("/password-reset-request")
def request_password_reset(request: PasswordResetRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(
        User.email == _normalise_email(request.email), User.deleted_at.is_(None)
    ).first()
    # Always return success to prevent email enumeration
    if user:
        reset_token = create_password_reset_token(user.email)
        # In production: send email with reset_token
        # For now: log it
        print(f"Password reset token for {user.email}: {reset_token}")
    return {"message": "If the email exists, a reset link has been sent."}


@router.post("/password-reset-confirm")
def confirm_password_reset(request: PasswordResetConfirm, db: Session = Depends(get_db)):
    email = _normalise_email(decode_password_reset_token(request.token))
    user = db.query(User).filter(User.email == email, User.deleted_at.is_(None)).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid reset token")

    user.password_hash = hash_password(request.new_password)
    user.failed_login_attempts = 0
    user.locked_until = None
    db.commit()

    return {"message": "Password reset successfully."}


@router.post("/change-password")
def change_password(
    request: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(request.current_password, current_user.password_hash):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect")

    current_user.password_hash = hash_password(request.new_password)
    db.commit()

    return {"message": "Password changed successfully."}


@router.get("/me", response_model=UserResponse)
def get_me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Photos saved before S3 storage existed live inline on the row; move them
    # over the first time the user is seen (no-op once S3 is configured and done).
    if migrate_inline_avatar(current_user):
        db.commit()
        db.refresh(current_user)
    return user_response(current_user)


@router.patch("/me", response_model=UserResponse)
def update_profile(
    request: UpdateProfileRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if request.first_name is not None:
        current_user.first_name = request.first_name
    if request.last_name is not None:
        current_user.last_name = request.last_name
    if request.preferences is not None:
        prefs = dict(request.preferences)
        # The personal phone is set by an admin (it is where a super_admin's sign-in
        # code is texted): a profile save never changes or drops it.
        old = current_user.preferences if isinstance(current_user.preferences, dict) else {}
        prefs.pop("personal_phone", None)
        if old.get("personal_phone"):
            prefs["personal_phone"] = old["personal_phone"]
        current_user.preferences = prefs
    if request.avatar_url is not None:
        if request.avatar_url.strip() == "":
            clear_avatar(current_user)                # allow removing the photo
        else:
            # The frontend resizes to a small square and sends a data URL; the
            # bytes go to S3 (same bucket as training videos / consent forms)
            # and only the object key is kept on the row. See app/auth/avatar.py.
            store_avatar(current_user, request.avatar_url)
    db.commit()
    db.refresh(current_user)
    return user_response(current_user)


@router.post("/logout")
def logout(current_user: User = Depends(get_current_user)):
    # In a production system, you'd blacklist the token in Redis
    return {"message": "Logged out successfully."}
