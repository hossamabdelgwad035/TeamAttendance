"""Optional real PostgreSQL tests; disabled unless explicitly opted in.

Requires a pristine disposable loopback database, with a database comment exactly
'TeamAttendance disposable test database'. Never use a port forwarded to a remote
server. No production configuration or .env file is loaded by these tests.
"""
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from app.local_postgres import validate_test_url, verify_disposable

from app import models
from app.extensions import db
from scripts import validate_local_postgresql as validation

pytestmark = pytest.mark.skipif(
    os.environ.get("TEAMATTENDANCE_RUN_LOCAL_POSTGRES_TESTS") != "1",
    reason="No explicitly approved isolated local PostgreSQL test database is configured",
)
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def local_database():
    receipt = validation.RUN_CONTEXT
    if receipt is None or set(receipt["resource_status"].values()) != {"confirmed_completed"}:
        raise RuntimeError("NEW_DATABASE_RECEIPT_REQUIRED")
    url = validate_test_url(os.environ.get("TEAMATTENDANCE_TEST_DATABASE_URL", ""))
    if url != receipt["url"]:
        raise RuntimeError("APPROVED_RESOURCE_IDENTITY_REJECTED")
    engine = sa.create_engine(url, connect_args={"connect_timeout": 5}, hide_parameters=True)
    try:
        with engine.connect() as connection:
            verify_disposable(connection, url, pristine=True)
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("TEAMATTENDANCE_MIGRATION_MODE", "local-test")
            command.upgrade(Config(str(ROOT / "migrations/alembic.ini")), "head")
        ids = {name: uuid.uuid4() for name in ("leader", "employee", "rule", "day", "type", "year", "account")}
        start = datetime(2026, 11, 1, 8, tzinfo=timezone.utc)
        with engine.begin() as connection:
            connection.execute(sa.insert(models.User), [
                dict(id=ids["leader"], role="team_leader", status="active", display_name="Test leader", email_normalized="leader@example.invalid", password_hash="test-hash-not-a-credential"),
                dict(id=ids["employee"], role="employee", status="active", display_name="Test employee", email_normalized="employee@example.invalid", password_hash="test-hash-not-a-credential"),
            ])
            connection.execute(sa.insert(models.ScheduleRule).values(id=ids["rule"], effective_from=date(2026,1,1), end_local=sa.text("TIME '16:00'"), created_by_id=ids["leader"], reason="Test schedule"))
            connection.execute(sa.insert(models.Workday).values(id=ids["day"], work_date=start.date(), schedule_rule_id=ids["rule"], kind="normal", is_working_day=True, start_local=sa.text("TIME '10:00'"), end_local=sa.text("TIME '16:00'"), starts_at=start, ends_at=start+timedelta(hours=6), scheduled_minutes=360, changed_by_id=ids["leader"], reason="Test day"))
            connection.execute(sa.insert(models.LeaveType).values(id=ids["type"], code="annual", name="Annual", is_annual=True, created_by_id=ids["leader"]))
            connection.execute(sa.insert(models.LeaveYear).values(id=ids["year"], code="test-2026", starts_on=date(2026,1,1), ends_on=date(2026,12,31), status="open", created_by_id=ids["leader"], reason="Test year"))
            connection.execute(sa.insert(models.LeaveAccount).values(id=ids["account"], user_id=ids["employee"], leave_type_id=ids["type"], leave_year_id=ids["year"]))
        yield engine, ids, start
    finally:
        # Never drop an existing database; the owner can discard this test database.
        engine.dispose()


@pytest.fixture
def connection(local_database):
    engine, ids, start = local_database
    with engine.connect() as conn:
        transaction = conn.begin()
        try:
            yield conn, ids, start
        finally:
            transaction.rollback()


def attendance_values(ids, start):
    return dict(id=uuid.uuid4(), user_id=ids["employee"], workday_id=ids["day"], work_date=start.date(), schedule_snapshot={}, scheduled_start_at=start, scheduled_end_at=start+timedelta(hours=6), auto_checkout_due_at=start+timedelta(hours=18), check_in_at=start, status="open", retain_until=start+timedelta(days=180))


