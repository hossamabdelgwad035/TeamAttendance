"""Real calendar/HTTP/domain logic with an in-memory mock repository, never a DB."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app import create_app
from app.accounts import store as account_store
from app.auth import store as auth_store
from app.attendance import rules, services, store
from app.models import (AttendanceEvent, AttendanceRecord, AuditLog, LeaveImpactReview,
                        ScheduleRule, User, Workday)

UTC = timezone.utc
PHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile"
DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0"


@pytest.fixture
def system(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Attendance offline tests must not connect to any database")

    event.listen(Engine, "do_connect", forbidden)
    clock = {"now": datetime(2026, 11, 2, 8, tzinfo=UTC)}
    users = [User(id=uuid.uuid4(), role=role, status="active", session_version=1,
                  must_change_password=False, display_name=label,
                  email_normalized=role + "@example.invalid", password_hash="offline-placeholder",
                  created_at=clock["now"] - timedelta(days=100))
             for role, label in (("employee", "موظف"), ("team_leader", "قائد"), ("director", "مدير"))]
    baseline = ScheduleRule(id=uuid.uuid4(), effective_from=date(2026, 1, 1), start_local=datetime.min.time().replace(hour=10),
        end_local=datetime.min.time().replace(hour=16), timezone_name="Africa/Cairo", grace_minutes=15,
        created_by_id=users[1].id, reason="جدول معتمد")
    days, records, events, audits, impacts, leaves, commits = [], [], [], [], [], [], []
    schedules, holidays, approved = [baseline], {}, set()

    def get_user(key):
        return next((user for user in users if str(user.id) == str(key)), None)

    def get_record(key):
        return next((record for record in records if record.id == key), None)

    def add(entity):
        if isinstance(entity, Workday): days.append(entity)
        elif isinstance(entity, ScheduleRule): schedules.append(entity)
        elif isinstance(entity, AttendanceRecord):
            entity.user = get_user(entity.user_id)
            records.append(entity)
        elif isinstance(entity, AttendanceEvent):
            events.append(entity)
            get_record(entity.attendance_id).events.append(entity)
        elif isinstance(entity, AuditLog): audits.append(entity)
        elif isinstance(entity, LeaveImpactReview): impacts.append(entity)
        else: pytest.fail("Unexpected persistence object")

    def commit():
        assert len({(record.user_id, record.work_date) for record in records}) == len(records)
        assert len({(item.attendance_id, item.event_type) for item in events}) == len(events)
        for user in users:
            assert sum(record.user_id == user.id and record.status == "open" for record in records) <= 1
        for record in records:
            if record.status == "completed": assert record.check_in_at and record.check_out_at
            if record.check_out_at: assert record.check_out_at >= record.check_in_at
        commits.append(True)

    monkeypatch.setattr(rules, "now_utc", lambda: clock["now"])
    monkeypatch.setattr(auth_store, "get_user", get_user)
    monkeypatch.setattr(store, "lock_user", get_user)
    monkeypatch.setattr(store, "lock_leader", lambda: next((u for u in users if u.role == "team_leader" and u.status == "active"), None))
    monkeypatch.setattr(store, "day", lambda key: next((day for day in days if day.work_date == key), None))
    monkeypatch.setattr(store, "rule", lambda key: max((rule for rule in schedules if rule.effective_from <= key),
                                                      key=lambda rule: rule.effective_from, default=None))
    monkeypatch.setattr(store, "holiday", lambda key: holidays.get(key))
    monkeypatch.setattr(store, "record", lambda user_id, key: next((r for r in records if r.user_id == user_id and r.work_date == key), None))
    opened = lambda user_id: next((r for r in records if r.user_id == user_id and r.status == "open"), None)
    monkeypatch.setattr(store, "open_record", opened)
    monkeypatch.setattr(store, "find_open", opened)
    monkeypatch.setattr(store, "event", lambda key, kind: next((e for e in events if e.attendance_id == key and e.event_type == kind), None))
    monkeypatch.setattr(store, "due_records", lambda now: [r for r in records if r.status == "open" and not r.check_out_at and r.auto_checkout_due_at <= now])
    monkeypatch.setattr(store, "records_for_day", lambda key: [r for r in records if r.workday_id == key])
    monkeypatch.setattr(store, "participants", lambda: [u for u in users if u.role in {"employee", "team_leader"} and u.status == "active"])
    monkeypatch.setattr(store, "approved_full_leave", lambda key, day: (key, day) in approved)
    monkeypatch.setattr(store, "affected_leaves", lambda key: [leave for leave in leaves if any(s.workday_id == key for s in leave.segments)])
    monkeypatch.setattr(store, "retention_months", lambda: 6)
    monkeypatch.setattr(store, "list_records", lambda start, end, owner_id=None: [r for r in records if start <= r.work_date <= end and (owner_id is None or r.user_id == owner_id)])
    monkeypatch.setattr(store, "get_record", get_record)
    monkeypatch.setattr(store, "review_users", lambda: [u for u in users if u.role != "director"])
    monkeypatch.setattr(store, "add", add)
    monkeypatch.setattr(account_store, "add", add)
    monkeypatch.setattr(store, "flush", lambda: None)
    monkeypatch.setattr(store, "commit", commit)
    monkeypatch.setattr(store, "rollback", lambda: None)
    monkeypatch.setattr(store.db.session, "rollback", lambda: None)
    app = create_app({"TESTING": True, "SECRET_KEY": "isolated-attendance-key",
                      "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:", "SQLALCHEMY_TRACK_MODIFICATIONS": False})
    try:
        yield SimpleNamespace(app=app, users=users, clock=clock, days=days, records=records, events=events,
            audits=audits, impacts=impacts, leaves=leaves, approved=approved, holidays=holidays, schedules=schedules, commits=commits)
    finally:
        event.remove(Engine, "do_connect", forbidden)


def evidence(now, **changes):
    return {"latitude": "30.012345", "longitude": "31.123456", "reported_accuracy_m": "50000",
            "location_captured_at": now.isoformat(), **changes}


def register(system, action="check_in", user=None, **kwargs):
    user = user or system.users[0]
    now = system.clock["now"]
    return services.register(user.id, user.session_version, action, evidence(now), PHONE, True, now, **kwargs)


def client_for(system, user=None, device=PHONE):
    user = user or system.users[0]
    client = system.app.test_client()
    client.environ_base["HTTP_USER_AGENT"] = device
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["session_version"] = user.session_version
        session["last_activity"] = __import__("time").time()
    return client


def hidden(client, path):
    page = client.get(path)
    assert page.status_code == 200
    tokens = dict(re.findall(r'name="([^"]+)"[^>]*type="hidden"[^>]*value="([^"]*)"', page.get_data(as_text=True)))
    if "csrf_token" not in tokens:
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page.get_data(as_text=True))
        assert token
        tokens["csrf_token"] = token.group(1)
    return tokens, page


def gps_post(system, client, **changes):
    tokens, page = hidden(client, "/attendance/")
    nonce = re.search(r'data-nonce="([^"]+)"', page.get_data(as_text=True)).group(1)
    data = {**tokens, **evidence(system.clock["now"]), "gps_success": "1", "nonce": nonce,
            "action": "check_in", **changes}
    return client.post("/attendance/register", data=data), data


@pytest.mark.parametrize("agent,expected", [(PHONE, True), ("Android 15 Mobile", True),
    (DESKTOP, False), ("iPad", False), ("Android Tablet", False), ("iPod", False)])
def test_mobile_usability_detection(agent, expected):
    assert rules.mobile_phone(agent) is expected


@pytest.mark.parametrize("delay,expected", [(0, 0), (15, 0), (16, 1), (20, 5), (-10, 0)])
def test_grace_and_late_minutes(system, delay, expected):
    system.clock["now"] += timedelta(minutes=delay)
    record = register(system)
    assert rules.metrics(record)["late_minutes"] == expected


def test_cairo_schedule_handles_summer_and_winter():
    summer, _ = rules.period(date(2026, 6, 1), 16)
    winter, _ = rules.period(date(2026, 11, 2), 18)
    assert summer.hour == 7 and winter.hour == 8
    assert rules.period(date(2026, 11, 2), 18)[1] - winter == timedelta(hours=8)


def test_check_in_out_preserves_separate_gps_and_device_audit(system):
    record = register(system)
    system.clock["now"] += timedelta(hours=6)
    services.register(system.users[0].id, 1, "check_out", evidence(system.clock["now"], latitude="29"), PHONE, True, system.clock["now"])
    assert record.status == "completed" and record.checkout_source == "self_service"
    assert rules.metrics(record)["worked_minutes"] == 360
    assert system.events[0].latitude == Decimal("30.012345")
    assert system.events[1].latitude == Decimal("29")
    assert system.events[0].reported_accuracy_m == Decimal("50000")
    assert system.audits[0].new_values["device_browser"] == PHONE


def test_duplicate_check_in_and_checkout_are_rejected(system):
    register(system)
    with pytest.raises(rules.AttendanceError): register(system)
    register(system, "check_out")
    with pytest.raises(rules.AttendanceError): register(system, "check_out")
    assert len(system.records) == 1 and len(system.events) == 2


def test_overnight_checkout_updates_original_session(system):
    record = register(system)
    system.clock["now"] += timedelta(hours=15)
    register(system, "check_out")
    assert len(system.records) == 1 and record.work_date == date(2026, 11, 2)
    assert rules.work_date(record.check_out_at) == date(2026, 11, 3)


def test_automatic_checkout_deadline_processing_time_and_idempotency(system):
    record = register(system)
    assert not services.automatic_checkout(record, record.auto_checkout_due_at - timedelta(seconds=1))
    processing = record.auto_checkout_due_at + timedelta(hours=2)
    assert services.automatic_checkout(record, processing)
    assert not services.automatic_checkout(record, processing + timedelta(minutes=1))
    checkout = system.events[-1]
    assert checkout.effective_at == record.scheduled_end_at + timedelta(hours=12)
    assert checkout.processed_at == processing
    assert checkout.source == "system_auto_checkout" and checkout.actor_id is None
    assert checkout.latitude is None and checkout.reported_accuracy_m is None
    assert len(system.events) == 2


def test_missing_attendance_is_review_not_absence_and_leave_is_respected(system):
    system.clock["now"] += timedelta(hours=7)
    day = rules.work_date(system.clock["now"])
    system.approved.add((system.users[0].id, day))
    result = services.maintenance([day], system.clock["now"])
    assert result == {"automatic_checkouts": 0, "needs_review": 1}
    assert system.records[0].user_id == system.users[1].id
    assert system.records[0].status == "needs_review" and not system.events
    assert services.maintenance([day], system.clock["now"])["needs_review"] == 0


@pytest.mark.parametrize("change", [{"latitude": "NaN"}, {"latitude": "91"}, {"longitude": "-181"},
    {"reported_accuracy_m": "-1"}, {"location_captured_at": "2020-01-01T10:00:00"}, {"latitude": ""}])
def test_invalid_gps_blocks_registration_without_events(system, change):
    now = system.clock["now"]
    with pytest.raises(rules.AttendanceError):
        services.register(system.users[0].id, 1, "check_in", evidence(now, **change), PHONE, True, now)
    assert not system.records and not system.events


def test_desktop_registration_blocked_but_administration_allowed(system):
    client = client_for(system, device=DESKTOP)
    tokens, _ = hidden(client, "/attendance/")
    # Desktop no longer renders the action card; a forged POST must still be denied.
    with client.session_transaction() as session:
        nonce = session["attendance_nonce"]
    response = client.post("/attendance/register", data={**tokens, **evidence(system.clock["now"]),
        "gps_success":"1", "nonce":nonce, "action":"check_in"})
    assert response.status_code == 403 and not system.records
    assert "هاتف" in client.get("/attendance/").get_data(as_text=True)
    leader_client = client_for(system, system.users[1], DESKTOP)
    assert leader_client.get("/attendance/manual").status_code == 200
    assert leader_client.get("/attendance/schedule").status_code == 200


def test_http_gps_csrf_nonce_and_server_identity(system):
    client = client_for(system)
    assert client.post("/attendance/register", data=evidence(system.clock["now"])).status_code == 400
    response, data = gps_post(system, client, user_id=str(system.users[1].id))
    assert response.status_code == 422 and not system.records
    response, data = gps_post(system, client)
    assert response.status_code == 200
    assert system.records[0].user_id == system.users[0].id
    assert client.post("/attendance/register", data=data).status_code == 409
    assert len(system.records) == 1


def test_director_read_only_and_employee_gps_ownership(system):
    record = register(system, user=system.users[1])
    employee = client_for(system)
    director = client_for(system, system.users[2], DESKTOP)
    assert employee.get(f"/attendance/records/{record.id}").status_code == 403
    assert "30.012345" not in employee.get("/attendance/records").get_data(as_text=True)
    assert director.get(f"/attendance/records/{record.id}").status_code == 200
    assert director.get("/attendance/").status_code == 403
    assert director.get("/attendance/manual").status_code == 403
    assert director.get("/attendance/schedule").status_code == 403
    assert employee.get("/attendance/manual").status_code == 403


def test_manual_correction_preserves_original_gps_event_and_audits(system):
    record = register(system)
    original = system.events[0]
    original_time = original.effective_at
    system.clock["now"] += timedelta(hours=7)
    services.correct(system.users[1].id, 1, system.users[0].id, record.work_date,
        original_time + timedelta(minutes=5), original_time + timedelta(hours=6), False, "تصحيح موثق", system.clock["now"])
    assert original.effective_at == original_time and original.source == "self_service"
    assert original.latitude == Decimal("30.012345")
    assert record.checkout_source == "manual" and record.correction_history[-1]["reason"] == "تصحيح موثق"
    assert record.reviewed_by_id == system.users[1].id
    assert system.audits[-1].action == "attendance_corrected"
    assert system.events[-1].source == "manual" and system.events[-1].latitude is None


def test_correction_authorization_window_reason_and_future_timestamps(system):
    now = system.clock["now"]
    for actor in (system.users[0], system.users[2]):
        with pytest.raises(rules.AttendanceError):
            services.correct(actor.id, 1, system.users[0].id, rules.work_date(now), now, None, False, "سبب", now)
    with pytest.raises(rules.AttendanceError):
        services.correct(system.users[1].id, 1, system.users[0].id, rules.work_date(now)-timedelta(days=31), now, None, False, "سبب", now)
    for reason, entered in (("", now), ("سبب", now + timedelta(minutes=1))):
        with pytest.raises(rules.AttendanceError):
            services.correct(system.users[1].id, 1, system.users[0].id, rules.work_date(now), entered, None, False, reason, now)


def test_leader_may_confirm_missing_absence_only_after_end_with_audit(system):
    now = system.clock["now"] + timedelta(hours=7)
    record = services.correct(system.users[1].id, 1, system.users[0].id, rules.work_date(now), None, None, True, "تمت المراجعة", now)
    assert record.status == "confirmed_absent" and not system.events
    assert system.audits[-1].action == "attendance_absence_confirmed"


def test_regular_schedule_change_recalculates_whole_day_and_leave_review(system):
    record = register(system)
    original_day = system.days[0]
    system.leaves.append(SimpleNamespace(id=uuid.uuid4(), attendance_review_required=False,
        segments=[SimpleNamespace(workday_id=original_day.id, day_quantity=Decimal(1))]))
    system.clock["now"] += timedelta(hours=1)
    day = services.change_schedule(system.users[1].id, 1, record.work_date, 18, False, False, "دوام ممتد", system.clock["now"])
    assert day.scheduled_minutes == 480 and record.scheduled_end_at == day.ends_at
    assert record.auto_checkout_due_at == day.ends_at + timedelta(hours=12)
    assert day.history[-1]["old"]["scheduled_minutes"] == 360
    assert day.history[-1]["new"]["scheduled_minutes"] == 480
    assert system.impacts[0].old_days == system.impacts[0].proposed_days == 1
    assert system.leaves[0].attendance_review_required


def test_weekend_requires_exception_and_cancellation_retains_records(system):
    system.clock["now"] = datetime(2026, 11, 6, 8, tzinfo=UTC)
    day_date = rules.work_date(system.clock["now"])
    with pytest.raises(rules.AttendanceError): register(system)
    services.change_schedule(system.users[1].id, 1, day_date, 16, True, False, "عمل استثنائي", system.clock["now"])
    record = register(system)
    services.change_schedule(system.users[1].id, 1, day_date, 16, False, True, "إلغاء اليوم", system.clock["now"])
    assert not system.days[0].is_working_day and system.days[0].starts_at is None
    assert system.records[0].id == record.id and len(system.events) == 1
    assert record.review_status == "pending"


def test_saturday_eighteen_hour_schedule_and_invalid_schedule_are_checked(system):
    day = date(2026, 11, 7)
    services.change_schedule(system.users[1].id, 1, day, 18, True, False, "سبب", system.clock["now"])
    assert system.days[0].scheduled_minutes == 480
    with pytest.raises(rules.AttendanceError):
        services.change_schedule(system.users[1].id, 1, day, 17, True, False, "سبب", system.clock["now"])


def test_administration_http_forms_require_csrf_and_reason(system):
    client = client_for(system, system.users[1], DESKTOP)
    assert client.post("/attendance/schedule", data={"end_hour": "16"}).status_code == 400
    tokens, _ = hidden(client, "/attendance/schedule")
    response = client.post("/attendance/schedule", data={**tokens, "work_date": "2026-11-02",
        "operation": "normal", "end_hour": "18", "confirm": "y", "reason": "تعديل الجدول"})
    assert response.status_code == 302 and system.days[0].scheduled_minutes == 480
    tokens, _ = hidden(client, "/attendance/manual")
    response = client.post("/attendance/manual", data={**tokens, "user_id": str(system.users[0].id),
        "work_date": "2026-11-02", "action": "correct", "check_in": "2026-11-02T09:59",
        "check_out": "", "confirm": "y", "reason": ""})
    assert response.status_code == 422 and not system.records


def test_ambiguous_local_times_are_rejected_and_utc_duration_is_elapsed():
    with pytest.raises(rules.AttendanceError): rules.local_input("2026-10-29T23:30")
    with pytest.raises(rules.AttendanceError): rules.local_input("2026-04-24T00:30")
    start = datetime(2026, 10, 29, 22, tzinfo=rules.CAIRO)
    end = datetime(2026, 10, 30, 1, tzinfo=rules.CAIRO)
    record = SimpleNamespace(check_in_at=start, check_out_at=end, scheduled_start_at=start)
    assert rules.metrics(record)["worked_minutes"] == 240


def test_maintenance_command_is_registered_without_execution(system):
    command = system.app.cli.commands["attendance-maintenance"]
    assert command.params[0].opts == ["--date"]
    assert command.params[0].type.formats == ["%Y-%m-%d"]


def test_maintenance_closes_due_sessions_once_and_flags_other_missing_users(system):
    record = register(system)
    system.clock["now"] = record.auto_checkout_due_at + timedelta(hours=1)
    result = services.maintenance([record.work_date], system.clock["now"])
    assert result == {"automatic_checkouts": 1, "needs_review": 1}
    assert record.checkout_source == "system_auto_checkout"
    assert services.maintenance([record.work_date], system.clock["now"]) == {"automatic_checkouts": 0, "needs_review": 0}


def test_new_day_checkin_closes_expired_previous_session_without_duplicate_checkout(system):
    previous = register(system)
    system.clock["now"] += timedelta(days=1)
    current = register(system)
    assert previous.status == "completed" and previous.checkout_source == "system_auto_checkout"
    assert current.status == "open" and current.work_date != previous.work_date
    assert len(system.records) == 2 and len(system.events) == 3


def test_first_schedule_and_missing_job_do_not_infer_days_before_initial_configuration(system):
    system.schedules.clear()
    today = rules.work_date(system.clock["now"])
    services.change_schedule(system.users[1].id, 1, today, 16, False, False, "إعداد أولي", system.clock["now"])
    system.clock["now"] += timedelta(hours=7)
    result = services.maintenance([today - timedelta(days=1), today], system.clock["now"])
    assert result["needs_review"] == 2
    assert all(record.work_date == today for record in system.records)


def test_holiday_blocks_self_service_and_missing_review(system):
    today = rules.work_date(system.clock["now"])
    system.holidays[today] = SimpleNamespace(id=uuid.uuid4())
    with pytest.raises(rules.AttendanceError): register(system)
    system.clock["now"] += timedelta(hours=7)
    assert services.maintenance([today], system.clock["now"])["needs_review"] == 0
    assert not system.records


def test_missing_cases_not_created_before_end_or_for_new_accounts_created_after_end(system):
    today = rules.work_date(system.clock["now"])
    assert services.maintenance([today], system.clock["now"])["needs_review"] == 0
    system.users[0].created_at = system.clock["now"] + timedelta(hours=7)
    system.clock["now"] += timedelta(hours=8)
    assert services.maintenance([today], system.clock["now"])["needs_review"] == 1
    assert system.records[0].user_id == system.users[1].id


def test_manual_http_entry_and_director_post_authorization(system):
    client = client_for(system, system.users[1], DESKTOP)
    tokens, _ = hidden(client, "/attendance/manual")
    response = client.post("/attendance/manual", data={**tokens, "user_id": str(system.users[0].id),
        "work_date": "2026-11-02", "action": "correct", "check_in": "2026-11-02T09:58",
        "check_out": "", "confirm": "y", "reason": "إدخال يدوي معتمد"})
    assert response.status_code == 302
    assert system.events[0].source == "manual" and system.events[0].latitude is None
    director = client_for(system, system.users[2], DESKTOP)
    tokens, _ = hidden(director, "/auth/")
    assert director.post("/attendance/manual", data={**tokens, "confirm": "y"}).status_code == 403
    assert director.post("/attendance/register", data={**tokens}).status_code == 403


def test_correcting_auto_checkout_keeps_original_automatic_evidence(system):
    record = register(system)
    effective = record.auto_checkout_due_at
    services.automatic_checkout(record, effective + timedelta(minutes=5))
    original_checkout = system.events[-1]
    now = effective + timedelta(hours=2)
    services.correct(system.users[1].id, 1, system.users[0].id, record.work_date,
        record.check_in_at, record.scheduled_end_at, False, "ثبت الانصراف في موعده", now)
    assert record.checkout_source == "manual" and record.check_out_at == record.scheduled_end_at
    assert original_checkout.source == "system_auto_checkout" and original_checkout.effective_at == effective
    assert len(system.events) == 2


def test_historical_record_can_be_corrected_after_owner_role_change_but_no_new_director_record(system):
    record = register(system)
    system.users[0].role = "director"
    now = system.clock["now"] + timedelta(hours=7)
    services.correct(system.users[1].id, 1, system.users[0].id, record.work_date,
        record.check_in_at, record.scheduled_end_at, False, "تصحيح سجل تاريخي", now)
    assert record.checkout_source == "manual"
    with pytest.raises(rules.AttendanceError):
        services.correct(system.users[1].id, 1, system.users[2].id, record.work_date,
            record.check_in_at, record.scheduled_end_at, False, "سبب", now)


def test_past_schedule_limit_and_invalid_exceptional_weekday(system):
    now = system.clock["now"]
    with pytest.raises(rules.AttendanceError):
        services.change_schedule(system.users[1].id, 1, rules.work_date(now) - timedelta(days=31), 16, False, False, "سبب", now)
    with pytest.raises(rules.AttendanceError):
        services.change_schedule(system.users[1].id, 1, rules.work_date(now), 16, True, False, "سبب", now)
    with pytest.raises(rules.AttendanceError):
        services.change_schedule(system.users[2].id, 1, rules.work_date(now), 16, False, False, "سبب", now)


def test_no_automatic_absence_when_original_attendance_or_approved_leave_exists(system):
    record = register(system)
    now = system.clock["now"] + timedelta(hours=7)
    services.maintenance([record.work_date], now)
    assert record.status == "open"
    services.correct(system.users[1].id, 1, system.users[0].id, record.work_date, None, None, True, "قرار مراجعة صريح", now)
    assert record.status == "confirmed_absent"
    assert record.correction_history[-1]["old"]["check_in"] is not None
    assert system.events[0].latitude == Decimal("30.012345")
    system.approved.add((system.users[1].id, record.work_date))
    with pytest.raises(rules.AttendanceError):
        services.correct(system.users[1].id, 1, system.users[1].id, record.work_date, None, None, True, "سبب", now)


def test_gps_zero_coordinates_are_valid_and_nonce_tampering_rejected(system):
    client = client_for(system)
    response, _ = gps_post(system, client, nonce="نص غير صالح")
    assert response.status_code == 409 and not system.records
    response, _ = gps_post(system, client, latitude="0", longitude="0", reported_accuracy_m="0")
    assert response.status_code == 200
    assert system.events[0].latitude == system.events[0].longitude == 0


def test_revision_history_contains_actor_time_reason_and_before_after_values(system):
    record = register(system)
    now = system.clock["now"] + timedelta(hours=7)
    services.correct(system.users[1].id, 1, system.users[0].id, record.work_date,
        record.check_in_at, record.scheduled_end_at, False, "سبب المراجعة", now)
    change = record.correction_history[-1]
    assert change["actor_id"] == str(system.users[1].id) and change["processed_at"] == now.isoformat()
    assert change["old"]["check_out"] is None and change["new"]["check_out"] is not None
    assert "password" not in json.dumps(system.audits[-1].new_values)
    client = client_for(system)
    page = client.get(f"/attendance/records/{record.id}").get_data(as_text=True)
    assert "سبب المراجعة" in page and "openstreetmap.org" in page


def test_manual_form_preserves_unchanged_original_subminute_precision(system):
    system.clock["now"] += timedelta(seconds=45, microseconds=123456)
    record = register(system)
    original = record.check_in_at
    system.clock["now"] += timedelta(hours=7)
    client = client_for(system, system.users[1], DESKTOP)
    path = f"/attendance/correct/{record.id}"
    tokens, _ = hidden(client, path)
    response = client.post(path, data={**tokens, "user_id": str(record.user_id),
        "work_date": record.work_date.isoformat(), "action": "correct",
        "check_in": "2026-11-02T10:00", "check_out": "2026-11-02T16:00",
        "confirm": "y", "reason": "إضافة وقت الانصراف فقط"})
    assert response.status_code == 302
    assert record.check_in_at == original
    assert system.events[0].effective_at == original


@pytest.mark.parametrize("locale", ["ar", "en"])
def test_mobile_state_and_translated_location_data(system, locale):
    browser = client_for(system)
    browser.set_cookie("teamattendance_language", locale)
    page = browser.get("/attendance/")
    assert page.status_code == 200
    assert 'data-attendance-state' in page.text and 'role="alert"' in page.text
    for key in ('denied', 'unavailable', 'timeout', 'insecure'):
        assert f'data-message-{key}=' in page.text
    assert 'attendance-messages' not in page.text
    if locale == "en": assert 'You are not checked in' in page.text
    register(system)
    page = browser.get("/attendance/")
    assert page.status_code == 200
    if locale == "en": assert 'Checked in at 10:00. Tap Check out when you leave.' in page.text
    records = browser.get("/attendance/records")
    assert records.status_code == 200 and 'data-label=' in records.text


def test_desktop_attendance_only_shows_phone_notice_and_records_link(system):
    browser = client_for(system, device=DESKTOP)
    page = browser.get("/attendance/")
    assert page.status_code == 200
    assert '/attendance/records' in page.text
    assert 'id="attendance-gps"' not in page.text and 'data-attendance-state' not in page.text
    assert 'id="gps-message"' not in page.text and 'data-message-' not in page.text
    assert '/static/attendance.js' not in page.text
