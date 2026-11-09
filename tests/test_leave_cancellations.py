"""Cancellation workflows with an offline repository; all engine connects forbidden."""
from decimal import Decimal
from datetime import timedelta
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from test_leave import system as phase_a_system, submit, client, hidden
from test_leave_decisions import system as phase_b_system, grant, decide
from app.leave import cancellations, cancellation_store as records, services, store
from app.models import LeaveCancellationRequest, LeaveCancellationSegment, LeaveLedgerEntry


@pytest.fixture
def system(phase_b_system,monkeypatch):
    system = phase_b_system
    system.cancellations,system.cancel_segments = [],[]
    def get(key,lock=False):
        if lock: system.guards.append("cancellation_locked")
        return next((c for c in system.cancellations if c.id == key),None)
    def segments(key): return [r for r in system.cancel_segments if r.cancellation_id == key]
    def intervals(key): return [r for r in system.cancel_segments if r.leave_segment_id == key and get(r.cancellation_id).status == "approved"]
    def deduction(key,lock=False):
        if lock: system.guards.append("deduction_locked")
        return next((e for e in system.ledger if e.leave_segment_id == key and e.entry_type == "deduction"),None)
    def compensated(key): return sum((e.days_delta for e in system.ledger if e.reverses_entry_id == key),Decimal(0))
    def add(entity):
        if isinstance(entity,LeaveCancellationRequest): system.cancellations.append(entity)
        elif isinstance(entity,LeaveCancellationSegment):
            assert get(entity.cancellation_id)
            system.cancel_segments.append(entity)
        elif isinstance(entity,LeaveLedgerEntry):
            assert entity.entry_type == "restoration" and entity.days_delta > 0
            row = next(r for r in system.cancel_segments if r.id == entity.cancellation_segment_id)
            assert get(row.cancellation_id).status == "approved" and row.approved_restore_days == entity.days_delta
            original = next(e for e in system.ledger if e.id == entity.reverses_entry_id)
            assert original.entry_type == "deduction" and entity.account_id == original.account_id
            assert entity.days_delta+compensated(original.id) <= -original.days_delta
            assert not any(e.cancellation_segment_id == entity.cancellation_segment_id for e in system.ledger)
            system.ledger.append(entity)
        else: pytest.fail("Unexpected cancellation persistence")
    monkeypatch.setattr(records,"get",get)
    monkeypatch.setattr(records,"segments",segments)
    monkeypatch.setattr(records,"requests",lambda key:[c for c in system.cancellations if c.leave_request_id == key])
    monkeypatch.setattr(records,"approved_intervals",intervals)
    monkeypatch.setattr(records,"deduction",deduction)
    monkeypatch.setattr(records,"compensated",compensated)
    monkeypatch.setattr(records,"attendance_record",lambda user,day:system.records.get((user,day)))
    monkeypatch.setattr(records,"add",add)
    monkeypatch.setattr(records,"flush",lambda:system.guards.append("flush"))
    monkeypatch.setattr(records,"commit",store.commit)
    return system


def approved(system,actor=None,kind="full_day",deduct=True,**changes):
    system.types[0].deducts_balance = deduct
    item = submit(system,actor=actor,kind=kind,**({"start_time":"10:00","end_time":"12:00"} if kind == "hourly" else {}),**changes)
    account = grant(system,item)
    decide(system,item,actor=system.users[2] if item.requester_id == system.users[1].id else system.users[1])
    return item,account


def request_cancel(system,item,actor=None,selection="all",start="",end="",days="",evidence="",now=None,revision=None):
    actor = actor or next(u for u in system.users if u.id == item.requester_id)
    return cancellations.request(actor.id,actor.session_version,item.id,revision or item.revision,selection,start,end,
        days,evidence,"سبب إلغاء موثق",now or system.now)


def review(system,item,cancel,actor=None,days=None,decision="approved",proof="",confirmed=False,now=None,revision=None):
    rows = records.segments(cancel.id)
    actor = actor or (system.users[2] if item.requester_id == system.users[1].id else system.users[1])
    return cancellations.decide(actor.id,actor.session_version,cancel.id,revision or item.revision,decision,
        {str(r.id):str(r.requested_restore_days) if days is None else days for r in rows},
        {str(r.id):proof for r in rows},confirmed,"قرار موثق مع السبب",now or system.now)


