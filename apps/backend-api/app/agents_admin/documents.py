"""Hiring documents per person on the Agents page (Stan, 2026-12-07).

Admins upload any files for a person (contracts, licenses, IDs...) and download
them later. The person's onboarding application files (ID front/back, FFM cert,
agreement, W-9, onboarding form), when they came through onboarding, are listed
alongside, read-only. Bytes in S3 when configured, else inline (like onboarding).
"""
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.calls.s3_storage import s3_storage
from app.models.agent_document import AgentDocument
from app.models.hiree import HireeOnboarding, OnboardingDocument
from app.models.user import User

MAX_BYTES = 25 * 1024 * 1024          # per file
MAX_FILES = 20                        # per upload

# Onboarding application fields -> what they are.
ONBOARDING_FIELDS = {
    "id_front_key": "ID (front)",
    "id_back_key": "ID (back)",
    "ffm_key": "FFM certificate",
    "agreement_key": "Signed agreement",
    "w9_key": "Signed W-9",
    "onboarding_doc_key": "Onboarding document",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d):
    return d.isoformat() if d else None


def person(db: Session, tenant_id, user_id) -> User | None:
    try:
        uid = uuid.UUID(str(user_id))
    except (TypeError, ValueError):
        return None
    return db.query(User).filter(User.id == uid, User.tenant_id == tenant_id).first()


def _safe_name(name: str | None) -> str:
    name = re.sub(r"[\\/\r\n\"]", "_", (name or "").strip()) or "document"
    return name[:255]


def _doc_dict(d: AgentDocument, names: dict) -> dict:
    return {"id": str(d.id), "filename": d.filename, "content_type": d.content_type, "size": d.byte_size,
            "uploaded_by": names.get(d.uploaded_by), "uploaded_at": _iso(d.created_at)}


def _hiree(db: Session, tenant_id, user_id) -> HireeOnboarding | None:
    return (db.query(HireeOnboarding)
            .filter(HireeOnboarding.tenant_id == tenant_id, HireeOnboarding.created_agent_user_id == user_id)
            .order_by(HireeOnboarding.created_at.desc()).first())


def listing(db: Session, tenant_id, user_id) -> dict | None:
    u = person(db, tenant_id, user_id)
    if u is None:
        return None
    docs = (db.query(AgentDocument)
            .filter(AgentDocument.tenant_id == tenant_id, AgentDocument.user_id == u.id,
                    AgentDocument.deleted_at.is_(None))
            .order_by(AgentDocument.created_at.desc()).all())
    ids = {d.uploaded_by for d in docs if d.uploaded_by}
    names = {x.id: (f"{x.first_name or ''} {x.last_name or ''}".strip() or x.email)
             for x in db.query(User).filter(User.id.in_(ids)).all()} if ids else {}
    onboarding = []
    h = _hiree(db, tenant_id, u.id)
    if h is not None:
        for field, label in ONBOARDING_FIELDS.items():
            key = getattr(h, field, None)
            if key:
                doc = db.query(OnboardingDocument).filter(OnboardingDocument.key == key).first()
                onboarding.append({"field": field, "label": label,
                                   "filename": (doc.filename if doc else None) or key.rsplit("/", 1)[-1],
                                   "uploaded_at": _iso(h.created_at)})
    return {"documents": [_doc_dict(d, names) for d in docs], "onboarding": onboarding,
            "max_mb": MAX_BYTES // (1024 * 1024)}


def save(db: Session, tenant_id, uploader: User, user_id, files: list[tuple[str, str, bytes]]) -> dict:
    """files = [(filename, content_type, bytes)]. Raises ValueError for a bad upload."""
    u = person(db, tenant_id, user_id)
    if u is None:
        raise LookupError("Person not found")
    if not files:
        raise ValueError("Choose at least one file.")
    if len(files) > MAX_FILES:
        raise ValueError(f"Up to {MAX_FILES} files at a time.")
    for name, _ct, data in files:
        if not data:
            raise ValueError(f"{_safe_name(name)} is empty.")
        if len(data) > MAX_BYTES:
            raise ValueError(f"{_safe_name(name)} is over {MAX_BYTES // (1024 * 1024)} MB.")
    for name, ct, data in files:
        doc = AgentDocument(tenant_id=tenant_id, user_id=u.id, filename=_safe_name(name),
                            content_type=(ct or "application/octet-stream")[:120], byte_size=len(data),
                            uploaded_by=uploader.id)
        if s3_storage.configured():
            key = f"agent-documents/{tenant_id}/{u.id}/{uuid.uuid4()}/{doc.filename}"
            s3_storage.upload_bytes(data, key, content_type=doc.content_type)
            doc.storage, doc.s3_key = "s3", key
        else:
            doc.storage, doc.data = "db", data
        db.add(doc)
    db.commit()
    return listing(db, tenant_id, u.id)


def remove(db: Session, tenant_id, doc_id) -> bool:
    """Hidden from the list; the bytes are kept (nothing about a hire is lost by a slip)."""
    d = _doc(db, tenant_id, doc_id)
    if d is None:
        return False
    d.deleted_at = _now()
    db.commit()
    return True


def _doc(db: Session, tenant_id, doc_id) -> AgentDocument | None:
    try:
        did = uuid.UUID(str(doc_id))
    except (TypeError, ValueError):
        return None
    return (db.query(AgentDocument)
            .filter(AgentDocument.id == did, AgentDocument.tenant_id == tenant_id, AgentDocument.deleted_at.is_(None))
            .first())


def open_file(db: Session, tenant_id, doc_id) -> tuple[str, object, str, str] | None:
    """("url", signed_url, ctype, name) | ("bytes", data, ctype, name) | None."""
    d = _doc(db, tenant_id, doc_id)
    if d is None:
        return None
    if d.storage == "s3" and d.s3_key:
        url = s3_storage.signed_url(d.s3_key, download_name=d.filename)
        return ("url", url, d.content_type, d.filename) if url else None
    return "bytes", d.data or b"", d.content_type or "application/octet-stream", d.filename


def open_onboarding(db: Session, tenant_id, user_id, field: str):
    """The person's own onboarding file (same return shape as open_file)."""
    if field not in ONBOARDING_FIELDS:
        return None
    u = person(db, tenant_id, user_id)
    h = _hiree(db, tenant_id, u.id) if u else None
    key = getattr(h, field, None) if h else None
    if not key:
        return None
    doc = db.query(OnboardingDocument).filter(OnboardingDocument.key == key).first()
    if doc is None:
        return None
    name = doc.filename or key.rsplit("/", 1)[-1]
    if doc.storage == "s3" and doc.s3_key:
        url = s3_storage.signed_url(doc.s3_key, download_name=name)
        return ("url", url, doc.content_type, name) if url else None
    return "bytes", doc.data or b"", doc.content_type or "application/octet-stream", name
