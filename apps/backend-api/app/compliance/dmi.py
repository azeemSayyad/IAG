"""DMI auto-fill forms (owner's spec "DMI Auto-Fill Buttons on the Deal Sheet", 2026-12-16).

Three of IAG's own blank letters (dmi_templates/*.pdf = pages 3-5 of the spec) are
filled from a saved deal and sent as a download; the agent uploads it to the DMI in
HealthSherpa. The values are drawn onto the template page and merged into it, so the
result is flat (no form fields) and looks exactly like the blank, filled in.

Where each value comes from (spec table, page 1):
  First / Last name, DOB ...... the deal (one deal = one person)
  Case / Application number ... deals.ffm_id; Marketplace Member ID = the same number
  SSN (last 4) ................ deals.customer_ssn, else dmi_ssn_last4 (pop-up, kept)
  Coverage year ............... year of deals.effective_date (saved value, edits included)
  Annual household income ..... dmi_income (pop-up, kept)
  Agent name / NPN / signature  the agent the deal is LOGGED UNDER, even when an admin
                                makes the form (user name, Agent.national_producer_number,
                                user_signatures)
  Date submitted / of statement today, Eastern
  Agency / phone .............. printed on the blank (Insurance Alliance Group, 866-663-6583)

Nothing is left half-filled: missing() lists what's absent and the download refuses.
Only the LAST 4 of an SSN ever goes on a PDF. Each download is recorded in
deal_dmi_forms (which form, who, when); the PDF itself is never stored.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from app.core.config import settings

TEMPLATES = Path(__file__).parent / "dmi_templates"


@dataclass(frozen=True)
class Form:
    key: str
    title: str
    file_word: str              # DMI_<file_word>_Last_First_<year>.pdf
    template: str
    fields: dict                # field -> (x, label_y) of its label on the blank
    signature: tuple            # (label_x, label_y) of "Signature"
    asks_income: bool = False
    asks_ssn: bool = False


FORMS = {
    "income": Form(
        "income", "Income Verification", "Income", "income.pdf",
        {"first_name": (82.9, 654.4), "last_name": (316.9, 654.4), "dob": (82.9, 597.6),
         "case_number": (238.9, 597.6), "coverage_year": (394.9, 597.6),
         "agent_name": (82.9, 293.8), "npn": (316.9, 293.8), "date": (316.9, 237.5)},
        (82.9, 237.5), asks_income=True),
    "loss_of_coverage": Form(
        "loss_of_coverage", "Loss of Coverage", "LossOfCoverage", "loss_of_coverage.pdf",
        {"first_name": (82.9, 654.4), "last_name": (316.9, 654.4), "dob": (82.9, 594.5),
         "case_number": (238.9, 594.5), "coverage_year": (394.9, 594.5),
         "statement_date": (77.5, 376.9),
         "agent_name": (82.9, 298.1), "npn": (316.9, 298.1), "date": (316.9, 241.9)},
        (82.9, 241.9)),
    "medicare_medicaid": Form(
        "medicare_medicaid", "Medicare & Medicaid", "MedicareMedicaid", "medicare_medicaid.pdf",
        {"first_name": (82.9, 654.4), "last_name": (316.9, 654.4), "dob": (82.9, 598.1),
         "ssn_last4": (238.9, 598.1), "case_number": (394.9, 598.1),
         "member_id": (82.9, 528.9), "coverage_year": (316.9, 528.9),
         "agent_name": (82.9, 306.6), "npn": (316.9, 306.6), "date": (316.9, 250.3)},
        (82.9, 250.3), asks_ssn=True),
}

# Income Verification: the amount goes on the "of ____________ accurately" blank.
_INCOME_BLANK = (449.5, 501.6)        # centre x, baseline y
_VALUE_DROP = 13.0                    # value baseline sits this far under its label

LABELS = {
    "first_name": "First name", "last_name": "Last name", "dob": "Date of birth",
    "case_number": "FFM ID", "member_id": "FFM ID", "ssn_last4": "SSN (last 4)",
    "coverage_year": "Effective date (coverage year)", "income": "Annual household income",
    "agent_name": "Agent name", "npn": "Agent NPN", "signature": "Agent signature",
}
# What the agent can fill in from the DMI pop-ups (everything else = fix the deal / profile).
ASKABLE = ("income", "ssn_last4", "dob")


# ── values ────────────────────────────────────────────────────────────────────

def today_et() -> date:
    return datetime.now(ZoneInfo(settings.AGENT_TZ)).date()


def names(deal) -> tuple[str, str]:
    first = (deal.customer_first_name or "").strip()
    last = (deal.customer_last_name or "").strip()
    if first or last:
        return first, last
    parts = (deal.customer_name or "").split()
    if len(parts) < 2:
        return (parts[0] if parts else ""), ""
    return " ".join(parts[:-1]), parts[-1]


def parse_dob(value) -> Optional[date]:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        if "/" in s:
            mm, dd, yy = s.split("/")
            return date(int(yy), int(mm), int(dd))
        return date.fromisoformat(s[:10])
    except (ValueError, TypeError):
        return None


def ssn_last4(deal) -> str:
    digits = re.sub(r"\D", "", deal.customer_ssn or "")
    if len(digits) >= 4:
        return digits[-4:]
    return deal.dmi_ssn_last4 or ""


def owner(db, deal):
    """(user, agent) the deal is logged under."""
    from app.models.agent import Agent
    from app.models.user import User
    agent = db.query(Agent).filter(Agent.id == deal.agent_id).first()
    user = db.query(User).filter(User.id == agent.user_id).first() if agent else None
    return user, agent


def signature_of(db, user_id):
    from app.models.compliance import UserSignature
    if not user_id:
        return None
    return db.query(UserSignature).filter(UserSignature.user_id == user_id).first()


def values(db, deal) -> dict:
    first, last = names(deal)
    dob = parse_dob(deal.customer_dob)
    user, agent = owner(db, deal)
    sig = signature_of(db, user.id if user else None)
    ffm = (deal.ffm_id or "").strip()
    return {
        "first_name": first, "last_name": last,
        "dob": dob.strftime("%m/%d/%Y") if dob else "",
        "case_number": ffm, "member_id": ffm,
        "ssn_last4": ssn_last4(deal),
        "coverage_year": str(deal.effective_date.year) if deal.effective_date else "",
        "income": f"${deal.dmi_income:,}" if deal.dmi_income else "",
        "agent_name": (f"{user.first_name or ''} {user.last_name or ''}".strip() if user else ""),
        "npn": ((agent.national_producer_number or "").strip() if agent else ""),
        "signature": sig.png if sig else None,
        "date": today_et().strftime("%m/%d/%Y"),
        "statement_date": today_et().strftime("%m/%d/%Y"),
    }


def needed(form: Form) -> list[str]:
    keys = [k for k in form.fields if k not in ("date", "statement_date")] + ["signature"]
    if form.asks_income:
        keys.append("income")
    return keys


def missing(form: Form, vals: dict) -> list[str]:
    return [k for k in needed(form) if not vals.get(k)]


def file_name(form: Form, vals: dict) -> str:
    def clean(s):
        return re.sub(r"[^A-Za-z0-9]+", "", s or "") or "Client"
    return f"DMI_{form.file_word}_{clean(vals['last_name'])}_{clean(vals['first_name'])}_{vals['coverage_year']}.pdf"


# ── PDF ───────────────────────────────────────────────────────────────────────

def render(form: Form, vals: dict) -> bytes:
    """The blank template with every value drawn on and merged in (flat)."""
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    page = PdfReader(str(TEMPLATES / form.template)).pages[0]
    w, h = float(page.mediabox.width), float(page.mediabox.height)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(w, h))
    c.setFillColorRGB(0.06, 0.09, 0.16)
    c.setFont("Helvetica", 11)
    for key, (x, label_y) in form.fields.items():
        c.drawString(x, label_y - _VALUE_DROP, str(vals.get(key) or ""))
    if form.asks_income:
        c.setFont("Helvetica-Bold", 10)
        c.drawCentredString(_INCOME_BLANK[0], _INCOME_BLANK[1], vals["income"])
    # Signature: right of the "Signature" label, resting on its line.
    sx, sy = form.signature
    img = ImageReader(io.BytesIO(vals["signature"]))
    iw, ih = img.getSize()
    box_w, box_h = 165.0, 30.0
    scale = min(box_w / iw, box_h / ih)
    c.drawImage(img, sx + 52, sy - 14, width=iw * scale, height=ih * scale, mask="auto")
    c.save()

    page.merge_page(PdfReader(io.BytesIO(buf.getvalue())).pages[0])
    out = PdfWriter()
    out.add_page(page)
    data = io.BytesIO()
    out.write(data)
    return data.getvalue()


# ── household + history ───────────────────────────────────────────────────────

def household(db, deal) -> list:
    """Everyone on the application, primary applicant (logged first) first."""
    from app.compliance import effective_date as eff
    return sorted(eff.household(db, deal), key=lambda d: (d.created_at, str(d.id)))


def record(db, deal, form: Form, user_id) -> None:
    from app.models.compliance import DealDmiForm
    db.add(DealDmiForm(tenant_id=deal.tenant_id, deal_id=deal.id, kind=form.key, created_by=user_id))


def history(db, deal_ids: list) -> list[dict]:
    from app.models.compliance import Deal, DealDmiForm
    from app.models.user import User
    rows = (db.query(DealDmiForm, User, Deal)
            .outerjoin(User, User.id == DealDmiForm.created_by)
            .join(Deal, Deal.id == DealDmiForm.deal_id)
            .filter(DealDmiForm.deal_id.in_(deal_ids))
            .order_by(DealDmiForm.created_at.desc()).limit(50).all())
    out = []
    for f, u, d in rows:
        first, last = names(d)
        out.append({"kind": f.kind, "title": FORMS[f.kind].title if f.kind in FORMS else f.kind,
                    "deal_id": str(d.id), "person": f"{first} {last}".strip(),
                    "by": (f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email) if u else "—",
                    "at": f.created_at.isoformat() if f.created_at else None})
    return out


# ── signature PNG check ───────────────────────────────────────────────────────

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SIGNATURE_MAX_BYTES = 300_000


def decode_png(data_url: str) -> bytes:
    import base64
    s = (data_url or "").strip()
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    try:
        raw = base64.b64decode(s, validate=True)
    except Exception:
        raise ValueError("The signature image could not be read.")
    if not raw.startswith(PNG_MAGIC):
        raise ValueError("The signature must be a PNG image.")
    if len(raw) > SIGNATURE_MAX_BYTES:
        raise ValueError("The signature image is too large.")
    return raw