def test_cancellation_request_does_not_restore_and_full_approval_is_compensating(system):
    item,account = approved(system)
    original = records.deduction(item.segments[0].id)
    original_state = dict(original.__dict__)
    original_start,original_end = item.segments[0].starts_at,item.segments[0].ends_at
    original_reviewer = item.reviewed_by_id
    cancel = request_cancel(system,item)
    assert item.status == "approved" and cancel.status == "pending" and system.balance(account) == 9
    review(system,item,cancel)
    assert item.status == item.segments[0].status == "cancelled"
    assert system.balance(account) == 10 and original.__dict__ == original_state
    assert item.segments[0].starts_at == original_start and item.segments[0].ends_at == original_end
    assert item.reviewed_by_id == original_reviewer
    restore = system.ledger[-1]
    assert restore.reverses_entry_id == original.id and restore.cancellation_segment_id == system.cancel_segments[0].id
    assert any(a.action == "leave_balance_restored" for a in system.audits)


def test_partial_restoration_records_amount_remaining_actor_time_and_reference(system):
    item,account = approved(system)
    cancel = request_cancel(system,item)
    review(system,item,cancel,days="0.3750")
    assert system.balance(account) == Decimal("9.3750")
    audit = next(a for a in system.audits if a.action == "leave_partial_restoration")
    assert audit.new_values["restored_now"] == "0.3750" and audit.new_values["remaining_days"] == "0.6250"
    assert audit.new_values["original_deduction_id"] and audit.new_values["actor_id"] == str(system.users[1].id)
    assert audit.new_values["at"] == system.now.isoformat() and audit.reason


def test_duplicate_decision_and_duplicate_pending_request_prevented(system):
    item,account = approved(system)
    cancel = request_cancel(system,item)
    with pytest.raises(services.LeaveError): request_cancel(system,item)
    review(system,item,cancel)
    count = len(system.ledger)
    for state in ("approved","rejected"):
        with pytest.raises(services.LeaveError): review(system,item,cancel,decision=state)
    assert len(system.ledger) == count and system.balance(account) == 10


def test_rejection_preserves_leave_and_balance_and_allows_new_request(system):
    item,account = approved(system)
    cancel = request_cancel(system,item)
    review(system,item,cancel,decision="rejected")
    assert item.status == item.segments[0].status == "approved" and system.balance(account) == 9
    another = request_cancel(system,item)
    assert another.id != cancel.id and len(system.cancellations) == 2


@pytest.mark.parametrize("actor_index,owner_index,allowed",[(1,0,True),(2,1,True),(1,1,False),(2,0,False),(0,0,False),(3,0,False)])
def test_exact_cancellation_reviewer_matrix_and_no_self_approval(system,actor_index,owner_index,allowed):
    item,account = approved(system,actor=system.users[owner_index])
    cancel = request_cancel(system,item)
    if allowed:
        review(system,item,cancel,actor=system.users[actor_index])
        assert cancel.status == "approved"
    else:
        with pytest.raises(services.LeaveError) as error: review(system,item,cancel,actor=system.users[actor_index])
        assert error.value.status == 403


def test_only_owner_can_request_and_pending_leave_cannot_be_cancelled(system):
    item,account = approved(system)
    for actor in system.users[1:]:
        with pytest.raises(services.LeaveError): request_cancel(system,item,actor=actor)
    pending = submit(system,starts_on="2026-11-03",ends_on="2026-11-03")
    with pytest.raises(services.LeaveError): request_cancel(system,pending)


@pytest.mark.parametrize("kind,deduct",[("hourly",True),("full_day",False)])
def test_zero_restoration_when_no_original_deduction(system,kind,deduct):
    item,account = approved(system,kind=kind,deduct=deduct)
    cancel = request_cancel(system,item)
    assert system.cancel_segments[0].requested_restore_days == 0
    with pytest.raises(services.LeaveError): review(system,item,cancel,days="0.5")
    review(system,item,cancel,days="0")
    assert not any(e.entry_type == "restoration" for e in system.ledger) and system.balance(account) == 10


@pytest.mark.parametrize("value",["1.0001","2","-0.1","NaN","Infinity","0.00001"])
def test_restoration_cannot_exceed_deduction_or_invalid_precision(system,value):
    item,account = approved(system)
    cancel = request_cancel(system,item)
    with pytest.raises(services.LeaveError): review(system,item,cancel,days=value)
    assert system.balance(account) == 9 and cancel.status == "pending"


