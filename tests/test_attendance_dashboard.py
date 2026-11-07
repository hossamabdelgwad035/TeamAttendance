"""Pure projections and mocked HTTP; only the query-count test opens disposable SQLite memory."""
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace as NS
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.dialects import postgresql

from app.attendance import dashboard, rules, store, services
from app.models import (User, AttendanceRecord, Workday, ScheduleRule, Holiday, LeaveRequest, LeaveSegment,
                        LeaveCancellationRequest, LeaveCancellationSegment)
from test_attendance import system

UTC = timezone.utc
DAY = date(2026, 11, 2)


def person(**changes):
    return NS(id=uuid.uuid4(), display_name="Synthetic", role="employee", status="active",
              created_at=datetime(2026, 1, 1, tzinfo=UTC), disabled_at=None, **changes)


def inputs():
    return dict(participants=[person()], records=[], workdays=[],
                schedules=[NS(effective_from=date(2026, 1, 1), end_local=time(16))],
                holidays=[], segments=[], cancellations=[])


def attendance(data, *, delay=0, out=True, status=None, auto=False):
    start, end = rules.period(DAY, 16)
    row = NS(user_id=data["participants"][0].id, work_date=DAY, scheduled_start_at=start,
             check_in_at=start + timedelta(minutes=delay), check_out_at=end if out else None,
             checkout_source="system_auto_checkout" if auto else "self_service" if out else None,
             status=status or ("completed" if out else "open"), review_status="not_required")
    if auto:
        row.check_out_at = end + timedelta(hours=12)
    if status in ("needs_review", "confirmed_absent", "excused", "voided"):
        row.check_in_at = row.check_out_at = None
        row.checkout_source = None
    data["records"].append(row)
    return row


def leave(data, kind="full_day", status="approved", minutes=360):
    start, _ = rules.period(DAY, 16)
    row = NS(id=uuid.uuid4(), user_id=data["participants"][0].id, work_date=DAY, kind=kind,
             status=status, starts_at=start, ends_at=start + timedelta(minutes=minutes),
             leave_review_required=False)
    data["segments"].append(row)
    return row


def result(data, now=None, start=DAY, end=DAY):
    return dashboard.aggregate(start, end, now or datetime(2026, 11, 4, 12, tzinfo=UTC), **data)


@pytest.mark.parametrize("state,expected", [
    ("present", "present"), ("late", "late"), ("open", "in_progress"),
    ("auto", "auto_checkout"), ("blank", "missing"), ("needs_review", "missing"),
    ("confirmed_absent", "absent"), ("excused", "excused"), ("voided", "voided")])
def test_daily_statuses_and_existing_metrics(state, expected, monkeypatch):
    data = inputs()
    record = None
    if state != "blank":
        record = attendance(data, delay=16 if state == "late" else 0, out=state != "open",
                            status=state if state in ("needs_review", "confirmed_absent", "excused", "voided") else None,
                            auto=state == "auto")
        if state == "auto": record.review_status = "pending"
    calls = []
    original = rules.metrics
    monkeypatch.setattr(rules, "metrics", lambda row: (calls.append(row), original(row))[1])
    report = result(data)
    row = report["rows"][0]
    assert row["status"] == expected
    assert calls == ([record] if record and record.check_in_at else [])
    assert report["totals"]["present"] == int(state in ("present", "late", "open", "auto"))
    assert report["totals"]["absent"] == int(state == "confirmed_absent")
    assert report["totals"]["missing"] == int(state in ("blank", "needs_review"))
    assert report["totals"]["late_minutes"] == (1 if state == "late" else 0)
    if state == "auto":
        assert row["review"] and report["totals"]["review"] == 1
    if state in ("blank", "needs_review"):
        assert not row["review"] and report["totals"]["review"] == 0


def test_not_yet_in_during_work_and_missing_without_maintenance():
    data = inputs()
    start, end = rules.period(DAY, 16)
    assert result(data, now=start + timedelta(hours=1))["rows"][0]["status"] == "not_in"
    report = result(data, now=end)
    assert report["rows"][0]["status"] == "missing" and report["totals"]["absent"] == 0
    assert report["totals"]["review"] == 0
    assert not data["records"]


def test_leave_conflict_counts_only_review_and_hourly_never_excuses_lateness():
    data = inputs()
    attendance(data, delay=20)
    segment = leave(data)
    report = result(data)
    assert report["rows"][0]["status"] == "conflict" and report["rows"][0]["late_minutes"] == 5
    assert report["totals"] == dict(present=0, late_count=0, late_minutes=0, missing=0, absent=0, leave=0, review=1)
    segment.kind, segment.ends_at = "hourly", segment.starts_at + timedelta(minutes=90)
    report = result(data)
    assert report["totals"]["present"] == 1 and report["totals"]["late_minutes"] == 5
    assert report["rows"][0]["hourly_minutes"] == 90 and report["totals"]["leave"] == 0


