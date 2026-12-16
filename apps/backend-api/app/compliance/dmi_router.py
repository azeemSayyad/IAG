"""DMI auto-fill routes (app/compliance/dmi.py has the rules).

  GET  /compliance/me/signature                    my saved signature (or none)
  POST /compliance/me/signature                    save / change it (transparent PNG)
  GET  /compliance/deals/{id}/dmi                  people on the application, what each form still needs, history
  POST /compliance/deals/{id}/dmi/{form}/prepare   save the pop-up answers (income / SSN last 4 / DOB) and check
  GET  /compliance/deals/{id}/dmi/{form}.pdf       the filled PDF as a download (?token= so iPad Safari can save it)

An agent works on their own deals only; admins on any. Name, NPN and signature
always come from the agent the deal is logged under.
"""
from datetime import date
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from app.compliance import aor, dmi
from app.compliance.router import _ensure_agent_scope
from app.core.database import get_db
from app.core.deps import get_current_active_user, get_tenant_id, get_user_from_header_or_query
from app.models.compliance import Deal, UserSignature
from app.models.user import User

router = APIRouter(prefix="/compliance", tags=["compliance-dmi"])


def _form(key: str) -> dmi.Form:
    form = dmi.FORMS.get(key)
    if not form:
        raise HTTPException(status_code=404, detail="Unknown DMI form")
    return form


def _deal(db: Session, tenant_id, user: User, deal_id: UUID) -> Deal:
    deal = db.query(Deal).filter(Deal.tenant_id == tenant_id, Deal.id == deal_id).first()
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    _ensure_agent_scope(db, user, deal.agent_id)
    return deal


def _unlocked(db: Session, deal: Deal) -> None:
    if aor.locked(db, deal):
        raise HTTPException(status_code=409, detail="Answer the agent-of-record check first.")


def _missing_labels(keys) -> list[str]:
    out = []
    for k in keys:
        label = dmi.LABELS.get(k, k)
        if label not in out:
            out.append(label)
    return out


# ── signature ────────────────────────────────────────────────────────────────

def _sig_payload(sig) -> dict:
    import base64
    if not sig:
        return {"saved": False}
    return {"saved": True, "typed_name": sig.typed_name, "style": sig.style,
            "png": "data:image/png;base64," + base64.b64encode(sig.png).decode(),
            "updated_at": sig.updated_at.isoformat() if sig.updated_at else None}


@router.get("/me/signature")
def my_signature(db: Session = Depends(get_db), user: User = Depends(get_current_active_user)):
    return _sig_payload(dmi.signature_of(db, user.id))