def test_restoration_cannot_exceed_requested_cap(system):
    item,account = approved(system)
    cancel = request_cancel(system,item,days="0.25")
    with pytest.raises(services.LeaveError): review(system,item,cancel,days="0.5")
    assert system.balance(account) == 9


def test_post_leave_requires_proof_and_explicit_human_review_not_attendance_inference(system):
    item,account = approved(system)
    later = system.now+timedelta(days=3)
    with pytest.raises(services.LeaveError): request_cancel(system,item,now=later)
    cancel = request_cancel(system,item,now=later,evidence="مرجع سجل العمل الفعلي")
    segment = item.segments[0]
    attendance = SimpleNamespace(id=uuid.uuid4(),review_status="not_required",revision=1,updated_at=system.now,
        check_in_at=segment.starts_at,check_out_at=segment.ends_at,status="completed")
    system.records[(item.requester_id,segment.work_date)] = attendance
    with pytest.raises(services.LeaveError): review(system,item,cancel,now=later,proof="سجل العمل")
    with pytest.raises(services.LeaveError): review(system,item,cancel,now=later,confirmed=True)
    before = attendance.check_in_at,attendance.check_out_at,attendance.status
    review(system,item,cancel,now=later,confirmed=True,proof="راجعت سجل العمل الفعلي مع الدليل")
    assert (attendance.check_in_at,attendance.check_out_at,attendance.status) == before
    assert attendance.review_status == "pending" and item.attendance_review_required
    assert "مرجع سجل العمل الفعلي" in system.cancel_segments[0].evidence_notes
    assert any(a.action == "attendance_leave_cancellation_review" for a in system.audits)


def test_partial_intervals_and_repeated_cancellations_bound_cumulative_restoration(system):
    item,account = approved(system)
    first = request_cancel(system,item,selection=str(item.segments[0].id),start="2026-11-02T10:00",end="2026-11-02T12:00")
    review(system,item,first,days="0.25")
    assert item.status == item.segments[0].status == "partially_cancelled"
    with pytest.raises(services.LeaveError): request_cancel(system,item)
    # The released interval can be requested again, but the remaining leave still blocks overlap.
    released = submit(system,kind="hourly",start_time="10:00",end_time="11:00")
    assert released.status == "pending"
    with pytest.raises(services.LeaveError): submit(system,kind="full_day")
    second = request_cancel(system,item,selection=str(item.segments[0].id),start="2026-11-02T12:00",end="2026-11-02T16:00")
    assert records.segments(second.id)[0].requested_restore_days == Decimal("0.75")
    with pytest.raises(services.LeaveError): review(system,item,second,days="1")
    review(system,item,second,days="0.75")
    assert item.status == "cancelled" and system.balance(account) == 10
    notifications = [n for n in system.notifications if n.notification_type == "leave_cancellation_approved"]
    assert len(notifications) == 2 and len({n.event_key for n in notifications}) == 2


def test_hourly_partial_still_blocks_second_hourly_until_fully_cancelled(system):
    item,account = approved(system,kind="hourly")
    first = request_cancel(system,item,selection=str(item.segments[0].id),start="2026-11-02T10:00",end="2026-11-02T11:00")
    review(system,item,first,days="0")
    with pytest.raises(services.LeaveError): submit(system,kind="hourly",start_time="10:00",end_time="11:00")
    second = request_cancel(system,item,selection=str(item.segments[0].id),start="2026-11-02T11:00",end="2026-11-02T12:00")
    review(system,item,second,days="0")
    assert submit(system,kind="hourly",start_time="10:00",end_time="11:00").status == "pending"


def test_original_compensation_from_another_source_counts_towards_cap(system):
    item,account = approved(system)
    original = records.deduction(item.segments[0].id)
    system.ledger.append(LeaveLedgerEntry(id=uuid.uuid4(),account_id=account.id,entry_type="reversal",days_delta=Decimal(1),reverses_entry_id=original.id))
    cancel = request_cancel(system,item)
    assert records.segments(cancel.id)[0].requested_restore_days == 0
    with pytest.raises(services.LeaveError): review(system,item,cancel,days="0.1")
    review(system,item,cancel,days="0")
    assert system.balance(account) == 10