def test_full_leave_partial_cancellation_and_pending_leave():
    data = inputs()
    segment = leave(data)
    assert result(data)["totals"]["leave"] == 1
    segment.status = "partially_cancelled"
    data["cancellations"] = [NS(leave_segment_id=segment.id, starts_at=segment.starts_at + timedelta(hours=3), ends_at=segment.ends_at)]
    report = result(data)
    assert report["totals"]["leave"] == 0 and report["rows"][0]["partial_minutes"] == 180
    # Repeated/overlapping cancellation periods must not subtract twice.
    data["cancellations"] *= 2
    assert result(data)["rows"][0]["partial_minutes"] == 180
    segment.status = "pending"
    assert result(data)["rows"][0]["partial_minutes"] == 0


def test_hourly_cancellation_subtracts_only_approved_periods_in_loaded_data():
    data = inputs()
    segment = leave(data, kind="hourly", status="partially_cancelled", minutes=120)
    data["cancellations"] = [NS(leave_segment_id=segment.id, starts_at=segment.starts_at,
                               ends_at=segment.starts_at + timedelta(minutes=60))]
    row = result(data)["rows"][0]
    assert row["hourly_minutes"] == 60 and row["partial_minutes"] == 0
    assert not row["full_leave"]


def test_full_leave_with_prior_missing_case_or_confirmed_absence():
    data = inputs()
    record = attendance(data, status="needs_review")
    record.review_status = "pending"
    leave(data)
    assert result(data)["rows"][0]["status"] == "on_leave"
    record.status = "confirmed_absent"
    report = result(data)
    assert report["rows"][0]["status"] == "conflict"
    assert report["totals"]["leave"] == report["totals"]["absent"] == 0


def test_future_holiday_weekend_and_unconfigured_calendar_are_not_counted():
    data = inputs()
    data["holidays"] = [NS(holiday_date=DAY, is_active=True)]
    assert result(data)["rows"][0]["status"] == "day_off"
    data["holidays"] = []
    future = result(data, now=datetime(2026, 11, 1, tzinfo=UTC))
    assert future["rows"][0]["status"] == "future" and not any(future["totals"].values())
    friday = date(2026, 10, 30)
    assert result(data, start=friday, end=friday)["rows"][0]["status"] == "day_off"
    data["schedules"] = []
    report = result(data)
    assert report["rows"][0]["status"] == "not_scheduled" and not any(report["totals"].values())


def test_account_dates_inactive_users_and_director_excluded():
    data = inputs()
    user = data["participants"][0]
    start, end = rules.period(DAY, 16)
    user.created_at = end + timedelta(minutes=1)
    assert result(data)["rows"] == []
    user.created_at = start - timedelta(days=1)
    user.disabled_at = start
    assert result(data)["rows"] == []
    user.disabled_at = start - timedelta(days=1)
    assert result(data)["rows"] == []
    user.disabled_at = None
    user.status = "disabled"
    assert result(data)["summaries"] == []
    user.status, user.role = "active", "director"
    assert result(data)["rows"] == []


def test_aggregation_does_not_modify_loaded_evidence():
    from copy import deepcopy
    data = inputs()
    attendance(data, delay=16)
    leave(data, kind="hourly", minutes=90)
    before = deepcopy(data)
    result(data)
    assert data == before


def test_review_counts_only_saved_flags_hourly_flags_and_conflicts():
    data = inputs()
    record = attendance(data, auto=True)
    assert result(data)["totals"]["present"] == 1 and result(data)["totals"]["review"] == 0
    record.review_status = "pending"
    assert result(data)["totals"]["review"] == 1
    record.check_in_at = record.check_out_at = None
    record.checkout_source = None
    record.status = "needs_review"
    assert result(data)["rows"][0]["status"] == "missing" and result(data)["totals"]["review"] == 1
    data["records"].clear()
    segment = leave(data)
    segment.leave_review_required = True
    assert result(data)["totals"]["leave"] == 1 and result(data)["totals"]["review"] == 0
    segment.kind = "hourly"
    assert result(data)["totals"]["leave"] == 0 and result(data)["totals"]["review"] == 1


