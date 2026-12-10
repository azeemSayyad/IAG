"""Already sold = never called or texted again (Stan, 2026-12-05).

A number counts as sold when:
- a sale was logged for it (Log Sale, any person on the application: each
  person on it is a `deals` row with their own phone), not in Trash; or
- an agent marked a call / lead with it "Sale" (they may not have logged it yet).

Checked on Power Dialer upload, right before every Auto / Power Dialer dial, before
a pool lead is offered, and before an Auto Dialer campaign text is sent.
HealthSherpa campaigns don't use it: authorizing existing clients is their job.
Our own test phones (SOLD_CHECK_EXEMPT_NUMBERS) are never "sold".
"""
from sqlalchemy import func, literal_column
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.compliance import Deal
from app.models.sms import SmsLead, VoiceCallAttempt
from app.voice_dialer.replies import last10

CHUNK = 1000


def _deal_phone():
    """deals.customer_phone is free text, "(555) 123-4567": its last 10 digits.
    Written inline (not bound values) so it matches idx_deals_phone_last10 (migration 086)."""
    return func.right(func.regexp_replace(Deal.customer_phone, literal_column("'\\D'"), literal_column("''"),
                                          literal_column("'g'")), literal_column("10"))


def _stored_as(keys: list[str]) -> list[str]:
    return [prefix + k for k in keys for prefix in ("+1", "1", "")]


def exempt_keys() -> set[str]:
    """Last-10-digit keys of our test phones: never counted as sold."""
    return {k for k in (last10(n) for n in (settings.SOLD_CHECK_EXEMPT_NUMBERS or "").split(",")) if len(k) == 10}


def sold_numbers(db: Session, tenant_id, phones) -> set[str]:
    """The last-10-digit keys of these phones that are already sold."""
    skip = exempt_keys()
    keys = sorted({k for k in (last10(p) for p in phones if p) if len(k) == 10 and k not in skip})
    out: set[str] = set()
    for i in range(0, len(keys), CHUNK):
        part = keys[i:i + CHUNK]
        out |= {k for (k,) in db.query(_deal_phone()).filter(
            Deal.tenant_id == tenant_id, _deal_phone().in_(part)).distinct()}
        left = [k for k in part if k not in out]
        if not left:
            continue
        for table in (VoiceCallAttempt, SmsLead):
            out |= {last10(p) for (p,) in db.query(table.phone_number).filter(
                table.tenant_id == tenant_id, table.disposition == "SALE",
                table.phone_number.in_(_stored_as(left))).distinct()}
    return out


def is_sold(db: Session, tenant_id, phone: str | None) -> bool:
    return bool(phone) and bool(sold_numbers(db, tenant_id, [phone]))
