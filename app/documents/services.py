"""Private medical uploads and approval evidence. Structural validation is not AV."""
from flask_babel import gettext, lazy_gettext
from datetime import timedelta
import hashlib
import hmac
import uuid
from werkzeug.utils import secure_filename

from app.accounts.services import audit
from app.leave import services as leave, store as leaves
from app.permissions import can_access_record
from app.models import Document
from . import store, storage
from .validation import InvalidDocument, MAX_BYTES, validate_upload

VALIDATOR = "structure-v1"


def attestation(document):
    return {"sha256":document.sha256,"size":document.size_bytes,"type":document.content_type,
        "validator":VALIDATOR,"validated":True,"malware_scanned":False}


def available(document, item, now, verify_content=False):
    if (document.kind != "medical" or document.leave_request_id != item.id or document.owner_id != item.requester_id
            or document.deleted_at is not None or document.delete_after <= now
            or document.scan_status in ("rejected","failed")):
        return False
    proof = item.policy_snapshot.get("medical_documents",{}).get(str(document.id))
    if proof != attestation(document): return False
    try:
        data = storage.read(document.storage_reference)
        if len(data) != document.size_bytes or not hmac.compare_digest(hashlib.sha256(data).hexdigest(),document.sha256):
            return False
        if verify_content:
            suffix = {"application/pdf":"pdf","image/jpeg":"jpg","image/png":"png"}[document.content_type]
            if validate_upload(data,"certificate."+suffix) != document.content_type: return False
        return True
    except (storage.StorageError,InvalidDocument,KeyError):
        return False


def require_valid(item, now):
    documents = store.for_request(item.id)
    if not any(available(document,item,now,True) for document in documents):
        from flask_babel import gettext
        error = leave.LeaveError(gettext("Attach a valid, unexpired medical certificate before approval."),409)
        error.document_failure_ids = [document.id for document in documents]
        raise error


def upload(actor_id, version, key, revision, file, now):
    actor = leave.authorize(actor_id,version)
    item = leave.owned_pending(actor,key,revision)
    try:
        data = file.stream.read(MAX_BYTES+1)
        detected = validate_upload(data,file.filename)
    except (InvalidDocument,OSError,AttributeError):
        # Do not persist the supplied name, bytes, MIME header or parser exception.
        audit(actor,"medical_validation_failed",item.id,None,{"code":"INVALID_MEDICAL_CONTENT"},None,"leave_requests")
        store.commit()
        raise leave.LeaveError(gettext('Choose a valid PDF, JPG or PNG file no larger than 10 MB.')) from None
    name = secure_filename(file.filename or "")[:120] or None
    document = Document(id=uuid.uuid4(),owner_id=actor.id,uploaded_by_id=actor.id,
        leave_request_id=item.id,kind="medical",storage_reference=uuid.uuid4().hex,
        original_filename=name,content_type=detected,size_bytes=len(data),sha256=hashlib.sha256(data).hexdigest(),
        scan_status="pending",uploaded_at=now,delete_after=now+timedelta(days=30),created_at=now)
    # Register the file first. A crash at any later stage leaves a tracked, unvalidated
    # record eligible for retention, never an untracked private file or false validity.
    store.add(document)
    audit(actor,"medical_upload_started",document.id,None,{"request_id":str(item.id)},None,"documents")
    store.commit()
    try:
        storage.put(data,document.storage_reference)
    except (storage.StorageError,OSError):
        document.scan_status = "failed"
        audit(actor,"medical_upload_failed",document.id,None,{"code":"PRIVATE_WRITE_FAILED"},None,"documents")
        store.commit()
        raise leave.LeaveError(gettext('The private document could not be saved. Try again.'),503) from None
    # Reacquire the standard locks after the staging commit before publishing evidence.
    actor = leave.authorize(actor_id,version)
    item = leave.owned_pending(actor,key,revision)
    proofs = dict(item.policy_snapshot.get("medical_documents",{}))
    proofs[str(document.id)] = attestation(document)
    item.policy_snapshot = {**item.policy_snapshot,"medical_documents":proofs}
    item.revision += 1
    item.updated_at = now
    audit(actor,"medical_uploaded",document.id,None,{"request_id":str(item.id),"content_type":detected,
        "size_bytes":len(data),"validation":"structure_only","malware_scanned":False},None,"documents")
    store.commit()
    return document


def download(actor_id,version,key,now):
    if leaves.lock_leader() is None: raise leave.LeaveError(gettext('Your permissions could not be checked. Please reload the page.'),409)
    actor = leaves.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.session_version != version:
        raise leave.LeaveError(gettext('Your access changed. Sign in again.'),403)
    document = store.get(key)
    if document is None: raise leave.LeaveError(gettext('The document was not found.'),404)
    item = leaves.get_request(document.leave_request_id,lock=True)
    if not item or document.owner_id != item.requester_id or not can_access_record(actor,item.requester_id):
        raise leave.LeaveError(gettext('You cannot access this document.'),403)
    if not available(document,item,now,True):
        audit(actor,"medical_download_unavailable",document.id,None,{"code":"UNAVAILABLE_OR_INVALID"},None,"documents")
        store.commit()
        raise leave.LeaveError(gettext('The document expired, is unavailable or failed validation.'),410)
    try:
        data = storage.read(document.storage_reference)
    except storage.StorageError:
        raise leave.LeaveError(gettext('The document is unavailable now.'),410) from None
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(),document.sha256):
        raise leave.LeaveError(gettext('The document could not be verified.'),410)
    audit(actor,"medical_downloaded",document.id,None,{"request_id":str(item.id)},None,"documents")
    store.commit()
    return data,document.content_type


def expire(now):
    counts = {"documents_deleted":0,"document_delete_failures":0}
    for document in store.due(now):
        try:
            storage.delete(document.storage_reference)
            document.deleted_at,document.deletion_error_code = now,None
            audit(None,"medical_expired_deleted",document.id,None,{"deleted":True},"انتهاء احتفاظ 30 يومًا","documents")
            counts["documents_deleted"] += 1
        except (storage.StorageError,OSError):
            document.deletion_error_code = "PRIVATE_DELETE_FAILED"
            audit(None,"medical_expiry_delete_failed",document.id,None,{"code":"PRIVATE_DELETE_FAILED"},None,"documents")
            counts["document_delete_failures"] += 1
    return counts