def test_postgresql_migration_and_foreign_keys(local_database):
    engine, _, _ = local_database
    inspector = sa.inspect(engine)
    assert set(inspector.get_table_names(schema="team_attendance")) == {t.name for t in db.metadata.tables.values()} | {"alembic_version"}
    assert inspector.get_foreign_keys("attendance_events", schema="team_attendance")


def test_duplicate_attendance_is_rejected(connection):
    conn, ids, start = connection
    conn.execute(sa.insert(models.AttendanceRecord).values(**attendance_values(ids,start)))
    with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
        conn.execute(sa.insert(models.AttendanceRecord).values(**attendance_values(ids,start)))


def test_exactly_one_active_leader(connection):
    conn, ids, _ = connection
    with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
        conn.execute(sa.insert(models.User).values(role="team_leader", status="active", display_name="Duplicate", email_normalized="duplicate@example.invalid", password_hash="test-only"))
    with pytest.raises(sa.exc.DatabaseError), conn.begin_nested():
        conn.execute(sa.update(models.User).where(models.User.id == ids["leader"]).values(status="disabled"))
        conn.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")


def test_gps_and_original_evidence(connection):
    conn, ids, start = connection
    record=attendance_values(ids,start)
    conn.execute(sa.insert(models.AttendanceRecord).values(**record))
    values=dict(id=uuid.uuid4(), attendance_id=record["id"], event_type="check_in", source="self_service", effective_at=start, actor_id=ids["employee"], operation_id=uuid.uuid4())
    with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
        conn.execute(sa.insert(models.AttendanceEvent).values(**values))
    values.update(latitude=30,longitude=31,reported_accuracy_m=12,location_captured_at=start)
    conn.execute(sa.insert(models.AttendanceEvent).values(**values))
    with pytest.raises(sa.exc.DatabaseError), conn.begin_nested():
        conn.execute(sa.update(models.AttendanceEvent).where(models.AttendanceEvent.id==values["id"]).values(latitude=0))


def test_leave_units_and_self_approval(connection):
    conn,ids,start=connection
    request=uuid.uuid4()
    common=dict(requester_id=ids["employee"], leave_type_id=ids["type"], kind="hourly", policy_snapshot={}, retain_until=start+timedelta(days=180), operation_id=uuid.uuid4())
    with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
        conn.execute(sa.insert(models.LeaveRequest).values(**common, reviewed_by_id=ids["employee"]))
    conn.execute(sa.insert(models.LeaveRequest).values(id=request, **common))
    segment=dict(request_id=request,user_id=ids["employee"],kind="hourly",workday_id=ids["day"],work_date=start.date(),leave_year_id=ids["year"],starts_at=start,ends_at=start+timedelta(hours=1),duration_minutes=60,day_quantity=1,schedule_snapshot={})
    with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
        conn.execute(sa.insert(models.LeaveSegment).values(**segment))


def test_ledger_immutability_and_open_year_retention(connection):
    conn,ids,start=connection
    entry=uuid.uuid4()
    conn.execute(sa.insert(models.LeaveLedgerEntry).values(id=entry,account_id=ids["account"],entry_type="grant",days_delta=20,actor_id=ids["leader"],reason="Initial test grant",effective_at=start,operation_id=uuid.uuid4()))
    with pytest.raises(sa.exc.DatabaseError), conn.begin_nested():
        conn.execute(sa.update(models.LeaveLedgerEntry).where(models.LeaveLedgerEntry.id==entry).values(days_delta=21))
    # Intentional negative DELETE, not cleanup. Always roll back the savepoint,
    # even if a broken database trigger unexpectedly allows this statement.
    savepoint = conn.begin_nested()
    try:
        with validation.expected_retention_delete(conn,entry), pytest.raises(sa.exc.DatabaseError):
            conn.execute(sa.delete(models.LeaveLedgerEntry).where(models.LeaveLedgerEntry.id==entry))
    finally:
        if savepoint.is_active:
            savepoint.rollback()


