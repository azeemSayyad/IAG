"""Developer help with the second sign-in step (app/auth/mfa.py).

super_admin — they can't get their texted code:

Show the code they are waiting for (they have just entered their password and are
on the code screen); it is kept valid 10 more minutes:

    python scripts/login_code.py someone@example.com

Set (or fix) the phone their codes are texted to:

    python scripts/login_code.py someone@example.com --phone "+1 561 555 0123"

Give the code only to the person themselves (call them back on a number you know).

dev — lost the phone with the authenticator app: turn it off; they scan a new QR
code at their next sign-in:

    python scripts/login_code.py dev@example.com --reset-app
"""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from app.auth import mfa
from app.core.audit import log_audit_event
from app.core.database import SessionLocal
from app.models.user import User
from app.voice_dialer.replies import normalize_phone


def main() -> None:
    args = sys.argv[1:]
    ok = (len(args) == 1 or (len(args) == 2 and args[1] == "--reset-app")
          or (len(args) == 3 and args[1] == "--phone"))
    if not ok:
        raise SystemExit(__doc__)
    email = args[0].strip().lower()
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email, User.deleted_at.is_(None)).first()
        if not user:
            raise SystemExit(f"No user {email}")

        if len(args) == 2:
            mfa.reset_app(user)
            db.commit()
            log_audit_event(tenant_id=str(user.tenant_id), action="mfa_app_reset", resource_type="user",
                            resource_id=str(user.id), details={"by": "scripts/login_code.py"})
            print(f"{email}: authenticator app reset — they scan a new QR code at their next sign-in.")
            return

        if len(args) == 3:
            phone = normalize_phone(args[2])
            if not phone:
                raise SystemExit(f"Not a US phone number: {args[2]}")
            prefs = dict(user.preferences) if isinstance(user.preferences, dict) else {}
            prefs["personal_phone"] = phone
            user.preferences = prefs
            db.commit()
            log_audit_event(tenant_id=str(user.tenant_id), action="set_personal_phone", resource_type="user",
                            resource_id=str(user.id), details={"last4": phone[-4:], "by": "scripts/login_code.py"})
            print(f"{email}: sign-in codes now go to {mfa.masked(phone)}.")
            return

        code = mfa.current_code(user)
        if not code:
            raise SystemExit(f"{email} has no code waiting. Ask them to enter their password first, then run this again.")
        user.mfa_code_expires_at = datetime.now(timezone.utc) + timedelta(minutes=mfa.CODE_MINUTES)
        db.commit()
        log_audit_event(tenant_id=str(user.tenant_id), user_id=str(user.id), action="mfa_code_read_by_developer",
                        resource_type="user", resource_id=str(user.id))
        print(f"Sign-in code for {email}: {code}  (valid {mfa.CODE_MINUTES} minutes; works once)")
    finally:
        db.close()


if __name__ == "__main__":
    main()
