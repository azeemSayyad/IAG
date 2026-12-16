"""Carrier mix (CM) + AOR check at Log Sale (owner's spec, 2026-12-16; Stan's answers same day).

An admin uploads each agent's carrier mix as a CSV (state, carrier, sales_basis) from
the Agents page (CM button). When an ACA sale is logged, stamp() works out the AOR
the deal should show in HealthSherpa and saves it on the deal as `pending`:

  CM row for state + ACA carrier  ->  AOR
    HealthSherpa AOR                  "HealthSherpa referral - submitted by {name} (NPN: {npn})"
    Direct Appointment                "{name} (NPN: {npn})"
    Not available / not listed        not_on_cm: "{carrier} in {state} isn't on your carrier mix."
  No carrier mix uploaded         ->  the EAP box decides (checked = HealthSherpa referral)

The CM decides, not the EAP box. Name / NPN = the agent the deal is logged under.
Nothing is blocked: the sale is already saved. The agent must then answer one pop-up
per application (dmi.js): Yes -> confirmed; No -> review (red AOR REVIEW tag on All
Deals + bell alert to admins); Okay on the not-on-CM version -> not_on_cm (tag only,
no alert — Stan). Any answer unlocks the DMI forms. Sales with no ACA, and deals
logged before this, have no check (aor_status NULL) and their DMI forms are open.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Optional

# The ACA carrier dropdown on Add Deal (apps/frontendall/add-deal.html, prodTpl).
# A CM row must name one of these exactly, or no sale can ever match it.
ACA_CARRIERS = ["Health First", "Ambetter", "Oscar", "BCBS", "CareSource", "UHC", "WellPoint",
                "Anthem", "Christus", "Select Health"]

# Carrier mixes use the carriers' full names ("Blue Cross and Blue Shield of Texas"),
# the dropdown short ones ("BCBS"): a CM carrier counts as a dropdown carrier when it
# contains one of these words (first match wins — Anthem before the Blue Cross rule).
# The preview shows every mapping so the admin can check it before saving.
_ALIASES = [("health first", "Health First"), ("ambetter", "Ambetter"), ("oscar", "Oscar"),
            ("caresource", "CareSource"), ("unitedhealthcare", "UHC"), ("united healthcare", "UHC"),
            ("uhc", "UHC"), ("wellpoint", "WellPoint"), ("anthem", "Anthem"), ("blue cross", "BCBS"),
            ("blue shield", "BCBS"), ("bcbs", "BCBS"), ("christus", "Christus"), ("select health", "Select Health")]


def dropdown_carrier(name: str) -> Optional[str]:
    k = _key(name)
    exact = {_key(c): c for c in ACA_CARRIERS}.get(k)
    if exact:
        return exact
    for word, carrier in _ALIASES:
        if word in k:
            return carrier
    return None


HS, DIRECT, NA = "hs", "direct", "not_available"
BASIS_LABELS = {HS: "HealthSherpa AOR", DIRECT: "Direct Appointment", NA: "Not available"}
_BASIS_IN = {"healthsherpa aor": HS, "healthsherpa": HS, "direct appointment": DIRECT, "direct": DIRECT,
             "not available": NA, "n/a": NA, "na": NA}
_HEADERS = {"state": "state", "st": "state", "carrier": "carrier", "carrier name": "carrier",
            "sales_basis": "sales_basis", "sales basis": "sales_basis", "basis": "sales_basis"}

PENDING, CONFIRMED, REVIEW, NOT_ON_CM = "pending", "confirmed", "review", "not_on_cm"
MAX_ROWS = 2000
TEMPLATE = ("state,carrier,sales_basis\n"
            "TX,Oscar,HealthSherpa AOR\n"
            "TX,Ambetter,Not available\n"
            "FL,Health First,Direct Appointment\n")


def _key(s) -> str:
    return " ".join(str(s or "").split()).lower()


# ── CSV ───────────────────────────────────────────────────────────────────────

def parse_csv(data: bytes) -> dict:
    """{rows, errors, warnings}. errors block saving; warnings don't."""
    from app.schemas.compliance import VALID_US_STATES
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    reader = csv.reader(io.StringIO(text))
    head = next(reader, None)
    if not head:
        return {"rows": [], "errors": ["The file is empty."], "warnings": []}
    cols = {_HEADERS.get(_key(h)): i for i, h in enumerate(head) if _HEADERS.get(_key(h))}
    missing = [c for c in ("state", "carrier", "sales_basis") if c not in cols]
    if missing:
        return {"rows": [], "errors": ["Missing column(s): " + ", ".join(missing)
                                       + ". The first row must be: state, carrier, sales_basis."], "warnings": []}
    rows, errors, warnings, seen = [], [], [], {}
    for n, raw in enumerate(reader, start=2):
        if not any((c or "").strip() for c in raw):
            continue
        get = lambda c: (raw[cols[c]] if cols[c] < len(raw) else "").strip()
        state, carrier, basis_in = get("state").upper(), get("carrier"), get("sales_basis")
        problems = []
        if state not in VALID_US_STATES:
            problems.append(f'"{state or "(blank)"}" is not a US state code')
        basis = _BASIS_IN.get(_key(basis_in))
        if not basis:
            problems.append(f'sales_basis "{basis_in or "(blank)"}" must be HealthSherpa AOR, Direct Appointment or Not available')
        if not carrier:
            problems.append("carrier is blank")
        if problems:
            errors.append(f"Row {n}: " + "; ".join(problems))
            continue
        match = dropdown_carrier(carrier)
        if not match:
            warnings.append(f'Row {n}: "{carrier}" is not in the ACA carrier list on Add Deal, so no sale will match it.')
        k = (state, _key(match or carrier))
        first = seen.get(k)
        if first and first["sales_basis"] != basis:
            errors.append(f'Row {n}: "{carrier}" and row {first["row"]} ("{first["carrier_in_file"]}") are both '
                          f'{state} {match or carrier} with a different sales_basis.')
            continue
        row = {"state": state, "carrier": match or carrier, "carrier_in_file": carrier, "sales_basis": basis,
               "label": BASIS_LABELS[basis], "in_dropdown": bool(match), "row": n}
        seen.setdefault(k, row)                   # same answer twice is fine: the first one is used
        rows.append(row)
        if len(rows) > MAX_ROWS:
            errors.append(f"More than {MAX_ROWS} rows.")
            break
    if not rows and not errors:
        errors.append("No rows under the header.")
    return {"rows": rows, "errors": errors, "warnings": warnings}