def test_dashboard_read_budget_offline_without_database(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock
    execute = Mock()
    execute.return_value.mappings.return_value = []
    monkeypatch.setattr(store, "db", NS(session=NS(execute=execute,no_autoflush=nullcontext())))
    for days in (1,31):
        execute.reset_mock()
        store.dashboard_data(DAY,DAY+timedelta(days=days-1))
        assert execute.call_count == 7
        assert all("FOR UPDATE" not in str(call.args[0].compile(dialect=postgresql.dialect())) for call in execute.call_args_list)


@pytest.mark.parametrize("day", [date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 7)])
def test_week_starts_sunday(day):
    start, end, preset = dashboard.select_range({"preset":"week"}, day)
    assert start == date(2026, 11, 1) and end == day and preset == "week"


def test_range_defaults_month_and_limit():
    assert dashboard.select_range({}, DAY)[:2] == (DAY, DAY)
    assert dashboard.select_range({"preset":"month"}, DAY)[:2] == (date(2026, 11, 1), DAY)
    assert dashboard.select_range({"preset":"custom", "start":"2026-01-01", "end":"2026-01-31"}, DAY)[:2] == (date(2026, 1, 1), date(2026, 1, 31))
    for args in ({"preset":"unknown"}, {"preset":"custom"},
                 {"preset":"custom", "start":"2026-01-01", "end":"2026-02-01"},
                 {"preset":"custom", "start":"2026-01-02", "end":"2026-01-01"}):
        with pytest.raises(rules.AttendanceError): dashboard.select_range(args, DAY)


@pytest.mark.parametrize("day,holiday,exceptional", [
    (date(2026, 11, 2), False, False), (date(2026, 11, 2), True, False),
    (date(2026, 11, 6), False, False), (date(2026, 11, 7), False, True),
    (date(2026, 7, 5), False, False)])
def test_calendar_equivalent_to_existing_build_day_offline(system, day, holiday, exceptional):
    if holiday: system.holidays[day] = NS(id=uuid.uuid4(), holiday_date=day, is_active=True)
    if exceptional:
        start, end = rules.period(day, 18)
        system.days.append(Workday(work_date=day, is_working_day=True, starts_at=start, ends_at=end,
                                  kind="exceptional_workday"))
    before = len(system.days)
    projected = dashboard.calendar_days(day, day, system.days, system.schedules, list(system.holidays.values()))[day]
    assert len(system.days) == before
    actual = services.build_day(day)  # Existing mock fixture only: this is never called by the dashboard.
    for key in ("work_date", "is_working_day", "starts_at", "ends_at", "kind"):
        assert getattr(projected, key) == getattr(actual, key)


def test_saved_calendar_keeps_precedence_over_later_rules_and_holidays(system):
    saved = services.build_day(DAY)
    original_start, original_end = saved.starts_at, saved.ends_at
    system.schedules.append(NS(effective_from=date(2026, 11, 1), end_local=time(18)))
    system.holidays[DAY] = NS(id=uuid.uuid4(), holiday_date=DAY, is_active=True)
    projected = dashboard.calendar_days(DAY, DAY, system.days, system.schedules, list(system.holidays.values()))[DAY]
    assert projected.is_working_day and projected.starts_at == original_start and projected.ends_at == original_end
    assert services.build_day(DAY) is saved


@pytest.fixture
def page_system(system, monkeypatch):
    data = inputs()
    data["participants"] = system.users
    monkeypatch.setattr(store, "dashboard_data", lambda start, end: data)
    return system


def browser(system, user):
    import time as clock
    client = system.app.test_client()
    with client.session_transaction() as session:
        session.update(_user_id=str(user.id), session_version=1, last_activity=clock.time() - 120)
    return client


@pytest.mark.parametrize("who,expected", [(0,403), (1,200), (2,200)])
@pytest.mark.parametrize("locale", ["ar", "en"])
def test_dashboard_permissions_render_and_poll_idle_exemption(page_system, who, expected, locale):
    client = browser(page_system, page_system.users[who])
    client.set_cookie("teamattendance_language", locale)
    with client.session_transaction() as session: last = session["last_activity"]
    response = client.get("/attendance/dashboard/live")
    assert response.status_code == expected
    with client.session_transaction() as session: assert session["last_activity"] == last
    response = client.get("/attendance/dashboard")
    assert response.status_code == expected
    if expected == 200:
        assert f'lang="{locale}"' in response.text and f'dir="{"rtl" if locale == "ar" else "ltr"}"' in response.text
        assert '/static/js/attendance-dashboard.js' in response.text
        assert '02/11/2026' in response.text and 'data-dashboard-live=' in response.text
        assert 'no-store' in response.headers['Cache-Control']
        assert '<details' not in response.text and 'data-dashboard-updated' in response.text
        assert 'title=' in response.text and 'data-label=' in response.text
        assert 'table mobile-cards' in response.text
        from html.parser import HTMLParser
        class Titles(HTMLParser):
            headers = 0
            cards = 0
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'th' and 'title' in attrs:
                    assert attrs.get('aria-label')
                    self.headers += 1
                if tag == 'div' and attrs.get('role') == 'group':
                    assert attrs.get('title') and attrs.get('aria-label')
                    self.cards += 1
        titles = Titles(); titles.feed(response.text)
        assert titles.headers == 8 and titles.cards == 5
        if locale == 'en':
            assert 'Updated at 10:00' in response.text and 'Up to 31 days' in response.text
            assert 'Today updates every' not in response.text
            assert 'What do these mean?' not in response.text
        with client.session_transaction() as session: assert session["last_activity"] > last
        assert page_system.users[1].display_name in response.text  # leader's row is included