@pytest.mark.parametrize("change",["revision","session","actor_disabled","role_changed","closed_year","summary"])
def test_decision_rechecks_current_version_roles_and_financial_state(system,change):
    item,account = approved(system)
    cancel = request_cancel(system,item)
    kwargs = {}
    if change == "revision": kwargs["revision"] = item.revision+1
    elif change == "session": system.users[1].session_version = 2
    elif change == "actor_disabled": system.users[1].status = "disabled"
    elif change == "role_changed": system.users[0].role = "director"
    elif change == "closed_year": system.year.status = "closed"
    else: account.summarized_at = system.now
    # A stale session version is passed explicitly instead of the helper's current value.
    with pytest.raises(services.LeaveError):
        if change == "session":
            cancellations.decide(system.users[1].id,1,cancel.id,item.revision,"approved",{}, {},False,"سبب",system.now)
        else: review(system,item,cancel,**kwargs)


def test_cancellation_http_arabic_csrf_ownership_and_dynamic_allowlist(system,monkeypatch):
    monkeypatch.setattr("app.leave.cancellation_routes.now_utc", lambda: system.now)
    item,account = approved(system)
    browser = client(system)
    url = f"/leave/{item.id}/cancel"
    tokens = hidden(browser,url)
    payload = {**tokens,"selection":"all","reason":"إلغاء موثق","confirm":"y"}
    assert browser.post(url,data={"selection":"all"}).status_code == 400
    assert browser.post(url,data={**payload,"beneficiary_id":str(system.users[3].id)}).status_code == 400
    assert browser.post(url,data=payload).status_code == 302
    cancel = system.cancellations[0]
    reviewer = client(system,system.users[1])
    decision_url = f"/leave/cancellations/{cancel.id}/decision"
    tokens = hidden(reviewer,decision_url)
    row = system.cancel_segments[0]
    decision_payload = {**tokens,"decision":"approved","reason":"موافقة موثقة","confirm":"y","restore_"+row.id.hex:"1","proof_"+row.id.hex:""}
    assert reviewer.post(decision_url,data={**decision_payload,"restore_fake":"1"}).status_code == 400
    assert reviewer.post(decision_url,data=decision_payload).status_code == 302
    page = browser.get(f"/leave/cancellations/{cancel.id}")
    assert page.status_code == 200 and 'dir="rtl"' in page.text and "المتبقي من الخصم" in page.text
    assert client(system,system.users[3]).get(f"/leave/cancellations/{cancel.id}").status_code == 403
    assert client(system,system.users[2]).get(decision_url).status_code == 403
    assert browser.get(decision_url).status_code == 403


def test_ledger_failure_stops_commit_and_is_sanitized(system,monkeypatch):
    monkeypatch.setattr("app.leave.cancellation_routes.now_utc", lambda: system.now)
    item,account = approved(system)
    cancel = request_cancel(system,item)
    reviewer = client(system,system.users[1])
    url = f"/leave/cancellations/{cancel.id}/decision"
    tokens = hidden(reviewer,url)
    row = system.cancel_segments[0]
    real_add = records.add
    def fail(entity):
        if isinstance(entity,LeaveLedgerEntry): raise IntegrityError("hidden",None,Exception("private-driver-detail"))
        real_add(entity)
    monkeypatch.setattr(records,"add",fail)
    commits = len(system.commits)
    response = reviewer.post(url,data={**tokens,"decision":"approved","reason":"سبب","confirm":"y","restore_"+row.id.hex:"1"})
    assert response.status_code == 409 and "private-driver-detail" not in response.text
    assert len(system.commits) == commits and "rollback" in system.guards
    assert not any(e.entry_type == "restoration" for e in system.ledger)


def test_multi_day_cancellation_restores_each_original_once_and_tracks_running_balance(system):
    item,account = approved(system,ends_on="2026-11-03")
    originals = [e for e in system.ledger if e.entry_type == "deduction"]
    cancel = request_cancel(system,item)
    assert system.balance(account) == 8 and len(records.segments(cancel.id)) == 2
    review(system,item,cancel)
    assert system.balance(account) == 10 and item.status == "cancelled"
    assert len([e for e in system.ledger if e.entry_type == "restoration"]) == 2
    effects = next(a.new_values["restorations"] for a in system.audits if a.action == "leave_cancellation_approved")
    assert {Decimal(e["balance_before"]) for e in effects} == {8,9}
    assert {Decimal(e["balance_after"]) for e in effects} == {9,10}
    assert {e["original_deduction_id"] for e in effects} == {str(e.id) for e in originals}