def to_csv(rows: list) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["state", "carrier", "sales_basis"])
    for r in rows:
        w.writerow([r["state"], r.get("carrier_in_file") or r["carrier"],
                    BASIS_LABELS.get(r["sales_basis"], r["sales_basis"])])
    return out.getvalue()


# ── carrier mix versions ──────────────────────────────────────────────────────

def current(db, tenant_id, user_id):
    from app.models.compliance import AgentCarrierMix
    return (db.query(AgentCarrierMix)
            .filter(AgentCarrierMix.tenant_id == tenant_id, AgentCarrierMix.user_id == user_id)
            .order_by(AgentCarrierMix.uploaded_at.desc()).first())


def versions(db, tenant_id, user_id) -> list[dict]:
    from app.models.compliance import AgentCarrierMix
    from app.models.user import User
    rows = (db.query(AgentCarrierMix, User)
            .outerjoin(User, User.id == AgentCarrierMix.uploaded_by)
            .filter(AgentCarrierMix.tenant_id == tenant_id, AgentCarrierMix.user_id == user_id)
            .order_by(AgentCarrierMix.uploaded_at.desc()).all())
    return [{"id": str(m.id), "filename": m.filename, "rows": len(m.rows or []), "live": i == 0,
             "uploaded_at": m.uploaded_at.isoformat() if m.uploaded_at else None,
             "uploaded_by": (f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email) if u else None}
            for i, (m, u) in enumerate(rows)]


def save(db, tenant_id, user_id, rows, filename, by_user_id):
    from app.models.compliance import AgentCarrierMix
    m = AgentCarrierMix(tenant_id=tenant_id, user_id=user_id, filename=(filename or "")[:255] or None,
                        rows=[{"state": r["state"], "carrier": r["carrier"], "sales_basis": r["sales_basis"],
                               "carrier_in_file": r.get("carrier_in_file") or r["carrier"]}
                              for r in rows], uploaded_by=by_user_id)
    db.add(m)
    db.commit()
    return m


# ── the AOR for a deal ────────────────────────────────────────────────────────

def aca_carrier(deal) -> str:
    for p in deal.products or []:
        if _key(p.get("product")) == "aca":
            return (p.get("carrier") or "").strip()
    return (deal.carrier or "").strip() if (deal.aca_count or 0) > 0 else ""


