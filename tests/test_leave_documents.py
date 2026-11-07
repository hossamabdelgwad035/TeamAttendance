"""Real file parser/private storage tests with mocked persistence; no database."""
import io
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from PIL import Image
from pypdf import PdfWriter
from werkzeug.datastructures import FileStorage

from test_leave_decisions import system as phase_b_system, grant, decide
from test_leave import system as phase_a_system, submit, client, hidden, edit
from app.documents import services, store, storage
from app.documents.validation import validate_upload, InvalidDocument, MAX_BYTES
from app.models import Document
from app.leave.services import LeaveError


def image(kind="PNG"):
    target = io.BytesIO()
    Image.new("RGB",(8,8),(120,140,180)).save(target,format=kind)
    return target.getvalue()


def pdf(active=False):
    writer = PdfWriter()
    writer.add_blank_page(width=200,height=200)
    if active:
        with pytest.deprecated_call(): writer.add_js("app.alert('not allowed');")
    target = io.BytesIO()
    writer.write(target)
    return target.getvalue()


@pytest.fixture
def system(phase_b_system,monkeypatch,tmp_path):
    system = phase_b_system
    system.documents = []
    system.app.config["PRIVATE_DOCUMENT_ROOT"] = str(tmp_path/"private")
    monkeypatch.setattr(store,"for_request",lambda key: [d for d in system.documents if d.leave_request_id == key])
    monkeypatch.setattr(store,"get",lambda key: next((d for d in system.documents if d.id == key),None))
    monkeypatch.setattr(store,"add",lambda d: system.documents.append(d))
    monkeypatch.setattr(store,"commit",lambda: system.commits.append(True))
    monkeypatch.setattr(store,"due",lambda now: [d for d in system.documents if d.deleted_at is None and d.delete_after <= now])
    return system


def upload(system,item=None,data=None,filename="certificate.png",actor=None):
    item = item or submit(system)
    actor = actor or system.users[0]
    data = image() if data is None else data
    with system.app.app_context():
        return services.upload(actor.id,actor.session_version,item.id,item.revision,
            FileStorage(stream=io.BytesIO(data),filename=filename,content_type="not/trusted"),system.now)


@pytest.mark.parametrize("data,name,expected",[(image(),"scan.png","image/png"),(image("JPEG"),"scan.jpg","image/jpeg"),
    (image("JPEG"),"scan.jpeg","image/jpeg"),(pdf(),"scan.pdf","application/pdf")])
def test_actual_supported_content_and_untrusted_mime(data,name,expected):
    assert validate_upload(data,name) == expected


@pytest.mark.parametrize("data,name",[(b"","a.pdf"),(b"%PDF-1.7\n%%EOF","a.pdf"),(b"<html>fake</html>","a.png"),
    (image(),"a.pdf"),(pdf(),"a.jpg"),(image()[:-10],"a.png"),(image("JPEG")[:-10],"a.jpg"),
    (image()+b"hidden","a.png"),(image("JPEG")+b"hidden\xff\xd9","a.jpg"),(pdf(True),"a.pdf"),
    (b"GIF89a","a.png"),(image(),"a.exe"),(b"MZ"+image(),"a.png")])
def test_malformed_disguised_trailing_active_or_unsupported_content_rejected(data,name):
    with pytest.raises(InvalidDocument): validate_upload(data,name)


def test_max_size_checked_before_parser(monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess,"run",lambda *a,**k: pytest.fail("oversize must not reach parser"))
    with pytest.raises(InvalidDocument): validate_upload(b"x"*(MAX_BYTES+1),"a.pdf")


def test_parser_timeout_safely_rejected(monkeypatch):
    import subprocess
    def timeout(*args,**kwargs): raise subprocess.TimeoutExpired("sanitized",15)
    monkeypatch.setattr(subprocess,"run",timeout)
    with pytest.raises(InvalidDocument): validate_upload(image(),"scan.png")


def test_uploaded_metadata_attestation_private_filename_and_no_fake_clean(system):
    item = submit(system)
    document = upload(system,item,filename="../../certificate.png")
    assert document.original_filename == "certificate.png"
    assert document.scan_status == "pending"
    assert document.delete_after == document.uploaded_at+timedelta(days=30)
    assert len(document.storage_reference) == 32 and "/" not in document.storage_reference
    assert document.uploaded_by_id == document.owner_id == item.requester_id
    assert item.revision == 2
    proof = item.policy_snapshot["medical_documents"][str(document.id)]
    assert proof["validated"] and not proof["malware_scanned"]
    assert system.audits[-1].action == "medical_uploaded"
    with system.app.app_context(): assert services.available(document,item,system.now,True)


