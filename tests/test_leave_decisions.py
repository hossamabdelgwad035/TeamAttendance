"""Phase B tests use a mock unit of work and prohibit all engine connections."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from test_leave import system as phase_a_system, submit, client, hidden, edit
from app.leave import decisions, services, store
from app.models import LeaveAccount, LeaveLedgerEntry, LeaveYear


@pytest.fixture
def system(phase_a_system, monkeypatch):
    system = phase_a_system
    system.accounts, system.ledger = [], []
    system.impacts = []
    add = store.add
    def account(user,type_id,year,lock=False):
        return next((a for a in system.accounts if (a.user_id,a.leave_type_id,a.leave_year_id)==(user,type_id,year)),None)
    def balance(account):
        if account is None: return Decimal(0)
        if account.summarized_at: return account.final_balance_days
        return sum((e.days_delta for e in system.ledger if e.account_id == account.id),Decimal(0))
    def persist(item):
        if isinstance(item,LeaveAccount): system.accounts.append(item)
        elif isinstance(item,LeaveLedgerEntry):
            assert item.entry_type == "deduction" and item.days_delta == -1
            request = next(r for r in system.requests if any(s.id == item.leave_segment_id for s in r.segments))
            segment = next(s for s in request.segments if s.id == item.leave_segment_id)
            assert request.status == segment.status == "approved"
            assert request.policy_snapshot["deducts_balance"] is True
            assert segment.kind == "full_day"
            assert all(e.leave_segment_id != item.leave_segment_id and e.operation_id != item.operation_id for e in system.ledger)
            system.ledger.append(item)
        else: add(item)
    monkeypatch.setattr(store,"add",persist)
    monkeypatch.setattr(store,"account",account)
    monkeypatch.setattr(store,"balance",balance)
    monkeypatch.setattr(store,"pending_impacts",lambda key: key in system.impacts)
    system.balance = balance
    return system


def grant(system,item,days="10"):
    account = LeaveAccount(id=uuid.uuid4(),user_id=item.requester_id,leave_type_id=item.leave_type_id,
        leave_year_id=item.segments[0].leave_year_id)
    system.accounts.append(account)
    # An existing authorized grant fixture, never an application-created entitlement.
    system.ledger.append(LeaveLedgerEntry(id=uuid.uuid4(),account_id=account.id,entry_type="grant",days_delta=Decimal(days),
        operation_id=uuid.uuid4(),reason="existing test grant"))
    return account


def decide(system,item,actor=None,decision="approved",reason="",negative=False,negative_reason="",version=1,revision=None,now=None):
    actor = actor or system.users[1]
    return decisions.decide(actor.id,version,item.id,revision or item.revision,decision,reason,negative,negative_reason,now or system.now)


def test_daily_approval_one_day_per_six_and_eight_hour_schedule(system):
    first = submit(system)
    account = grant(system,first)
    from datetime import time
    system.baseline.end_local = time(18)
    second = submit(system,starts_on="2026-11-03",ends_on="2026-11-03")
    decide(system,first)
    decide(system,second)
    assert system.balance(account) == 8
    assert [s.duration_minutes for r in (first,second) for s in r.segments] == [360,480]
    assert len([e for e in system.ledger if e.entry_type=="deduction"]) == 2
    assert first.reviewed_by_id == system.users[1].id and first.reviewed_at == system.now
    assert first.segments[0].status == first.status == "approved"
    assert system.audits[-1].action == "leave_request_approved"
    assert system.audits[-1].new_values["balances"][0]["after_days"] == "8"


def test_multi_day_approval_and_duplicate_decisions_do_not_duplicate_deductions(system):
    item = submit(system,ends_on="2026-11-04")
    account = grant(system,item,"4")
    decide(system,item)
    assert system.balance(account) == 1 and item.revision == 2
    count = len(system.ledger)
    for decision in ("approved","rejected"):
        with pytest.raises(services.LeaveError): decide(system,item,decision=decision,reason="قرار مكرر")
    assert len(system.ledger) == count
    with pytest.raises(services.LeaveError): edit(system,item)


@pytest.mark.parametrize("kind,deduct",[("hourly",True),("hourly",False),("full_day",False)])
def test_hourly_and_non_deductible_leave_never_write_ledger(system,kind,deduct):
    system.types[0].deducts_balance = deduct
    item = submit(system,kind=kind,**({"start_time":"10:00","end_time":"11:01"} if kind=="hourly" else {}))
    decide(system,item)
    assert item.status == "approved" and system.ledger == [] and system.accounts == []
    if kind == "hourly": assert item.segments[0].duration_minutes == 61


@pytest.mark.parametrize("actor_index,owner_index,allowed",[(1,0,True),(2,1,True),(1,1,False),(2,0,False),(0,0,False),(3,0,False)])
def test_exact_approval_and_rejection_role_matrix(system,actor_index,owner_index,allowed):
    item = submit(system,actor=system.users[owner_index])
    if allowed:
        decide(system,item,actor=system.users[actor_index],decision="rejected",reason="غير مناسب")
        assert item.status == "rejected"
    else:
        with pytest.raises(services.LeaveError) as error:
            decide(system,item,actor=system.users[actor_index],decision="rejected",reason="غير مناسب")
        assert error.value.status == 403
    assert not system.ledger


def test_rejection_reason_required_and_never_deducts(system):
    item = submit(system)
    account = grant(system,item)
    with pytest.raises(services.LeaveError): decide(system,item,decision="rejected")
    decide(system,item,decision="rejected",reason="تعارض مع متطلبات العمل")
    assert system.balance(account) == 10
    assert item.segments[0].status == "rejected" and item.revision == 2
    assert system.audits[-1].action == "leave_request_rejected"


def test_negative_balance_requires_explicit_authorization_and_reason(system):
    item = submit(system)
    with pytest.raises(services.LeaveError): decide(system,item)
    assert item.status == "pending" and not system.ledger
    with pytest.raises(services.LeaveError): decide(system,item,negative=True)
    decide(system,item,negative=True,negative_reason="موافقة استثنائية موثقة")
    assert system.balance(system.accounts[0]) == -1
    assert item.negative_balance_approved_by_id == system.users[1].id
    assert item.negative_balance_approved_at == system.now
    assert system.audits[-1].action == "leave_negative_balance_authorized"


def test_director_only_can_authorize_leader_negative_balance(system):
    item = submit(system,actor=system.users[1])
    with pytest.raises(services.LeaveError): decide(system,item,negative=True,negative_reason="سبب")
    decide(system,item,actor=system.users[2],negative=True,negative_reason="موافقة المدير")
    assert item.negative_balance_approved_by_id == system.users[2].id


def test_no_reservation_grant_or_carryover_is_invented(system):
    item = submit(system)
    assert not system.accounts and not system.ledger
    unrelated = LeaveAccount(id=uuid.uuid4(),user_id=item.requester_id,leave_type_id=item.leave_type_id,leave_year_id=uuid.uuid4())
    system.accounts.append(unrelated)
    system.ledger.append(LeaveLedgerEntry(id=uuid.uuid4(),account_id=unrelated.id,entry_type="grant",days_delta=Decimal(100)))
    with pytest.raises(services.LeaveError): decide(system,item)
    assert item.status == "pending"
    assert all(e.entry_type == "grant" for e in system.ledger)


def test_year_accounts_are_separate_and_insufficient_second_year_blocks_all(system,monkeypatch):
    other_year = LeaveYear(id=uuid.uuid4(),status="open",code="2027",starts_on=date(2027,1,1),ends_on=date(2027,12,31))
    original = store.years
    monkeypatch.setattr(store,"years",lambda day: [other_year] if day.year == 2027 else original(day))
    item = submit(system,starts_on="2026-12-31",ends_on="2027-01-03")
    first = grant(system,item,"5")
    with pytest.raises(services.LeaveError): decide(system,item)
    assert system.balance(first) == 5
    assert not any(e.entry_type == "deduction" for e in system.ledger)
    decide(system,item,negative=True,negative_reason="عجز السنة الثانية")
    assert len(item.policy_snapshot["approval_balances"]) == 2
    assert sorted(Decimal(b["after_days"]) for b in item.policy_snapshot["approval_balances"]) == [-1,4]


@pytest.mark.parametrize("change",["holiday","schedule","overlap","year_closed","year_planned","impact","type_disabled","medical"])
def test_approval_rechecks_all_current_eligibility_inside_transaction(system,change):
    item = submit(system)
    grant(system,item)
    if change == "holiday": system.holidays.add(item.segments[0].work_date)
    elif change == "schedule": system.days[0].revision += 1
    elif change == "overlap":
        segment = item.segments[0]
        duplicate = SimpleNamespace(request_id=uuid.uuid4(),kind=segment.kind,status="pending",work_date=segment.work_date,
            starts_at=segment.starts_at,ends_at=segment.ends_at)
        from unittest.mock import patch
        with patch.object(store,"active_segments",return_value=[duplicate]):
            with pytest.raises(services.LeaveError): decide(system,item)
        return
    elif change == "year_closed": system.year.status = "closed"
    elif change == "year_planned": system.year.status = "planned"
    elif change == "impact": system.impacts.append(item.id)
    elif change == "type_disabled": system.types[0].is_active = False
    elif change == "medical": system.types[0].requires_medical_document = True
    with pytest.raises(services.LeaveError): decide(system,item)
    assert item.status == "pending"
    assert not any(e.entry_type == "deduction" for e in system.ledger)


def test_timely_submission_can_be_approved_after_start_without_resubmitting(system):
    item = submit(system)
    grant(system,item)
    decide(system,item,now=system.now+timedelta(days=3))
    assert item.status == "approved"


def test_rejected_elapsed_hourly_leave_is_needs_review_without_rewriting_attendance(system):
    item = submit(system,kind="hourly",start_time="10:00",end_time="11:00")
    decide(system,item,decision="rejected",reason="غير مناسب",now=system.now+timedelta(days=3))
    assert item.attendance_review_required
    assert item.status == "rejected" and not system.ledger and not system.records


@pytest.mark.parametrize("change",["version","actor_disabled","beneficiary_disabled","role_changed","request_version"])
def test_session_role_status_and_revision_are_rechecked(system,change):
    item = submit(system)
    grant(system,item)
    kwargs = {}
    if change == "version": kwargs["version"] = 2
    elif change == "actor_disabled": system.users[1].status = "disabled"
    elif change == "beneficiary_disabled": system.users[0].status = "disabled"
    elif change == "role_changed": system.users[0].role = "director"
    else: kwargs["revision"] = 3
    with pytest.raises(services.LeaveError): decide(system,item,**kwargs)
    assert not any(e.entry_type=="deduction" for e in system.ledger)


def test_summarized_account_cannot_be_deducted(system):
    item = submit(system)
    account = grant(system,item)
    account.summarized_at = system.now
    account.final_balance_days = Decimal(10)
    with pytest.raises(services.LeaveError): decide(system,item)


def test_arabic_ui_csrf_permissions_balances_and_duplicate_post(system):
    item = submit(system)
    grant(system,item)
    browser = client(system,system.users[1])
    tokens = hidden(browser,f"/leave/{item.id}/decision")
    assert browser.post(f"/leave/{item.id}/decision",data={"decision":"approved","confirm":"y"}).status_code == 400
    payload = {**tokens,"decision":"approved","reason":"","confirm":"y"}
    assert browser.post(f"/leave/{item.id}/decision",data={**payload,"reviewed_by_id":str(system.users[0].id)}).status_code == 400
    assert browser.post(f"/leave/{item.id}/decision",data=payload).status_code == 302
    assert browser.post(f"/leave/{item.id}/decision",data=payload).status_code == 409
    page = client(system).get(f"/leave/{item.id}")
    assert page.status_code == 200 and 'dir="rtl"' in page.text
    assert "9 أيام" in page.text and "مقبول" in page.text
    assert "اتخاذ قرار" not in page.text


def test_director_can_only_open_leader_decision_employee_only_reads_own(system):
    employee = submit(system)
    leader = submit(system,actor=system.users[1])
    director = client(system,system.users[2])
    assert director.get(f"/leave/{employee.id}/decision").status_code == 403
    assert director.get(f"/leave/{leader.id}/decision").status_code == 200
    assert client(system).get(f"/leave/{employee.id}/decision").status_code == 403
    assert client(system,system.users[3]).get(f"/leave/{employee.id}").status_code == 403


@pytest.mark.parametrize("locale", ["ar", "en"])
def test_decision_deficit_warning_and_optional_sections(system, locale):
    item = submit(system)
    browser = client(system, system.users[1])
    browser.set_cookie("teamattendance_language", locale)
    url = f"/leave/{item.id}/decision"
    response = browser.get(url)
    assert response.status_code == 200
    assert 'data-negative-balance' in response.text
    assert 'name="allow_negative"' in response.text and 'name="negative_reason"' in response.text
    assert 'name="decision"' in response.text and 'value="approved"' in response.text and 'value="rejected"' in response.text
    assert ('<bdi dir="ltr">-1 '+('\u064a\u0648\u0645' if locale == 'ar' else 'day')+'</bdi>') in response.text
    grant(system, item, "2")
    response = browser.get(url)
    assert response.status_code == 200 and 'data-negative-balance' not in response.text
    assert 'name="allow_negative"' not in response.text and 'name="negative_reason"' not in response.text
    page = browser.get(f"/leave/{item.id}")
    assert 'documents/' not in page.text and 'medical' not in page.text.lower()
    item.leave_type.deducts_balance = False
    item.leave_type.requires_medical_document = True
    page = browser.get(f"/leave/{item.id}")
    assert f'/documents/leave/{item.id}' in page.text or 'certificate' in page.text.lower() or 'شهادة' in page.text
    assert 'aria-label="Leave balance"' not in page.text and 'aria-label="رصيد الإجازة"' not in page.text


def test_hourly_leave_never_offers_negative_day_authorization(system):
    item = submit(system, kind="hourly", start_time="11:00", end_time="12:00")
    grant(system, item, "-2")
    page = client(system, system.users[1]).get(f"/leave/{item.id}/decision")
    assert page.status_code == 200
    assert 'data-negative-balance' not in page.text and 'name="allow_negative"' not in page.text


def test_ledger_failure_rolls_back_without_commit_and_error_is_sanitized(system,monkeypatch):
    item = submit(system)
    grant(system,item)
    browser = client(system,system.users[1])
    tokens = hidden(browser,f"/leave/{item.id}/decision")
    original = store.add
    def fail(entity):
        if isinstance(entity,LeaveLedgerEntry): raise IntegrityError("hidden",None,Exception("private-detail"))
        original(entity)
    monkeypatch.setattr(store,"add",fail)
    before = len(system.commits)
    response = browser.post(f"/leave/{item.id}/decision",data={**tokens,"decision":"approved","confirm":"y"})
    assert response.status_code == 409 and "private-detail" not in response.text
    assert len(system.commits) == before and "rollback" in system.guards
    assert not any(e.entry_type=="deduction" for e in system.ledger)


def test_approved_daily_state_matches_existing_attendance_exemption_query(system,monkeypatch):
    from app.attendance import store as attendance_store
    from sqlalchemy.dialects import postgresql
    item = submit(system)
    grant(system,item)
    queries = []
    def scalar(query):
        queries.append(str(query.compile(dialect=postgresql.dialect())))
        segment = item.segments[0]
        return segment.id if item.status in ("approved","partially_cancelled") and segment.status == "approved" and segment.kind == "full_day" else None
    monkeypatch.setattr(attendance_store,"db",SimpleNamespace(session=SimpleNamespace(scalar=scalar)))
    assert not attendance_store.approved_full_leave(item.requester_id,item.segments[0].work_date)
    decide(system,item)
    assert attendance_store.approved_full_leave(item.requester_id,item.segments[0].work_date)
    assert "leave_segments.status =" in queries[-1] and "leave_requests.status IN" in queries[-1]


@pytest.mark.parametrize("owner,reviewer", [(0, 1), (1, 2)])
def test_late_sick_approval_uses_submission_time_without_rewriting_attendance(system, owner, reviewer):
    from copy import deepcopy
    from test_leave import data
    system.types[0].is_sick = True
    submitted = datetime(2026, 11, 4, 6, tzinfo=timezone.utc)
    item = services.submit(system.users[owner].id, 1,
        data(system, starts_on="2026-10-05", ends_on="2026-10-05"), uuid.uuid4(), submitted)
    account = grant(system, item, "2")
    record = SimpleNamespace(status="needs_review", review_status="pending")
    system.records[(item.requester_id, item.segments[0].work_date)] = record
    original_schedule = deepcopy(item.segments[0].schedule_snapshot)
    decide(system, item, actor=system.users[reviewer], now=submitted + timedelta(days=45))
    assert item.status == "approved" and system.balance(account) == 1
    assert record.status == "needs_review" and record.review_status == "pending"
    assert system.records[(item.requester_id, item.segments[0].work_date)] is record
    assert item.segments[0].schedule_snapshot == original_schedule
    assert not item.attendance_review_required and not system.impacts


@pytest.mark.parametrize("owner,reviewer", [(0, 1), (1, 2)])
@pytest.mark.parametrize("locale", ["ar", "en"])
@pytest.mark.parametrize("late", [True, False])
def test_late_sick_badge_on_details_and_decision_for_authorized_reviewers(system, owner, reviewer, locale, late):
    system.types[0].is_sick = True
    day = "2026-10-04" if late else "2026-11-02"
    item = submit(system, actor=system.users[owner], starts_on=day, ends_on=day)
    browser = client(system, system.users[reviewer])
    browser.set_cookie("teamattendance_language", locale)
    for suffix in ("", "/decision"):
        response = browser.get(f"/leave/{item.id}{suffix}")
        assert response.status_code == 200
        assert ('data-submitted-late' in response.text) == late
        if late:
            assert ("قُدّم الطلب بعد بدء الإجازة بـ 28 يوم" if locale == "ar" else "Submitted 28 days after the leave started") in response.text
    if owner == 0:
        assert 'data-submitted-late' not in client(system).get(f"/leave/{item.id}").text


def test_same_day_late_sick_is_zero_calendar_days_and_hourly_review_is_preserved(system):
    from test_leave import data
    system.types[0].is_sick = True
    submitted = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
    item = services.submit(system.users[0].id, 1, data(system, kind="hourly", starts_on="2026-11-01",
        ends_on="2026-11-01", start_time="11:00", end_time="12:00"), uuid.uuid4(), submitted)
    assert services.late_submission_days(item) == 0 and item.attendance_review_required
    decide(system, item, now=submitted + timedelta(days=1))
    assert item.status == "approved" and item.attendance_review_required and not system.ledger


@pytest.mark.parametrize("kind",["full_day","hourly"])
def test_redundant_negative_authorization_rejected(system,kind):
    item = submit(system,kind=kind,**({"start_time":"10:00","end_time":"11:00"} if kind=="hourly" else {}))
    grant(system,item)
    with pytest.raises(services.LeaveError): decide(system,item,negative=True,negative_reason="سبب")
    assert item.status == "pending" and not any(e.entry_type=="deduction" for e in system.ledger)


def test_missing_rejection_reason_and_confirmation_are_enforced_on_http(system):
    item = submit(system)
    browser = client(system,system.users[1])
    tokens = hidden(browser,f"/leave/{item.id}/decision")
    assert browser.post(f"/leave/{item.id}/decision",data={**tokens,"decision":"rejected","confirm":"y"}).status_code == 422
    assert browser.post(f"/leave/{item.id}/decision",data={**tokens,"decision":"rejected","reason":"سبب"}).status_code == 422
    assert browser.post(f"/leave/{item.id}/decision",data={**tokens,"decision":"rejected","reason":"سبب","confirm":"y"}).status_code == 302


def test_current_type_deduction_policy_is_captured_at_approval(system):
    item = submit(system)
    system.types[0].deducts_balance = False
    decide(system,item)
    assert item.policy_snapshot["deducts_balance"] is False and not system.ledger


def test_revalidate_reproduces_equivalent_timezone_snapshot_mismatch(system):
    """Raw snapshots differ; real revalidation accepts equivalent aware instants."""
    from copy import deepcopy
    from app.attendance.services import schedule_snapshot

    item = submit(system)
    segment = item.segments[0]
    day = next(d for d in system.days if d.id == segment.workday_id)
    stored = deepcopy(segment.schedule_snapshot)
    start,end = day.starts_at,day.ends_at
    assert start.tzinfo is not None and end.tzinfo is not None
    assert start.utcoffset() == end.utcoffset() == timedelta(0)
    assert stored == schedule_snapshot(day)
    assert decisions.revalidate(item,[segment]) is system.types[0]

    # Simulate the aware values returned by a connection using UTC+02:00.
    offset = timezone(timedelta(hours=2))
    day.starts_at,day.ends_at = start.astimezone(offset),end.astimezone(offset)
    segment.starts_at,segment.ends_at = day.starts_at,day.ends_at
    assert day.starts_at.tzinfo is not None and day.ends_at.tzinfo is not None
    assert day.starts_at.utcoffset() == day.ends_at.utcoffset() == timedelta(hours=2)
    assert day.starts_at == start and day.ends_at == end
    shifted = schedule_snapshot(day)
    assert {key for key in stored if stored[key] != shifted[key]} == {"start","end"}
    commits = len(system.commits)
    # Both stored representations must work against either freshly read offset.
    for zone in (timezone.utc,offset):
        day.starts_at,day.ends_at = start.astimezone(zone),end.astimezone(zone)
        segment.starts_at,segment.ends_at = day.starts_at,day.ends_at
        for historical in (stored,shifted):
            segment.schedule_snapshot = historical
            before = deepcopy(historical)
            assert decisions.revalidate(item,[segment]) is system.types[0]
            assert segment.schedule_snapshot is historical and historical == before
    # Genuine instant/metadata changes and naive timestamps remain mismatches.
    for change in (
            {"start":(start+timedelta(minutes=1)).isoformat()},
            {"revision":stored["revision"]+1},
            {"start":start.replace(tzinfo=None).isoformat()}):
        segment.schedule_snapshot = {**stored,**change}
        before = deepcopy(segment.schedule_snapshot)
        with pytest.raises(services.LeaveError) as rejected:
            decisions.revalidate(item,[segment])
        assert rejected.value.status == 409 and segment.schedule_snapshot == before
    segment.schedule_snapshot = stored
    assert len(system.commits) == commits and not system.ledger and item.status == "pending"