def test_elapsed_hourly_cancellation_never_invents_day_credit(system):
    item,account = approved(system,kind="hourly")
    later = system.now+timedelta(days=3)
    cancel = request_cancel(system,item,now=later)
    review(system,item,cancel,now=later,days="0")
    assert item.attendance_review_required and not any(e.entry_type == "restoration" for e in system.ledger)


def test_missing_reason_rejected_by_service_and_http_confirmation_required(system):
    item,account = approved(system)
    with pytest.raises(services.LeaveError):
        cancellations.request(item.requester_id,1,item.id,item.revision,"all","","","","","",system.now)
    browser = client(system)
    url = f"/leave/{item.id}/cancel"
    tokens = hidden(browser,url)
    assert browser.post(url,data={**tokens,"selection":"all","reason":"سبب"}).status_code == 422


@pytest.mark.parametrize("owner",[0,1])
@pytest.mark.parametrize("locale",["ar","en"])
def test_cancel_action_and_pending_follow_link_preserve_owner_scope(system,monkeypatch,owner,locale):
    monkeypatch.setattr('app.leave.cancellation_routes.now_utc',lambda:system.now)
    item,account=approved(system,actor=system.users[owner])
    browser=client(system,system.users[owner]);browser.set_cookie('teamattendance_language',locale)
    url=f'/leave/{item.id}'
    page=browser.get(url)
    assert page.status_code==200 and f'href="{url}/cancel"' in page.text
    assert 'page-header' in page.text and 'table mobile-cards' in page.text
    assert 'class="btn btn-danger"' in page.text and 'data-label=' in page.text
    for viewer in (system.users[1],system.users[2]):
        if viewer.id==item.requester_id:continue
        assert f'href="{url}/cancel"' not in client(system,viewer).get(url).text
    cancel_page=browser.get(url+'/cancel')
    assert cancel_page.status_code==200 and 'value="all"' in cancel_page.text
    assert 'name="evidence"' not in cancel_page.text
    for field in ('selection','starts_at','ends_at','requested_days','reason','confirm','revision','csrf_token'):
        assert f'name="{field}"' in cancel_page.text
    before=system.balance(account)
    cancel=request_cancel(system,item)
    page=browser.get(url)
    assert f'href="{url}/cancel"' not in page.text
    assert f'/leave/cancellations/{cancel.id}' in page.text
    if locale=='en':assert 'Follow cancellation request' in page.text
    assert system.balance(account)==before
    page=browser.get(f'/leave/cancellations/{cancel.id}')
    assert page.status_code==200 and 'page-header' in page.text and 'table mobile-cards' in page.text


@pytest.mark.parametrize("owner",[0,1])
def test_cancellation_request_notifies_reviewers_once_in_original_transaction(system,owner,monkeypatch):
    from app.models import User
    from app.notifications import store as notices
    if owner==1:
        system.users.append(User(id=uuid.uuid4(),role='director',status='active',display_name='Second director'))
        system.users.append(User(id=uuid.uuid4(),role='director',status='disabled',display_name='Inactive director'))
    item,account=approved(system,actor=system.users[owner])
    monkeypatch.setattr(notices,'unread',lambda user,now:sum(n.recipient_id==user.id and n.read_at is None
        and n.expires_at>now for n in system.notifications))
    unread_before={user.id:client(system,user).get('/notifications/count').json['unread']
                   for user in system.users if user.status=='active'}
    before=len(system.commits)
    cancel=request_cancel(system,item)
    notices=[n for n in system.notifications if n.notification_type=='leave_cancellation_requested']
    expected={system.users[1].id} if owner==0 else {u.id for u in system.users if u.role=='director' and u.status=='active'}
    assert {n.recipient_id for n in notices}==expected and len(notices)==len(expected)
    assert all(n.recipient_id!=item.requester_id and n.event_key==f'leave_cancellation_requested:{cancel.id}' for n in notices)
    assert len(system.commits)==before+1
    for user in system.users:
        if user.status=='active':
            assert client(system,user).get('/notifications/count').json['unread']==unread_before[user.id]+int(user.id in expected)
    with pytest.raises(services.LeaveError):request_cancel(system,item)
    assert len([n for n in system.notifications if n.notification_type=='leave_cancellation_requested'])==len(notices)


def test_leader_cancellation_saved_when_no_active_director(system):
    item,account=approved(system,actor=system.users[1])
    system.users[2].status='disabled'
    cancel=request_cancel(system,item)
    assert cancel in system.cancellations
    assert not any(n.notification_type=='leave_cancellation_requested' for n in system.notifications)
