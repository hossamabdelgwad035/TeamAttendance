"""Opt-in real PostgreSQL maintenance tests; only the one-process creation receipt permits use.

No deletion, resets, migrations, rollback cleanup, default app settings or dotenv.
All committed synthetic test data is retained in the newly provisioned database.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
import hashlib
import json
import uuid

import pytest
import sqlalchemy as sa

from app import models
from app.attendance import rules, services
from app.extensions import db
from app.local_maintenance import LocalMaintenanceError, run_local_maintenance, verify_local_target
from app.local_postgres import snapshot, verify_disposable
from scripts import validate_maintenance_postgresql as runner

pytestmark = pytest.mark.skipif(runner.RUN_CONTEXT is None,
    reason="Requires fresh resources created by the approved maintenance integration runner")


@pytest.fixture(scope="module")
def maintenance_database():
    receipt = runner.RUN_CONTEXT
    assert receipt is not None
    assert receipt["url"].database == runner.DATABASE and receipt["url"].username == runner.ROLE
    assert set(receipt["resource_status"].values()) == {"confirmed_completed"}
    app, engine, url = receipt["app"], receipt["engine"], receipt["url"]
    with engine.connect() as connection:
        verify_disposable(connection, url)
        runner.verify_privileges(connection)
        runner.foundation.verify_actual_schema(engine, url)
        for table in db.metadata.tables.values():
            assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 0
    now = datetime.now(timezone.utc)
    today = rules.work_date(now)
    dates = sorted(today - timedelta(days=index) for index in range(1, 25)
                   if (today - timedelta(days=index)).weekday() not in (4, 5))[:10]
    ids = {name: uuid.uuid4() for name in ("leader", "employee", "other", "rule")}
    with app.app_context():
        verify_local_target()
        for name in ("leader", "employee", "other"):
            db.session.add(models.User(id=ids[name], role="team_leader" if name == "leader" else "employee",
                status="active", display_name="Synthetic " + name,
                email_normalized=name + "@example.invalid", password_hash="test-only-not-a-login-hash",
                session_version=1, must_change_password=True, created_at=now - timedelta(days=60)))
        db.session.flush()
        db.session.add(models.ScheduleRule(id=ids["rule"], effective_from=today - timedelta(days=60),
            start_local=__import__("datetime").time(10), end_local=__import__("datetime").time(16),
            created_by_id=ids["leader"], reason="Synthetic integration schedule"))
        db.session.commit()
    return app, engine, ids, dates


@pytest.fixture
def prepared(maintenance_database, monkeypatch):
    app, engine, ids, dates = maintenance_database
    # Every case independently verifies the dedicated target before any test write.
    with app.app_context():
        verify_local_target()
        runner.verify_privileges(db.session.connection())
        db.session.rollback()
    clock = {"now": rules.period(dates[0], 16)[1] + timedelta(hours=1)}
    monkeypatch.setattr(rules, "now_utc", lambda: clock["now"])
    return app, engine, ids, dates, clock


def worker_pair(app, callback):
    barrier = Barrier(2, timeout=10)

    def worker():
        with app.app_context():
            verify_local_target()
            db.session.rollback()
            barrier.wait()
            return callback()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        return [future.result(timeout=30) for future in futures]


def seed_checkin(app, user_id, day):
    start, _ = rules.period(day, 16)
    with app.app_context():
        verify_local_target()
        record = services.register(user_id, 1, "check_in", {
            "latitude": "30", "longitude": "31", "reported_accuracy_m": "15",
            "location_captured_at": start.isoformat()}, "Synthetic Mobile", True, start)
        return record.id


def test_real_schema_and_privileges(prepared):
    _, engine, _, _, _ = prepared
    counts = runner.foundation.verify_actual_schema(engine, runner.RUN_CONTEXT["url"])
    assert counts["application_tables"] == 24
    assert counts["migration"] == "0002_defer_leave_request_fk" and counts["triggers"] == 8


def test_repeated_maintenance_does_not_duplicate_missing_cases(prepared):
    app, _, _, dates, clock = prepared
    day = dates[0]
    clock["now"] = rules.period(day, 16)[1] + timedelta(hours=1)
    with app.app_context():
        first = run_local_maintenance(day)
        second = run_local_maintenance(day)
        assert first == {"automatic_checkouts": 0, "needs_review": 3}
        assert second == {"automatic_checkouts": 0, "needs_review": 0}
        records = db.session.scalars(sa.select(models.AttendanceRecord).where(models.AttendanceRecord.work_date == day)).all()
        assert len(records) == 3 and all(row.status == "needs_review" for row in records)


def test_concurrent_maintenance_creates_only_one_case_per_person(prepared):
    app, _, _, dates, clock = prepared
    day = dates[1]
    clock["now"] = rules.period(day, 16)[1] + timedelta(hours=1)
    results = worker_pair(app, lambda: run_local_maintenance(day))
    assert sorted(result["needs_review"] for result in results) == [0, 3]
    with app.app_context():
        assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AttendanceRecord)
                                 .where(models.AttendanceRecord.work_date == day)) == 3


def test_auto_checkout_effective_processing_times_and_repetition(prepared):
    app, _, ids, dates, clock = prepared
    day = dates[2]
    attendance_id = seed_checkin(app, ids["employee"], day)
    deadline = rules.period(day, 16)[1] + timedelta(hours=12)
    clock["now"] = deadline + timedelta(minutes=7)
    with app.app_context():
        assert run_local_maintenance(day)["automatic_checkouts"] == 1
        assert run_local_maintenance(day) == {"automatic_checkouts": 0, "needs_review": 0}
        record = db.session.get(models.AttendanceRecord, attendance_id)
        assert record.checkout_source == "system_auto_checkout" and record.check_out_at == deadline
        events = db.session.scalars(sa.select(models.AttendanceEvent).where(models.AttendanceEvent.attendance_id == attendance_id)).all()
        checkout = next(event for event in events if event.event_type == "check_out")
        assert len(events) == 2 and checkout.effective_at == deadline
        assert checkout.processed_at == clock["now"]
        assert checkout.latitude is checkout.longitude is checkout.reported_accuracy_m is None
        assert checkout.location_captured_at is checkout.actor_id is None
        assert next(event for event in events if event.event_type == "check_in").latitude == 30


def test_concurrent_auto_checkout_creates_exactly_one_event(prepared):
    app, _, ids, dates, clock = prepared
    day = dates[3]
    attendance_id = seed_checkin(app, ids["employee"], day)
    clock["now"] = rules.period(day, 16)[1] + timedelta(hours=12, minutes=1)
    results = worker_pair(app, lambda: run_local_maintenance(day))
    assert sorted(result["automatic_checkouts"] for result in results) == [0, 1]
    with app.app_context():
        assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AttendanceEvent).where(
            models.AttendanceEvent.attendance_id == attendance_id, models.AttendanceEvent.event_type == "check_out")) == 1


def test_concurrent_checkin_prevents_duplicate_attendance(prepared):
    app, _, ids, dates, clock = prepared
    day = dates[4]
    clock["now"] = rules.period(day, 16)[0]

    def register():
        try:
            services.register(ids["employee"], 1, "check_in", {"latitude": "30", "longitude": "31",
                "reported_accuracy_m": "15", "location_captured_at": clock["now"].isoformat()},
                "Synthetic Mobile", True, clock["now"])
            return "created"
        except rules.AttendanceError as error:
            db.session.rollback()
            assert error.status == 409
            return "duplicate_rejected"

    assert sorted(worker_pair(app, register)) == ["created", "duplicate_rejected"]
    with app.app_context():
        rows = db.session.scalars(sa.select(models.AttendanceRecord).where(
            models.AttendanceRecord.user_id == ids["employee"], models.AttendanceRecord.work_date == day)).all()
        assert len(rows) == 1
        assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AttendanceEvent).where(
            models.AttendanceEvent.attendance_id == rows[0].id)) == 1


def test_database_unique_constraint_rejects_duplicate_without_cleanup(prepared):
    app, _, ids, dates, _ = prepared
    with app.app_context():
        original = db.session.scalar(sa.select(models.AttendanceRecord).where(
            models.AttendanceRecord.user_id == ids["employee"], models.AttendanceRecord.work_date == dates[4]))
        values = {column.name: getattr(original, column.name) for column in models.AttendanceRecord.__table__.columns}
        values["id"] = uuid.uuid4()
        # Only the failed INSERT's savepoint is rolled back; no DELETE or reset is used.
        with pytest.raises(sa.exc.IntegrityError):
            with db.session.begin_nested():
                db.session.execute(sa.insert(models.AttendanceRecord).values(**values))
        db.session.commit()


def test_full_day_approved_leave_is_not_marked_missing(prepared):
    app, _, ids, dates, clock = prepared
    day = dates[5]
    start, end = rules.period(day, 16)
    clock["now"] = end + timedelta(hours=1)
    with app.app_context():
        verify_local_target()
        workday = services.build_day(day)
        leave_type = models.LeaveType(code="integration_unpaid", name="Synthetic unpaid", created_by_id=ids["leader"])
        year = models.LeaveYear(code="integration-year", starts_on=day.replace(month=1, day=1),
            ends_on=day.replace(month=12, day=31), status="open", created_by_id=ids["leader"], reason="Synthetic year")
        db.session.add_all([leave_type, year])
        db.session.flush()
        request = models.LeaveRequest(requester_id=ids["other"], leave_type_id=leave_type.id,
            kind="full_day", status="approved", reviewed_by_id=ids["leader"], reviewed_at=start,
            decision_reason="Synthetic approval", policy_snapshot={}, retain_until=end + timedelta(days=180), operation_id=uuid.uuid4())
        db.session.add(request)
        db.session.flush()
        db.session.add(models.LeaveSegment(request_id=request.id, user_id=ids["other"], kind="full_day",
            workday_id=workday.id, work_date=day, leave_year_id=year.id, starts_at=start, ends_at=end,
            duration_minutes=360, day_quantity=1, status="approved", schedule_snapshot={}))
        db.session.commit()
        assert run_local_maintenance(day)["needs_review"] == 2
        assert db.session.scalar(sa.select(models.AttendanceRecord).where(
            models.AttendanceRecord.user_id == ids["other"], models.AttendanceRecord.work_date == day)) is None


class InjectedMaintenanceFailure(sa.exc.SQLAlchemyError):
    """Expected test-only failure, handled by the existing rollback path."""


def audit_failure_hook(real_audit, flush, action, after):
    """Flush real work before a deterministic exception; never commit early."""
    processed = []

    def wrapped(*args, **kwargs):
        result = real_audit(*args, **kwargs)
        if args[1] == action:
            flush()
            processed.append(args[2])
            if len(processed) == after:
                raise InjectedMaintenanceFailure("Synthetic failure after flushed work")
        return result

    return wrapped, processed


def commit_failure_hook(real_commit):
    """Simulate losing the success acknowledgement AFTER the real commit returns."""
    completed = []

    def wrapped():
        real_commit()
        completed.append(True)
        raise InjectedMaintenanceFailure("Synthetic lost commit acknowledgement")

    return wrapped, completed


def saved_state(engine):
    """Read only synthetic committed data from the guarded integration database."""
    with engine.connect() as connection:
        url = runner.RUN_CONTEXT["url"]
        inventory = verify_disposable(connection, url)
        runner.verify_privileges(connection)
        fingerprints = {}
        for model in (models.AttendanceRecord, models.AttendanceEvent, models.AuditLog):
            table = model.__table__
            fingerprints[table.name] = {
                row["id"]: hashlib.sha256(json.dumps(dict(row), sort_keys=True, default=str).encode()).hexdigest()
                for row in connection.execute(sa.select(table)).mappings()
            }
        return inventory, fingerprints


def assert_prior_work_preserved(before, after, changed_records=()):
    for table, rows in before.items():
        for identifier, fingerprint in rows.items():
            if table == "attendance_records" and identifier in changed_records:
                continue
            assert identifier in after[table]
            assert after[table][identifier] == fingerprint


def assert_missing_day_complete(day):
    rows = db.session.scalars(sa.select(models.AttendanceRecord).where(models.AttendanceRecord.work_date == day)).all()
    assert len(rows) == 3 and len({row.user_id for row in rows}) == 3
    assert all(row.status == "needs_review" and row.review_status == "pending" for row in rows)
    identifiers = [row.id for row in rows]
    assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AttendanceEvent).where(
        models.AttendanceEvent.attendance_id.in_(identifiers))) == 0
    assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AuditLog).where(
        models.AuditLog.entity_id.in_(identifiers), models.AuditLog.action == "attendance_needs_review")) == 3


def assert_automatic_records_complete(identifiers, processed_at):
    work_dates = set()
    for identifier in identifiers:
        record = db.session.get(models.AttendanceRecord, identifier)
        work_dates.add(record.work_date)
        assert record.status == "completed" and record.checkout_source == "system_auto_checkout"
        assert record.check_out_at == record.auto_checkout_due_at
        events = db.session.scalars(sa.select(models.AttendanceEvent).where(
            models.AttendanceEvent.attendance_id == identifier)).all()
        assert len(events) == 2
        assert sum(event.event_type == "check_in" for event in events) == 1
        checkout = [event for event in events if event.event_type == "check_out"]
        assert len(checkout) == 1 and checkout[0].source == "system_auto_checkout"
        assert checkout[0].effective_at == record.auto_checkout_due_at
        assert checkout[0].processed_at == processed_at
        assert checkout[0].latitude is checkout[0].longitude is checkout[0].reported_accuracy_m is None
        assert checkout[0].actor_id is checkout[0].location_captured_at is None
        assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AuditLog).where(
            models.AuditLog.entity_id == identifier, models.AuditLog.action == "system_auto_checkout")) == 1
    assert len(work_dates) == 1
    rows = db.session.scalars(sa.select(models.AttendanceRecord).where(
        models.AttendanceRecord.work_date == next(iter(work_dates)))).all()
    assert len(rows) == len({row.user_id for row in rows}) == 3
    missing = [row for row in rows if row.status == "needs_review"]
    assert len(missing) == 1
    assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AttendanceEvent).where(
        models.AttendanceEvent.attendance_id == missing[0].id)) == 0
    assert db.session.scalar(sa.select(sa.func.count()).select_from(models.AuditLog).where(
        models.AuditLog.entity_id == missing[0].id, models.AuditLog.action == "attendance_needs_review")) == 1


def test_recovery_missing_cases_after_mid_transaction_failure(prepared, monkeypatch):
    app, engine, _, dates, clock = prepared
    day = dates[6]
    clock["now"] = rules.period(day, 16)[1] + timedelta(hours=1)
    before_inventory, before_rows = saved_state(engine)
    with app.app_context():
        with monkeypatch.context() as patch:
            hook, processed = audit_failure_hook(services.audit, db.session.flush, "attendance_needs_review", 2)
            patch.setattr(services, "audit", hook)
            with pytest.raises(LocalMaintenanceError):
                run_local_maintenance(day)
        assert len(processed) == 2
        # An independent connection must see the exact pre-run committed state.
        assert saved_state(engine)[0] == before_inventory
        assert run_local_maintenance(day) == {"automatic_checkouts": 0, "needs_review": 3}
        assert_missing_day_complete(day)
        after_retry = saved_state(engine)
        assert_prior_work_preserved(before_rows, after_retry[1])
        assert run_local_maintenance(day) == {"automatic_checkouts": 0, "needs_review": 0}
        assert saved_state(engine)[0] == after_retry[0]


def test_recovery_auto_checkout_after_mid_transaction_failure(prepared, monkeypatch):
    app, engine, ids, dates, clock = prepared
    day = dates[7]
    identifiers = [seed_checkin(app, ids[name], day) for name in ("employee", "other")]
    clock["now"] = rules.period(day, 16)[1] + timedelta(hours=12, minutes=3)
    before_inventory, before_rows = saved_state(engine)
    with app.app_context():
        with monkeypatch.context() as patch:
            hook, processed = audit_failure_hook(services.audit, db.session.flush, "system_auto_checkout", 1)
            patch.setattr(services, "audit", hook)
            with pytest.raises(LocalMaintenanceError):
                run_local_maintenance(day)
        assert len(processed) == 1 and processed[0] in identifiers
        assert saved_state(engine)[0] == before_inventory
        clock["now"] += timedelta(minutes=7)
        assert run_local_maintenance(day) == {"automatic_checkouts": 2, "needs_review": 1}
        assert_automatic_records_complete(identifiers, clock["now"])
        after_retry = saved_state(engine)
        assert_prior_work_preserved(before_rows, after_retry[1], identifiers)
        assert run_local_maintenance(day) == {"automatic_checkouts": 0, "needs_review": 0}
        assert saved_state(engine)[0] == after_retry[0]


def test_recovery_missing_cases_after_committed_result_is_lost(prepared, monkeypatch):
    app, engine, _, dates, clock = prepared
    day = dates[8]
    clock["now"] = rules.period(day, 16)[1] + timedelta(hours=1)
    _, before_rows = saved_state(engine)
    with app.app_context():
        with monkeypatch.context() as patch:
            hook, committed = commit_failure_hook(services.store.commit)
            patch.setattr(services.store, "commit", hook)
            with pytest.raises(LocalMaintenanceError):
                run_local_maintenance(day)
        assert committed == [True]
        assert_missing_day_complete(day)
        after_commit = saved_state(engine)
        assert_prior_work_preserved(before_rows, after_commit[1])
        assert run_local_maintenance(day) == {"automatic_checkouts": 0, "needs_review": 0}
        assert saved_state(engine)[0] == after_commit[0]


def test_recovery_auto_checkout_after_committed_result_is_lost(prepared, monkeypatch):
    app, engine, ids, dates, clock = prepared
    day = dates[9]
    identifiers = [seed_checkin(app, ids[name], day) for name in ("employee", "other")]
    clock["now"] = rules.period(day, 16)[1] + timedelta(hours=12, minutes=3)
    _, before_rows = saved_state(engine)
    with app.app_context():
        with monkeypatch.context() as patch:
            hook, committed = commit_failure_hook(services.store.commit)
            patch.setattr(services.store, "commit", hook)
            with pytest.raises(LocalMaintenanceError):
                run_local_maintenance(day)
        assert committed == [True]
        assert_automatic_records_complete(identifiers, clock["now"])
        after_commit = saved_state(engine)
        assert_prior_work_preserved(before_rows, after_commit[1], identifiers)
        clock["now"] += timedelta(minutes=7)
        assert run_local_maintenance(day) == {"automatic_checkouts": 0, "needs_review": 0}
        assert saved_state(engine)[0] == after_commit[0]
