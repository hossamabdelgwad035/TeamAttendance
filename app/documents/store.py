"""Private document metadata queries; no default environment access."""
from sqlalchemy import select
from app.extensions import db
from app.models import Document
from app.accounts.store import add, flush, commit, rollback


def for_request(key):
    return db.session.scalars(select(Document).where(Document.leave_request_id == key,
        Document.kind == "medical").order_by(Document.uploaded_at.desc())).all()


def get(key):
    return db.session.get(Document,key)


def due(now):
    return db.session.scalars(select(Document).where(Document.deleted_at.is_(None),Document.delete_after <= now)
        .order_by(Document.id).with_for_update().execution_options(populate_existing=True)).all()