def test_no_hourly_day_deduction(connection):
    conn,ids,start=connection
    request,segment=uuid.uuid4(),uuid.uuid4()
    conn.execute(sa.insert(models.LeaveRequest).values(id=request,requester_id=ids["employee"],leave_type_id=ids["type"],kind="hourly",status="approved",reviewed_by_id=ids["leader"],reviewed_at=start,decision_reason="Test approval",policy_snapshot={},retain_until=start+timedelta(days=180),operation_id=uuid.uuid4()))
    conn.execute(sa.insert(models.LeaveSegment).values(id=segment,request_id=request,user_id=ids["employee"],kind="hourly",workday_id=ids["day"],work_date=start.date(),leave_year_id=ids["year"],starts_at=start,ends_at=start+timedelta(hours=1),duration_minutes=60,day_quantity=0,schedule_snapshot={}))
    with pytest.raises(sa.exc.DatabaseError), conn.begin_nested():
        conn.execute(sa.insert(models.LeaveLedgerEntry).values(account_id=ids["account"],entry_type="deduction",days_delta=-1,leave_segment_id=segment,actor_id=ids["leader"],reason="Invalid hourly debit",effective_at=start,operation_id=uuid.uuid4()))


def test_partial_restoration_cannot_exceed_original(connection):
    from decimal import Decimal
    conn,ids,start=connection
    request,segment,original=uuid.uuid4(),uuid.uuid4(),uuid.uuid4()
    conn.execute(sa.insert(models.LeaveRequest).values(id=request,requester_id=ids["employee"],leave_type_id=ids["type"],kind="full_day",status="approved",reviewed_by_id=ids["leader"],reviewed_at=start,decision_reason="Test approval",policy_snapshot={"deducts_balance":True},retain_until=start+timedelta(days=180),operation_id=uuid.uuid4()))
    conn.execute(sa.insert(models.LeaveSegment).values(id=segment,request_id=request,user_id=ids["employee"],kind="full_day",workday_id=ids["day"],work_date=start.date(),leave_year_id=ids["year"],starts_at=start,ends_at=start+timedelta(hours=6),duration_minutes=360,day_quantity=1,status="approved",schedule_snapshot={}))
    conn.execute(sa.insert(models.LeaveLedgerEntry).values(id=original,account_id=ids["account"],entry_type="deduction",days_delta=-1,leave_segment_id=segment,actor_id=ids["leader"],reason="Test full day",effective_at=start,operation_id=uuid.uuid4()))
    def restoration(amount):
        cancellation,part=uuid.uuid4(),uuid.uuid4()
        conn.execute(sa.insert(models.LeaveCancellationRequest).values(id=cancellation,leave_request_id=request,beneficiary_id=ids["employee"],requested_by_id=ids["employee"],reason="Worked during leave",status="approved",reviewed_by_id=ids["leader"],reviewed_at=start,decision_reason="Evidence checked",operation_id=uuid.uuid4()))
        conn.execute(sa.insert(models.LeaveCancellationSegment).values(id=part,cancellation_id=cancellation,leave_segment_id=segment,starts_at=start,ends_at=start+timedelta(hours=3),requested_restore_days=amount,approved_restore_days=amount,evidence_notes="Test evidence",decision_reason="Evidence checked"))
        conn.execute(sa.insert(models.LeaveLedgerEntry).values(account_id=ids["account"],entry_type="restoration",days_delta=amount,cancellation_segment_id=part,reverses_entry_id=original,actor_id=ids["leader"],reason="Partial restoration",effective_at=start,operation_id=uuid.uuid4()))
    restoration(Decimal("0.5"))
    with pytest.raises(sa.exc.DatabaseError), conn.begin_nested():
        restoration(Decimal("0.75"))