def test_poll_expiration_validation_xss_and_non_today_has_no_poll(page_system):
    import time as clock
    client = browser(page_system, page_system.users[1])
    page_system.users[0].display_name = '<img src=x onerror="bad()">'
    page = client.get('/attendance/dashboard?preset=month')
    assert page.status_code == 200 and 'data-dashboard-live=' not in page.text
    assert '<img src=x' not in page.text and '&lt;img' in page.text
    assert client.get('/attendance/dashboard?preset=custom&start=bad&end=bad').status_code == 400
    with client.session_transaction() as session: session['last_activity'] = clock.time() - 8*3600
    assert client.get('/attendance/dashboard/live').status_code == 302
    assert not page_system.commits


@pytest.mark.parametrize("count,days", [(1,1), (6,31)])
def test_seven_selects_independent_of_people_and_dates_sqlite(monkeypatch, count, days):
    # Projection-only tables: this measures real SELECT execution, not PostgreSQL constraints.
    models = (User, AttendanceRecord, Workday, ScheduleRule, Holiday, LeaveRequest,
              LeaveSegment, LeaveCancellationRequest, LeaveCancellationSegment)
    metadata = sa.MetaData()
    tables = {model.__tablename__: sa.Table(model.__tablename__, metadata,
        *(sa.Column(c.name, c.type.copy(), primary_key=c.primary_key, nullable=True) for c in model.__table__.c),
        schema="team_attendance") for model in models}
    engine = sa.create_engine('sqlite:///:memory:', execution_options={'schema_translate_map':{'team_attendance':None}})
    metadata.create_all(engine)
    first = date(2026, 10, 1)
    ids = [uuid.uuid4() for _ in range(count)]
    request_id, segment_id, approved_id, pending_id = [uuid.uuid4() for _ in range(4)]
    with engine.begin() as connection:
        connection.execute(tables['users'].insert(), [dict(id=key,display_name='Synthetic',role='employee',status='active') for key in ids])
        connection.execute(tables['users'].insert(), dict(id=uuid.uuid4(),display_name='Excluded',role='director',status='active'))
        connection.execute(tables['users'].insert(), dict(id=uuid.uuid4(),display_name='Inactive',role='employee',status='disabled'))
        connection.execute(tables['attendance_records'].insert(), [dict(id=uuid.uuid4(),user_id=key,work_date=first+timedelta(days=n)) for key in ids for n in range(days)])
        connection.execute(tables['leave_requests'].insert(), dict(id=request_id,status='approved',attendance_review_required=False))
        connection.execute(tables['leave_segments'].insert(), dict(id=segment_id,request_id=request_id,user_id=ids[0],work_date=first,status='partially_cancelled',kind='full_day'))
        connection.execute(tables['leave_cancellation_requests'].insert(), [dict(id=approved_id,status='approved'),dict(id=pending_id,status='pending')])
        connection.execute(tables['leave_cancellation_segments'].insert(), [dict(id=uuid.uuid4(),leave_segment_id=segment_id,cancellation_id=key) for key in (approved_id,pending_id)])
    statements = []
    def capture(connection,cursor,statement,parameters,context,executemany):
        statements.append((statement,str(context.compiled.statement.compile(dialect=postgresql.dialect()))))
    sa.event.listen(engine,'before_cursor_execute',capture)
    try:
        with Session(engine) as session:
            monkeypatch.setattr(store,'db',NS(session=session))
            pending = User(id=uuid.uuid4(),role='employee',status='active',display_name='Unflushed')
            session.add(pending)
            data = store.dashboard_data(first,first+timedelta(days=days-1))
            assert len(data['participants']) == count and len(data['records']) == count*days
            assert len(data['segments']) == len(data['cancellations']) == 1
            assert pending in session.new
        assert len(statements) == 7
        assert all(sql.lstrip().upper().startswith('SELECT') and 'FOR UPDATE' not in pg for sql,pg in statements)
        assert all('attendance_events' not in sql and 'password_hash' not in sql for sql,pg in statements)
    finally:
        sa.event.remove(engine,'before_cursor_execute',capture)
        engine.dispose()