def test_invalid_upload_audits_only_safe_code_no_document_bytes_or_filename(system):
    item = submit(system)
    with pytest.raises(LeaveError): upload(system,item,b"sensitive-invalid-data","personal-secret.pdf")
    assert not system.documents
    audit = system.audits[-1]
    assert audit.action == "medical_validation_failed"
    assert audit.new_values == {"code":"INVALID_MEDICAL_CONTENT"}
    assert audit.reason is None


@pytest.mark.parametrize("role_index,allowed",[(0,True),(1,True),(2,True),(3,False)])
def test_download_idor_role_scope_and_audit(system,role_index,allowed):
    item = submit(system)
    document = upload(system,item)
    browser = client(system,system.users[role_index])
    response = browser.get(f"/documents/{document.id}/download")
    if allowed:
        assert response.status_code == 200 and response.data == image()
        assert "attachment" in response.headers["Content-Disposition"]
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert "sandbox" in response.headers["Content-Security-Policy"]
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert "no-store" in response.headers["Cache-Control"]
        assert system.audits[-1].action == "medical_downloaded"
    else:
        assert response.status_code == 403
        assert not any(a.action == "medical_downloaded" for a in system.audits)


def test_upload_http_requires_owner_pending_confirm_csrf_and_single_file(system):
    system.types[0].requires_medical_document = True
    item = submit(system)
    browser = client(system)
    url = f"/documents/request/{item.id}/upload"
    tokens = hidden(browser,url)
    assert browser.post(url,data={"certificate":(io.BytesIO(image()),"a.png")}).status_code == 400
    assert browser.post(url,data={**tokens,"confirm":"y","owner_id":str(system.users[3].id),
        "certificate":(io.BytesIO(image()),"a.png")}).status_code == 400
    assert browser.post(url,data={**tokens,"confirm":"y","certificate":(io.BytesIO(image()),"a.png")}).status_code == 302
    assert client(system,system.users[3]).get(url).status_code == 403
    assert client(system,system.users[1]).get(url).status_code == 403
    assert client(system,system.users[2]).get(url).status_code == 403
    page = browser.get(f"/leave/{item.id}")
    assert "صيغة الملف صحيحة" in page.text and "لم يُفحص ضد الفيروسات" in page.text
    assert system.documents[0].storage_reference not in page.text
    assert system.app.config["PRIVATE_DOCUMENT_ROOT"] not in page.text


def test_medical_request_can_be_pending_but_approval_requires_valid_live_document(system):
    system.types[0].requires_medical_document = True
    item = submit(system)
    account = grant(system,item)
    with system.app.app_context():
        with pytest.raises(LeaveError): decide(system,item)
    document = upload(system,item)
    with system.app.app_context(): decide(system,item)
    assert item.status == "approved" and system.balance(account) == 9
    assert document.scan_status == "pending"
    with pytest.raises(LeaveError): decide(system,item)
    assert system.balance(account) == 9


@pytest.mark.parametrize("problem",["expired","tampered","missing","wrong_request","unattested","failed"])
def test_invalid_or_unavailable_document_never_satisfies_approval(system,problem):
    system.types[0].requires_medical_document = True
    item = submit(system)
    grant(system,item)
    document = upload(system,item)
    with system.app.app_context():
        if problem == "expired": document.delete_after = system.now
        elif problem == "tampered": storage.location(document.storage_reference).write_bytes(b"tampered")
        elif problem == "missing": storage.delete(document.storage_reference)
        elif problem == "wrong_request": document.leave_request_id = uuid.uuid4()
        elif problem == "unattested": item.policy_snapshot = {}
        elif problem == "failed": document.scan_status = "failed"
        with pytest.raises(LeaveError): decide(system,item)
    assert item.status == "pending" and not any(e.entry_type == "deduction" for e in system.ledger)


def test_document_attestation_survives_pending_edit_without_replacing_file(system):
    item = submit(system)
    document = upload(system,item)
    edit(system,item,starts_on="2026-11-03",ends_on="2026-11-03")
    with system.app.app_context(): assert services.available(document,item,system.now,True)


