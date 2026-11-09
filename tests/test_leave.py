"""Pending leave domain/HTTP tests; engine connections are explicitly forbidden."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import re
import time as clock
import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app import create_app
from app.accounts import store as accounts
from app.auth import store as auth
from app.attendance import store as calendar
from app.attendance.rules import period
from app.leave import services, store
from app.models import AuditLog, LeaveRequest, LeaveType, LeaveYear, ScheduleRule, User, Workday
from app.models import Notification
from app.notifications import store as notification_store
from app.documents import store as document_store
from app.leave import cancellation_store
from app.leave import finance_store

UTC = timezone.utc


@pytest.fixture
def system(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Offline leave tests cannot connect to any database")
    event.listen(Engine, "do_connect", forbidden)
    now = datetime(2026, 11, 1, 6, tzinfo=UTC)
    users = [User(id=uuid.uuid4(), role=role, status="active", session_version=1,
        must_change_password=False, display_name=role, email_normalized=role+"@example.invalid",
        password_hash="offline", created_at=now) for role in ("employee", "team_leader", "director", "employee")]
    types = [LeaveType(id=uuid.uuid4(), code="annual", name="سنوية", is_active=True,
        is_sick=False, deducts_balance=True, requires_medical_document=False)]
    year = LeaveYear(id=uuid.uuid4(), code="2026", starts_on=date(2026,1,1), ends_on=date(2026,12,31), status="open")
    baseline = ScheduleRule(id=uuid.uuid4(), effective_from=date(2026,1,1), start_local=time(10), end_local=time(16),
        created_by_id=users[1].id)
    days, requests, audits, commits, guards, records, notifications = [], [], [], [], [], {}, []
    holidays = set()
    def find_user(key):
        return next((u for u in users if str(u.id) == str(key)), None)
    def add(item):
        if isinstance(item, LeaveRequest):
            item.requester = find_user(item.requester_id)
            item.leave_type = next(t for t in types if t.id == item.leave_type_id)
            requests.append(item)
        elif isinstance(item, Workday): days.append(item)
        elif isinstance(item, AuditLog): audits.append(item)
        elif isinstance(item, Notification): notifications.append(item)
        else: pytest.fail("Unexpected persistence outside Phase A")
    def active(key):
        return [s for r in requests if r.requester_id == key and r.status in store.ACTIVE
            for s in r.segments if s.status in store.ACTIVE]
    def commit():
        for r in requests:
            assert len({s.work_date for s in r.segments}) == len(r.segments)
            assert all(s.kind == r.kind and s.request_id == r.id and s.user_id == r.requester_id for s in r.segments)
            for s in r.segments:
                assert s.duration_minutes == int((s.ends_at-s.starts_at).total_seconds()//60)
                assert (s.day_quantity == 1 and s.duration_minutes in (360,480)) if s.kind == "full_day" else (s.day_quantity == 0 and s.duration_minutes >= 60)
        commits.append(True)
    monkeypatch.setattr(auth, "get_user", find_user)
    monkeypatch.setattr(store, "lock_user", lambda key: (guards.append("actor"), find_user(key))[1])
    monkeypatch.setattr(store, "lock_leader", lambda: (guards.append("leader"), users[1] if users[1].status == "active" else None)[1])
    monkeypatch.setattr(store, "types", lambda: [t for t in types if t.is_active])
    monkeypatch.setattr(store, "leave_type", lambda key: next((t for t in types if t.id == key), None))
    monkeypatch.setattr(store, "years", lambda day: [year] if year.starts_on <= day <= year.ends_on and year.status != "closed" else [])
    monkeypatch.setattr(finance_store, "year", lambda key, lock=False: year if key == year.id else None)
    monkeypatch.setattr(store, "get_request", lambda key, lock=False: next((r for r in requests if r.id == key), None))
    monkeypatch.setattr(store, "operation", lambda key: next((r for r in requests if r.operation_id == key), None))
    monkeypatch.setattr(store, "active_segments", active)
    monkeypatch.setattr(store, "listing", lambda owner, page, reviewer=None: ([r for r in requests if owner is None or r.requester_id == owner][(page-1)*20:page*20], len([r for r in requests if owner is None or r.requester_id == owner])))
    monkeypatch.setattr(store, "retention_months", lambda: 6)
    monkeypatch.setattr(store, "account", lambda *args, **kwargs: None)
    monkeypatch.setattr(notification_store,"add",add)
    monkeypatch.setattr(notification_store,"active_directors",lambda: [u for u in users if u.role == "director" and u.status == "active"])
    monkeypatch.setattr(notification_store,"pending_decision_ids",lambda user,items: {r.id for r in requests
        if r.status == "pending" and r.requester_id != user.id and
        ((user.role == "director" and r.requester.role == "team_leader") or
         (user.role == "team_leader" and r.requester.role == "employee"))})
    monkeypatch.setattr(document_store,"for_request",lambda key: [])
    monkeypatch.setattr(cancellation_store,"requests",lambda key: [])
    monkeypatch.setattr(cancellation_store,"restoration_totals",lambda items: {})
    monkeypatch.setattr(cancellation_store,"pending_for_requests",lambda items, reviewer: {})
    monkeypatch.setattr(notification_store,"cancellation_links",lambda items: {})
    monkeypatch.setattr(cancellation_store,"approved_intervals",lambda key: [])
    for repo in (store, accounts, calendar):
        monkeypatch.setattr(repo, "add", add)
    for repo in (store, calendar):
        monkeypatch.setattr(repo, "flush", lambda: guards.append("flush"))
    monkeypatch.setattr(store, "commit", commit)
    monkeypatch.setattr(store, "rollback", lambda: guards.append("rollback"))
    monkeypatch.setattr(store, "defer_identity", lambda: guards.append("deferred"))
    monkeypatch.setattr(store, "check_identity", lambda: guards.append("immediate"))
    monkeypatch.setattr(calendar, "day", lambda key: next((d for d in days if d.work_date == key), None))
    monkeypatch.setattr(calendar, "rule", lambda key: baseline)
    monkeypatch.setattr(calendar, "holiday", lambda key: SimpleNamespace(id=uuid.uuid4()) if key in holidays else None)
    monkeypatch.setattr(calendar, "record", lambda user, day: records.get((user,day)))
    monkeypatch.setattr("app.leave.now_utc", lambda: now)
    app = create_app({"TESTING":True, "SECRET_KEY":"offline-leave-test-key", "SQLALCHEMY_DATABASE_URI":"sqlite:///:memory:"})
    try:
        yield SimpleNamespace(app=app, users=users, types=types, year=year, baseline=baseline, days=days,
            requests=requests, audits=audits, commits=commits, guards=guards, holidays=holidays, records=records, now=now,notifications=notifications)
    finally:
        event.remove(Engine, "do_connect", forbidden)


def data(system, **changes):
    return {"leave_type_id":str(system.types[0].id), "kind":"full_day", "starts_on":"2026-11-02",
        "ends_on":"2026-11-02", "start_time":"", "end_time":"", "reason":"راحة", **changes}


def submit(system, actor=None, **changes):
    actor = actor or system.users[0]
    return services.submit(actor.id, actor.session_version, data(system, **changes), uuid.uuid4(), system.now)


def edit(system, item, **changes):
    return services.edit(item.requester_id, 1, item.id, item.revision, data(system, **changes), "تغيير الخطة", system.now)


def client(system, user=None):
    user = user or system.users[0]
    result = system.app.test_client()
    with result.session_transaction() as session:
        session.update(_user_id=str(user.id), session_version=user.session_version, last_activity=clock.time())
    return result


def hidden(client, path):
    response = client.get(path)
    assert response.status_code == 200
    return dict(re.findall(r'name="([^"]+)"[^>]*type="hidden"[^>]*value="([^"]*)"', response.get_data(as_text=True)))


def test_daily_six_and_eight_hour_days_each_one_day(system):
    item = submit(system)
    system.baseline.end_local = time(18)
    other = submit(system, starts_on="2026-11-03", ends_on="2026-11-03")
    assert [s.duration_minutes for r in (item,other) for s in r.segments] == [360,480]
    assert all(s.day_quantity == 1 for r in (item,other) for s in r.segments)
    assert system.guards[:2] == ["leader","actor"]
    assert system.audits[0].action == "leave_request_created"


@pytest.mark.parametrize("end,valid", [("11:00",True),("11:01",True),("10:59",False),("10:00",False),("09:59",False),("16:01",False),("11:00:00",False),("25:00",False)])
def test_hourly_minute_precision_bounds(system,end,valid):
    if valid:
        item = submit(system, kind="hourly", start_time="10:00", end_time=end)
        assert item.segments[0].day_quantity == 0
        assert item.segments[0].duration_minutes in (60,61)
    else:
        with pytest.raises((services.LeaveError, __import__('app.attendance.rules',fromlist=['AttendanceError']).AttendanceError)):
            submit(system, kind="hourly", start_time="10:00", end_time=end)
        assert not system.commits


def test_weekends_excluded_and_exceptional_workday_allowed(system):
    with pytest.raises(services.LeaveError):
        submit(system, starts_on="2026-11-06", ends_on="2026-11-07")
    for day in system.days:
        day.kind, day.is_working_day = "exceptional_workday", True
        day.starts_at, day.ends_at = period(day.work_date,16)
        day.start_local, day.end_local, day.scheduled_minutes = time(10),time(16),360
    item = submit(system, starts_on="2026-11-06", ends_on="2026-11-07")
    assert len(item.segments) == 2


def test_range_skips_weekends_holidays(system):
    system.holidays.add(date(2026,11,4))
    item = submit(system, starts_on="2026-11-02", ends_on="2026-11-08")
    assert [s.work_date.day for s in item.segments] == [2,3,5,8]


@pytest.mark.parametrize("status",["pending","approved","partially_cancelled"])
def test_active_overlap_and_one_hourly_per_day(system,status):
    item = submit(system,kind="hourly",start_time="10:00",end_time="11:00")
    item.status = item.segments[0].status = status
    with pytest.raises(services.LeaveError):
        submit(system, kind="hourly",start_time="11:00",end_time="12:00")
    with pytest.raises(services.LeaveError):
        submit(system)


@pytest.mark.parametrize("status",["cancelled","rejected","withdrawn"])
def test_inactive_requests_do_not_block_new_hourly(system,status):
    old = submit(system,kind="hourly",start_time="10:00",end_time="11:00")
    old.status = old.segments[0].status = status
    new = submit(system,kind="hourly",start_time="10:00",end_time="11:00")
    assert new.id != old.id
    assert len(system.requests) == 2


def test_half_open_interval_touching_is_not_overlap(system):
    item = submit(system)
    old = item.segments[0]
    # A different-kind adjacent interval isolates overlap semantics from hourly-per-day uniqueness.
    services.overlaps(item.requester_id,"hourly",[{"work_date":old.work_date,"starts_at":old.ends_at,"ends_at":old.ends_at+timedelta(hours=1)}])
    with pytest.raises(services.LeaveError):
        services.overlaps(item.requester_id,"hourly",[{"work_date":old.work_date,"starts_at":old.ends_at-timedelta(minutes=1),"ends_at":old.ends_at+timedelta(hours=1)}])


def test_change_both_directions_and_dates_preserves_rows_and_history(system):
    item = submit(system, ends_on="2026-11-03")
    original_ids = {s.id for s in item.segments}
    edit(system,item,kind="hourly", starts_on="2026-11-03",ends_on="2026-11-03",start_time="11:00",end_time="12:01")
    assert item.revision == 2
    assert [s.status for s in item.segments] == ["withdrawn","pending"]
    assert all(s.kind == "hourly" and s.day_quantity == 0 for s in item.segments)
    edit(system,item)
    assert item.kind == "full_day" and item.revision == 3
    assert {s.id for s in item.segments} == original_ids
    assert len(item.policy_snapshot["draft_history"]) == 2
    assert item.policy_snapshot["draft_history"][0]["previous"]["kind"] == "full_day"
    assert system.guards.count("deferred") == system.guards.count("immediate") == 2
    assert system.audits[-1].action == "leave_request_type_changed"


def test_withdraw_requires_ownership_pending_revision_and_reason(system):
    item = submit(system)
    for actor,key,reason in [(system.users[1],1,"سحب"),(system.users[0],2,"سحب"),(system.users[0],1,"")]:
        with pytest.raises(services.LeaveError):
            services.withdraw(actor.id,1,item.id,key,reason,system.now)
    services.withdraw(item.requester_id,1,item.id,1,"تغيرت الخطة",system.now)
    assert item.status == item.segments[0].status == "withdrawn"
    assert system.audits[-1].action == "leave_request_withdrawn"
    with pytest.raises(services.LeaveError):
        edit(system,item)


@pytest.mark.parametrize("field,value",[("is_active",False)])
def test_unavailable_leave_types_blocked_in_service_and_choices(system,field,value):
    setattr(system.types[0],field,value)
    assert store.types() == []
    with pytest.raises(services.LeaveError): submit(system)


def test_request_requires_valid_year_and_schedule(system):
    system.year.status = "closed"
    with pytest.raises(services.LeaveError): submit(system)
    assert not system.commits


def test_normal_retroactive_blocked_sick_thirty_calendar_days(system):
    with pytest.raises(services.LeaveError): submit(system,starts_on="2026-10-29",ends_on="2026-10-29")
    system.types[0].is_sick = True
    item = submit(system,starts_on="2026-10-29",ends_on="2026-10-29")
    assert item.status == "pending"
    assert submit(system,starts_on="2026-10-25",ends_on="2026-10-25").status == "pending"
    with pytest.raises(services.LeaveError): submit(system,starts_on="2026-10-01",ends_on="2026-10-01")


@pytest.mark.parametrize("days", [1, 7, 29, 30])
@pytest.mark.parametrize("kind", ["full_day", "hourly"])
def test_late_sick_calendar_window_including_day_thirty(system, days, kind):
    system.types[0].is_sick = True
    now = datetime(2026, 11, 4, 6, tzinfo=UTC)
    first = date(2026, 11, 4) - timedelta(days=days)
    payload = data(system, starts_on=first.isoformat(), ends_on=first.isoformat(), kind=kind,
                   **({"start_time":"11:00", "end_time":"12:00"} if kind == "hourly" else {}))
    item = services.submit(system.users[0].id, 1, payload, uuid.uuid4(), now)
    assert item.status == "pending" and services.late_submission_days(item) == days


@pytest.mark.parametrize("locale,expected", [
    ("en", "Sick leave can be submitted up to 30 days after it starts. For older dates, ask your team leader."),
    ("ar", "يمكن تقديم الإجازة المرضية حتى 30 يومًا بعد بدايتها. للتواريخ الأقدم، تواصل مع قائد الفريق."),
])
def test_sick_day_thirty_one_rejected_with_specific_message(system, locale, expected):
    from flask_babel import force_locale
    system.types[0].is_sick = True
    with system.app.test_request_context(), force_locale(locale):
        with pytest.raises(services.LeaveError) as error:
            services.submit(system.users[0].id, 1,
                data(system, starts_on="2026-10-04", ends_on="2026-10-04"), uuid.uuid4(),
                datetime(2026, 11, 4, 6, tzinfo=UTC))
    assert error.value.message == expected and error.value.status == 422
    assert not system.requests and not system.commits


def test_sick_limit_uses_cairo_date_and_original_first_day(system):
    system.types[0].is_sick = True
    # UTC is still Nov 3, but Cairo is Nov 4: Oct 4 is already 31 calendar days ago.
    with pytest.raises(services.LeaveError):
        services.submit(system.users[0].id, 1, data(system, starts_on="2026-10-04", ends_on="2026-10-04"),
                        uuid.uuid4(), datetime(2026, 11, 3, 23, 30, tzinfo=UTC))
    # Do not reset the clock to the first eligible Sunday after an excluded Friday/Saturday.
    with pytest.raises(services.LeaveError):
        services.submit(system.users[0].id, 1, data(system, starts_on="2026-10-02", ends_on="2026-10-04"),
                        uuid.uuid4(), datetime(2026, 11, 2, 6, tzinfo=UTC))
    # Even if all earlier dates are holidays, the selected first date remains the limit's basis.
    system.holidays.update(date(2026, 10, 4) + timedelta(days=offset) for offset in range(31))
    with pytest.raises(services.LeaveError):
        services.submit(system.users[0].id, 1, data(system, starts_on="2026-10-04", ends_on="2026-11-04"),
                        uuid.uuid4(), datetime(2026, 11, 4, 6, tzinfo=UTC))
    assert not system.requests


@pytest.mark.parametrize("coverage", ["closed", "outside"])
def test_late_sick_still_requires_nonclosed_year_coverage(system, coverage):
    from flask_babel import force_locale
    system.types[0].is_sick = True
    if coverage == "closed":
        system.year.status = "closed"
    else:
        system.year.starts_on = date(2026, 11, 1)
    with system.app.test_request_context(), force_locale("en"):
        with pytest.raises(services.LeaveError) as error:
            submit(system, starts_on="2026-10-29", ends_on="2026-10-29")
    assert error.value.status == 409
    assert error.value.message == "Ask your team leader to check the year dates. Each workday must fall in one leave year, which must not be closed."
    assert not system.requests and not system.commits


@pytest.mark.parametrize("status", ["pending", "approved"])
def test_late_sick_still_rejects_overlapping_leave(system, status):
    system.types[0].is_sick = True
    item = submit(system, starts_on="2026-10-29", ends_on="2026-10-29")
    item.status = item.segments[0].status = status
    with pytest.raises(services.LeaveError) as error:
        submit(system, starts_on="2026-10-29", ends_on="2026-10-29")
    assert error.value.status == 409 and len(system.requests) == 1


@pytest.mark.parametrize("locale", ["ar", "en"])
@pytest.mark.parametrize("owner", [0, 1])
def test_late_sick_submission_flash_and_form_guidance(system, locale, owner):
    system.types[0].is_sick = True
    browser = client(system, system.users[owner])
    browser.set_cookie("teamattendance_language", locale)
    fields = hidden(browser, "/leave/new")
    page = browser.get("/leave/new")
    assert ("30 يومًا" if locale == "ar" else "30 days") in page.text
    response = browser.post("/leave/new", data={**fields, **data(system, starts_on="2026-10-29", ends_on="2026-10-29"), "confirm":"y"})
    assert response.status_code == 302
    page = browser.get(response.location)
    if owner == 0:
        expected = "قُدّم الطلب متأخرًا. سيقرر قائد الفريق." if locale == "ar" else "Submitted late. Your team leader will decide."
    else:
        expected = "قُدّم الطلب متأخرًا. سيقرر المدير." if locale == "ar" else "Submitted late. The director will decide."
    assert expected in page.text


def test_hourly_after_checkin_marks_attendance_review(system):
    system.records[(system.users[0].id,date(2026,11,2))] = SimpleNamespace(check_in_at=system.now)
    item = submit(system,kind="hourly",start_time="12:00",end_time="13:00")
    assert item.attendance_review_required


@pytest.mark.parametrize("role,status,version",[("director","active",1),("employee","disabled",1),("employee","active",2)])
def test_mutation_reauthorizes_under_lock(system,role,status,version):
    system.users[0].role,system.users[0].status = role,status
    with pytest.raises(services.LeaveError):
        services.submit(system.users[0].id,version,data(system),uuid.uuid4(),system.now)
    assert not system.commits


def test_create_operation_replay_is_rejected_without_new_request(system):
    key = uuid.uuid4()
    services.submit(system.users[0].id,1,data(system),key,system.now)
    with pytest.raises(services.LeaveError): services.submit(system.users[0].id,1,data(system),key,system.now)
    assert len(system.requests) == len(system.commits) == 1


def test_arabic_rtl_create_details_and_post_csrf(system):
    browser = client(system)
    tokens = hidden(browser,"/leave/new")
    assert "csrf_token" in tokens and "operation_token" in tokens
    assert browser.post("/leave/new",data={**data(system),"confirm":"y"}).status_code == 400
    response = browser.post("/leave/new",data={**tokens,**data(system),"confirm":"y"})
    assert response.status_code == 302
    page = browser.get(response.location)
    assert page.status_code == 200
    assert 'lang="ar"' in page.text and 'dir="rtl"' in page.text
    assert "يوم واحد" in page.text
    assert browser.post("/leave/new",data={**tokens,**data(system),"confirm":"y"}).status_code == 409


@pytest.mark.parametrize("locale", ["ar", "en"])
@pytest.mark.parametrize("kind,last,partial,days", [
    ("full_day","2026-11-02",False,1),
    ("full_day","2026-11-04",False,3),
    ("full_day","2026-11-04",True,3),
    ("hourly","2026-11-02",False,0),
])
def test_leave_list_periods_and_original_partly_cancelled_range(system, locale, kind, last, partial, days):
    from app.models import LeaveSegment
    from app.leave import leave_period
    item = submit(system, kind=kind, ends_on=last,
        **({"start_time":"10:00", "end_time":"12:00"} if kind == "hourly" else {}))
    if partial:
        item.status = "partially_cancelled"
        for segment in item.segments: segment.status = "approved"
        item.segments[0].status = "cancelled"
    # A retired draft must not widen the range or change the duration.
    item.segments.append(LeaveSegment(id=uuid.uuid4(),work_date=date(2026,10,1),status="withdrawn"))
    assert leave_period(item)["days"] == days
    browser = client(system)
    browser.set_cookie("teamattendance_language", locale)
    response = browser.get("/leave/")
    assert response.status_code == 200 and 'table-responsive' in response.text
    assert '02/11/2026' in response.text and ('04/11/2026' in response.text) == (last == "2026-11-04")
    assert '01/10/2026' not in response.text
    if kind == "hourly": assert '10:00–12:00' in response.text and '120' in response.text
    if partial: assert ("ملغاة جزئيًا" if locale == "ar" else "Partly cancelled") in response.text
    for label in (("من","إلى","المدة") if locale == "ar" else ("From","To","Duration")):
        assert label in response.text


def test_read_permissions_and_team_leader_no_edit_of_other_request(system):
    item = submit(system)
    other = client(system,system.users[3])
    assert other.get(f"/leave/{item.id}").status_code == 403
    assert other.get(f"/leave/{item.id}/edit").status_code == 403
    for user in system.users[1:3]:
        browser = client(system,user)
        assert browser.get("/leave/").status_code == 200
        assert browser.get(f"/leave/{item.id}").status_code == 200
        assert browser.get(f"/leave/{item.id}/edit").status_code == 403
        assert browser.get(f"/leave/{item.id}/withdraw").status_code == 403
    assert client(system,system.users[2]).get("/leave/new").status_code == 403


def test_edit_and_withdraw_http_csrf_allowlist_and_confirmation(system):
    item = submit(system)
    browser = client(system)
    tokens = hidden(browser,f"/leave/{item.id}/edit")
    payload = {**tokens,**data(system,kind="hourly",start_time="10:00",end_time="11:00"),"confirm":"y","change_reason":"تعديل"}
    assert browser.post(f"/leave/{item.id}/edit",data={**payload,"status":"approved"}).status_code == 400
    assert browser.post(f"/leave/{item.id}/edit",data=payload).status_code == 302
    assert browser.post(f"/leave/{item.id}/edit",data=payload).status_code == 409
    tokens = hidden(browser,f"/leave/{item.id}/withdraw")
    assert browser.post(f"/leave/{item.id}/withdraw",data={**tokens,"reason":"إلغاء"}).status_code == 422
    assert browser.post(f"/leave/{item.id}/withdraw",data={**tokens,"reason":"إلغاء","confirm":"y"}).status_code == 302


def test_signed_create_token_cannot_be_forged_or_transferred(system):
    browser = client(system)
    tokens = hidden(browser,"/leave/new")
    assert browser.post("/leave/new",data={**tokens,**data(system),"confirm":"y","operation_token":"forged"}).status_code == 400
    other = client(system,system.users[3])
    own = hidden(other,"/leave/new")
    assert other.post("/leave/new",data={**own,**data(system),"confirm":"y","operation_token":tokens["operation_token"]}).status_code == 400


def test_team_leader_can_manage_own_pending_leave_only(system):
    item = submit(system, actor=system.users[1])
    browser = client(system,system.users[1])
    assert browser.get(f"/leave/{item.id}/edit").status_code == 200
    services.withdraw(item.requester_id,1,item.id,1,"تغيير الموعد",system.now)
    assert item.status == "withdrawn"


@pytest.mark.parametrize("status", ["approved","rejected","partially_cancelled","cancelled","withdrawn"])
def test_final_state_cannot_be_edited_or_withdrawn(system,status):
    item = submit(system)
    item.status = status
    with pytest.raises(services.LeaveError): edit(system,item)
    with pytest.raises(services.LeaveError): services.withdraw(item.requester_id,1,item.id,1,"سحب",system.now)


def test_pending_parent_with_approved_child_is_not_mutated(system):
    item = submit(system)
    item.segments[0].status = "approved"
    with pytest.raises(services.LeaveError): edit(system,item)
    assert item.segments[0].status == "approved"


def test_edit_requires_reason_and_matching_revision(system):
    item = submit(system)
    for revision, reason in [(1,""),(2,"تعديل")]:
        with pytest.raises(services.LeaveError):
            services.edit(item.requester_id,1,item.id,revision,data(system),reason,system.now)
    assert len(system.commits) == 1


def test_edit_retains_impact_review_flag_and_audits_ordinary_change(system):
    item = submit(system)
    item.attendance_review_required = True
    edit(system,item, starts_on="2026-11-03",ends_on="2026-11-03")
    assert item.attendance_review_required
    assert system.audits[-1].action == "leave_request_edited"
    assert system.audits[-1].old_values["segments"][0]["date"] == "2026-11-02"
    assert any(s.status == "withdrawn" for s in item.segments)


def test_type_change_flush_failure_cannot_commit_or_hide_database_error(system,monkeypatch):
    from sqlalchemy.exc import IntegrityError
    item = submit(system)
    browser = client(system)
    tokens = hidden(browser,f"/leave/{item.id}/edit")
    def fail():
        raise IntegrityError("suppressed",None,Exception("private-driver-detail"))
    monkeypatch.setattr(store,"flush",fail)
    response = browser.post(f"/leave/{item.id}/edit",data={**tokens,**data(system,kind="hourly",start_time="10:00",end_time="11:00"),
        "confirm":"y","change_reason":"تعديل"})
    assert response.status_code == 409
    assert "private-driver-detail" not in response.text
    assert "rollback" in system.guards and len(system.commits) == 1


def test_validation_rejects_unsupported_fields_and_duplicate_parameters(system):
    from werkzeug.datastructures import MultiDict
    browser = client(system)
    tokens = hidden(browser,"/leave/new")
    payload = {**tokens,**data(system),"confirm":"y"}
    assert browser.post("/leave/new",data={**payload,"requester_id":str(system.users[3].id)}).status_code == 400
    repeated = MultiDict(payload)
    repeated.add("kind","hourly")
    assert browser.post("/leave/new",data=repeated).status_code == 400
    assert not system.requests


def test_invalid_end_date_reports_arabic_validation_error(system):
    browser = client(system)
    tokens = hidden(browser,"/leave/new")
    response = browser.post("/leave/new",data={**tokens,**data(system,ends_on="invalid"),"confirm":"y"})
    assert response.status_code == 422
    assert "أدخل تاريخًا صحيحًا" in response.text
    assert not system.commits


def test_withdrawn_details_distinguish_current_revision_from_retired_draft_dates(system):
    item = submit(system,ends_on="2026-11-03")
    edit(system,item)
    assert len(item.segments) == 2 and len(item.policy_snapshot["current_segment_ids"]) == 1
    services.withdraw(item.requester_id,1,item.id,item.revision,"سحب",system.now)
    response = client(system).get(f"/leave/{item.id}")
    assert response.status_code == 200
    assert "02/11/2026" in response.text and "03/11/2026" not in response.text


def test_pagination_employee_scope_and_audit_allowlist(system):
    for offset in range(35):
        day = date(2026,11,2)+timedelta(days=offset)
        if day.weekday() not in (4,5):
            submit(system,starts_on=day.isoformat(),ends_on=day.isoformat())
    submit(system,actor=system.users[3])
    browser = client(system)
    assert browser.get("/leave/?page=0").status_code == 400
    assert browser.get("/leave/?page=bad").status_code == 400
    assert browser.get("/leave/").status_code == 200
    assert len(store.listing(system.users[0].id,1)[0]) == 20
    assert len(store.listing(system.users[0].id,2)[0]) == len(system.requests)-21
    import json
    audit_payload = json.dumps([a.new_values for a in system.audits])
    assert "password_hash" not in audit_payload and "session_version" not in audit_payload
