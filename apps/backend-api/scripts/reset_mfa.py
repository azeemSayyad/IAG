"""Turn off one person's two-step sign-in (lost phone, no backup codes, and no other
super_admin to press "Reset 2-step" in Settings → Users). They scan a new QR code
at their next sign-in.

    python scripts/reset_mfa.py someone@example.com
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from app.auth import mfa
from app.core.database import SessionLocal
from app.models.user import User


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python scripts/reset_mfa.py <email>")
    email = sys.argv[1].strip().lower()
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email, User.deleted_at.is_(None)).first()
        if not user:
            raise SystemExit(f"No user {email}")
        mfa.reset(user)
        db.commit()
        print(f"Two-step reset for {email}: they set it up again at their next sign-in.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