@router.post("/me/signature")
def save_signature(body: dict = Body(...), db: Session = Depends(get_db),
                   user: User = Depends(get_current_active_user)):
    name = str(body.get("typed_name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Type your full name to sign.")
    try:
        png = dmi.decode_png(body.get("png"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    sig = dmi.signature_of(db, user.id)
    if not sig:
        sig = UserSignature(user_id=user.id, typed_name=name, png=png)
        db.add(sig)
    sig.typed_name, sig.style, sig.png = name[:120], (str(body.get("style") or "")[:40] or None), png
    db.commit()
    db.refresh(sig)
    return _sig_payload(sig)


# ── deal DMI card ─────────────────────────────────────────────────────────────

@router.get("/deals/{deal_id}/dmi")
def deal_dmi(deal_id: UUID, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
             user: User = Depends(get_current_active_user)):
    deal = _deal(db, tenant_id, user, deal_id)
    people = []
    for i, d in enumerate(dmi.household(db, deal)):
        vals = dmi.values(db, d)
        need = {}
        for key, form in dmi.FORMS.items():
            miss = dmi.missing(form, vals)
            need[key] = {
                "ask": [k for k in miss if k in dmi.ASKABLE],
                "blocked": _missing_labels(k for k in miss if k not in dmi.ASKABLE),
            }
        first, last = dmi.names(d)
        people.append({"deal_id": str(d.id), "name": f"{first} {last}".strip() or "—",
                       "primary": i == 0, "ffm_id": d.ffm_id, "income": d.dmi_income, "forms": need})
    owner_user, _ = dmi.owner(db, deal)
    return {
        "aor": aor.view(db, deal),
        "locked": aor.locked(db, deal),
        "forms": [{"key": f.key, "title": f.title, "asks_income": f.asks_income, "asks_ssn": f.asks_ssn}
                  for f in dmi.FORMS.values()],
        "people": people,
        "owner_name": (f"{owner_user.first_name or ''} {owner_user.last_name or ''}".strip()
                       if owner_user else ""),
        "owner_is_me": bool(owner_user and owner_user.id == user.id),
        "owner_has_signature": bool(owner_user and dmi.signature_of(db, owner_user.id)),
        "history": dmi.history(db, [p["deal_id"] for p in people]),
    }


@router.post("/deals/{deal_id}/dmi/{form_key}/prepare")
def prepare(deal_id: UUID, form_key: str, body: dict = Body(default={}), db: Session = Depends(get_db),
            tenant_id: str = Depends(get_tenant_id), user: User = Depends(get_current_active_user)):
    """Save what the agent typed in the pop-up onto the deal (never asked twice),
    then say whether the form can be made."""
    form = _form(form_key)
    deal = _deal(db, tenant_id, user, deal_id)
    _unlocked(db, deal)
    if form.asks_income and body.get("income") not in (None, ""):
        try:
            income = int(round(float(str(body["income"]).replace(",", "").replace("$", ""))))
        except ValueError:
            raise HTTPException(status_code=422, detail="Annual household income must be a number.")
        if income <= 0 or income > 100_000_000:
            raise HTTPException(status_code=422, detail="Annual household income must be over $0.")
        deal.dmi_income = income
    if form.asks_ssn and body.get("ssn_last4") not in (None, "") and not dmi.ssn_last4(deal):
        last4 = str(body["ssn_last4"]).strip()
        if len(last4) != 4 or not last4.isdigit():
            raise HTTPException(status_code=422, detail="Enter exactly the last 4 digits of the SSN.")
        deal.dmi_ssn_last4 = last4
    if body.get("dob") not in (None, "") and not dmi.parse_dob(deal.customer_dob):
        dob = dmi.parse_dob(body["dob"])
        if not dob or not (date(1900, 1, 1) <= dob <= dmi.today_et()):
            raise HTTPException(status_code=422, detail="Enter a valid date of birth (MM/DD/YYYY).")
        deal.customer_dob = dob.isoformat()
    db.commit()
    miss = dmi.missing(form, dmi.values(db, deal))
    if miss:
        return JSONResponse(status_code=422, content={"detail": "Missing information", "missing": _missing_labels(miss)})
    return {"ok": True, "download": f"/compliance/deals/{deal.id}/dmi/{form.key}.pdf"}


@router.get("/deals/{deal_id}/dmi/{form_key}.pdf")
def download(deal_id: UUID, form_key: str, db: Session = Depends(get_db),
             user: User = Depends(get_user_from_header_or_query)):
    tenant_id = str(user.tenant_id)   # a download link carries the token, not the tenant header
    form = _form(form_key)
    deal = _deal(db, tenant_id, user, deal_id)
    _unlocked(db, deal)
    vals = dmi.values(db, deal)
    miss = dmi.missing(form, vals)
    if miss:   # never a half-filled PDF
        raise HTTPException(status_code=422, detail="Missing: " + ", ".join(_missing_labels(miss)))
    pdf = dmi.render(form, vals)
    dmi.record(db, deal, form, user.id)
    db.commit()
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{dmi.file_name(form, vals)}"',
        "Cache-Control": "no-store",
    })


# ── AOR check (app/compliance/aor.py) ─────────────────────────────────────────

@router.get("/deals/{deal_id}/aor")
def get_aor(deal_id: UUID, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id),
            user: User = Depends(get_current_active_user)):
    return aor.view(db, _deal(db, tenant_id, user, deal_id))


@router.post("/deals/{deal_id}/aor")
async def answer_aor(deal_id: UUID, body: dict = Body(...), db: Session = Depends(get_db),
                     tenant_id: str = Depends(get_tenant_id), user: User = Depends(get_current_active_user)):
    """The pop-up's answer: yes | no | okay (not-on-carrier-mix version). Saved on every
    deal of the application; No alerts admins in the bell."""
    from fastapi.concurrency import run_in_threadpool

    def work():
        deal = _deal(db, tenant_id, user, deal_id)
        try:
            status, alert = aor.answer(db, deal, str(body.get("answer") or "").strip().lower(), user)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        db.commit()
        return aor.view(db, deal), alert

    view, alert = await run_in_threadpool(work)
    if alert:
        from app.realtime.websocket import emit_to_user_room
        for uid in alert:
            try:
                await emit_to_user_room(uid, "notification", {"kind": "aor_review"})
            except Exception:
                pass
    return view