def test_retention_deletes_file_only_at_thirty_days_and_preserves_metadata(system):
    item = submit(system)
    document = upload(system,item)
    with system.app.app_context():
        assert services.expire(system.now+timedelta(days=30,microseconds=-1))["documents_deleted"] == 0
        due = system.now+timedelta(days=30)
        assert services.expire(due)["documents_deleted"] == 1
        assert not storage.location(document.storage_reference).exists()
        assert document.deleted_at == due and document.sha256 and document.leave_request_id == item.id
        assert services.expire(due)["documents_deleted"] == 0
    assert system.audits[-1].action == "medical_expired_deleted"


def test_retention_failure_retry_and_missing_file_are_idempotent(system,monkeypatch):
    document = upload(system)
    real_delete = storage.delete
    def fail(key): raise storage.StorageError()
    with system.app.app_context():
        monkeypatch.setattr(storage,"delete",fail)
        result = services.expire(system.now+timedelta(days=31))
        assert result["document_delete_failures"] == 1 and document.deleted_at is None
        assert document.deletion_error_code == "PRIVATE_DELETE_FAILED"
        monkeypatch.setattr(storage,"delete",real_delete)
        real_delete(document.storage_reference)
        assert services.expire(system.now+timedelta(days=31))["documents_deleted"] == 1
        assert document.deletion_error_code is None


@pytest.mark.parametrize("key",["../escape","/absolute","C:\\escape","a/b","x"*32,"A"*32])
def test_storage_rejects_untrusted_identifiers(system,key):
    with system.app.app_context():
        with pytest.raises(storage.StorageError): storage.read(key)


def test_upload_write_failure_remains_tracked_and_unvalidated(system,monkeypatch):
    item = submit(system)
    monkeypatch.setattr(storage,"put",lambda *args: (_ for _ in ()).throw(storage.StorageError()))
    with pytest.raises(LeaveError): upload(system,item)
    assert len(system.documents) == 1 and system.documents[0].scan_status == "failed"
    assert not item.policy_snapshot.get("medical_documents")


def test_approval_validation_failure_audited_after_rejected_transaction(system):
    system.types[0].requires_medical_document = True
    item = submit(system)
    grant(system,item)
    document = upload(system,item)
    with system.app.app_context(): storage.delete(document.storage_reference)
    browser = client(system,system.users[1])
    tokens = hidden(browser,f"/leave/{item.id}/decision")
    response = browser.post(f"/leave/{item.id}/decision",data={**tokens,"decision":"approved","confirm":"y"})
    assert response.status_code == 409 and item.status == "pending"
    assert system.audits[-1].action == "medical_validation_failed"
    assert "rollback" in system.guards and not any(e.entry_type == "deduction" for e in system.ledger)


def test_upload_body_limit_runs_before_csrf_multipart_parsing(system):
    item = submit(system)
    response = client(system).post(f"/documents/request/{item.id}/upload",data=b"x"*10_100_001,
        content_type="multipart/form-data; boundary=oversize")
    assert response.status_code == 413 and "10 MB" in response.text


def test_expired_download_returns_unavailable_and_audits(system,monkeypatch):
    document = upload(system)
    monkeypatch.setattr("app.documents.now_utc",lambda:system.now+timedelta(days=30))
    response = client(system).get(f"/documents/{document.id}/download")
    assert response.status_code == 410 and system.audits[-1].action == "medical_download_unavailable"


def test_private_storage_rejects_source_tree_and_static_locations(system):
    from pathlib import Path
    for folder in [Path(system.app.static_folder)/"medical",Path(system.app.root_path)/"templates"/"medical"]:
        system.app.config["PRIVATE_DOCUMENT_ROOT"] = str(folder)
        with system.app.app_context():
            with pytest.raises(storage.StorageError): storage.root()


def test_upload_https_form_keeps_same_origin_referer_and_csrf(system):
    system.types[0].requires_medical_document = True
    item = submit(system)
    browser = client(system)
    system.app.config["WTF_CSRF_SSL_STRICT"] = True
    url = f"/documents/request/{item.id}/upload"
    page = browser.get(url, base_url="https://localhost")
    assert page.status_code == 200 and page.headers["Referrer-Policy"] == "same-origin"
    fields = hidden(browser, url)
    response = browser.post(url, base_url="https://localhost", headers={"Referer":"https://localhost"+url},
        data={**fields,"confirm":"y","certificate":(io.BytesIO(image()),"certificate.png")})
    assert response.status_code == 302 and len(system.documents) == 1
    denied = browser.post(url, base_url="https://localhost", headers={"Referer":"https://evil.invalid"},
        data={**fields,"confirm":"y","certificate":(io.BytesIO(image()),"certificate.png")})
    assert denied.status_code == 400 and len(system.documents) == 1