def work_out(db, deal) -> Optional[dict]:
    """The AOR this deal should have, or None when there's no check (no ACA)."""
    if (deal.aca_count or 0) <= 0:
        return None
    from app.compliance.dmi import owner
    user, agent = owner(db, deal)
    name = (f"{user.first_name or ''} {user.last_name or ''}".strip() if user else "") or "the agent"
    npn = ((agent.national_producer_number or "").strip() if agent else "") or "—"
    carrier, state = aca_carrier(deal), (deal.state or "").upper()
    mix = current(db, deal.tenant_id, user.id) if user else None
    if mix is None:
        basis, source = (HS if (deal.deal_source or "") == "eap" else DIRECT), "eap"
    else:
        source = "cm"
        row = next((r for r in mix.rows or []
                    if r.get("state") == state and _key(r.get("carrier")) == _key(carrier)), None)
        basis = row["sales_basis"] if row else NA
    if basis == HS:
        text = f"HealthSherpa referral - submitted by {name} (NPN: {npn})"
    elif basis == DIRECT:
        text = f"{name} (NPN: {npn})"
    else:
        basis = "not_on_cm"
        text = f"{carrier or 'This carrier'} in {state} isn't on your carrier mix. Check with an admin."
    return {"basis": basis, "source": source, "text": text, "carrier": carrier, "state": state}


def stamp(db, deal) -> None:
    """At Log Sale: save the AOR to check on the deal (pending). Caller commits."""
    got = work_out(db, deal)
    if not got:
        return
    deal.aor_status, deal.aor_basis, deal.aor_source, deal.aor_text = PENDING, got["basis"], got["source"], got["text"]


def household(db, deal) -> list:
    from app.compliance import dmi
    return dmi.household(db, deal)


def check_deal(deals: list):
    """The deal whose AOR the household's one pop-up shows (first ACA deal)."""
    return next((d for d in deals if d.aor_status), None)


def view(db, deal) -> dict:
    deals = household(db, deal)
    d = check_deal(deals)
    if not d:
        return {"needed": False}
    from app.models.user import User
    who = db.query(User).filter(User.id == d.aor_answered_by).first() if d.aor_answered_by else None
    return {"needed": True, "deal_id": str(d.id), "status": d.aor_status,
            "answered": d.aor_status != PENDING, "basis": d.aor_basis, "source": d.aor_source,
            "text": d.aor_text, "carrier": aca_carrier(d), "state": d.state,
            "answered_by": (f"{who.first_name or ''} {who.last_name or ''}".strip() or who.email) if who else None,
            "answered_at": d.aor_answered_at.isoformat() if d.aor_answered_at else None}


def locked(db, deal) -> bool:
    """DMI forms stay locked while the household's AOR question is unanswered."""
    return any(d.aor_status == PENDING for d in household(db, deal))


def answer(db, deal, reply: str, user) -> tuple[str, list]:
    """Save the agent's answer on every pending deal of the application.
    Returns (new status, admin user ids to alert). Caller commits."""
    deals = household(db, deal)
    d = check_deal(deals)
    if not d:
        raise LookupError("This sale has no AOR check.")
    if d.aor_status != PENDING:
        return d.aor_status, []
    if d.aor_basis == "not_on_cm":
        if reply != "okay":
            raise ValueError("Tap Okay.")
        status = NOT_ON_CM
    elif reply == "yes":
        status = CONFIRMED
    elif reply == "no":
        status = REVIEW
    else:
        raise ValueError("Answer Yes or No.")
    now = datetime.now(timezone.utc)
    for x in deals:
        if x.aor_status == PENDING:
            x.aor_status, x.aor_answered_by, x.aor_answered_at = status, user.id, now
    alert = _alert_admins(db, d, user) if status == REVIEW else []
    return status, alert


def _alert_admins(db, deal, user) -> list:
    """AOR REVIEW: one bell notification per admin (Stan: not for not-on-CM)."""
    from app.models.user import User
    from app.notifications.service import SALE_ROLES, create_notification
    who = f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email
    client = (deal.customer_name or "").strip() or "a client"
    out = []
    for admin in (db.query(User).filter(User.tenant_id == deal.tenant_id, User.deleted_at.is_(None),
                                        User.status == "active", User.role.in_(SALE_ROLES)).all()):
        if admin.id == user.id:
            continue
        create_notification(db, str(deal.tenant_id), str(admin.id), type="aor_review",
                            title=f"AOR review: {client}",
                            body=f"{who} says HealthSherpa doesn't show the expected AOR ({deal.aor_text}).",
                            link="all-deals.html?aor=review", resource_type="aor",
                            resource_id=str(deal.application_id or deal.id), commit=False)
        out.append(str(admin.id))
    return out
