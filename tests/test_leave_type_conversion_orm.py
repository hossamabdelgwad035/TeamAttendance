"""Offline real-ORM regression for the exact portable units CHECK.

Uses existing mapped models and a private in-memory SQLite database. This tests
ORM synchronization/flush ordering, not PostgreSQL FK or migration semantics.
"""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from app.models import LeaveRequest, LeaveSegment
from app.leave import services, store


@pytest.fixture
def conversion(monkeypatch):
    metadata = sa.MetaData()
    tables = [model.__table__.to_metadata(metadata) for model in (LeaveRequest, LeaveSegment)]
    for table in tables:
        for constraint in tuple(table.constraints):
            if isinstance(constraint, sa.CheckConstraint) and str(constraint.name) != "ck_leave_segments_day_or_hourly_units":
                table.constraints.remove(constraint)
            if isinstance(constraint, sa.ForeignKeyConstraint) and constraint.name != "fk_leave_segments_request_identity":
                table.constraints.remove(constraint)
                for foreign in constraint.elements:
                    table.foreign_keys.discard(foreign)
                    foreign.parent.foreign_keys.discard(foreign)
    engine = sa.create_engine("sqlite:///:memory:", execution_options={"schema_translate_map": {"team_attendance": None}})
    metadata.create_all(engine)
    session = Session(engine, expire_on_commit=False)
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    owner, type_id, year_id = [uuid.uuid4() for _ in range(3)]
    item = LeaveRequest(id=uuid.uuid4(), requester_id=owner, leave_type_id=type_id, kind="full_day", status="pending",
        revision=1, operation_id=uuid.uuid4(), policy_snapshot={}, reason="Synthetic", submitted_at=now,
        updated_at=now, retain_until=now+timedelta(days=365), attendance_review_required=False)
    prepared = []
    for offset in range(2):
        start = datetime(2030, 1, 6+offset, 8, tzinfo=timezone.utc)
        basis = dict(start=start.isoformat(), end=(start+timedelta(hours=6)).isoformat(), scheduled_minutes=360)
        values = dict(workday_id=uuid.uuid4(), work_date=date(2030, 1, 6+offset), leave_year_id=year_id,
            starts_at=start, ends_at=start+timedelta(hours=6), duration_minutes=360,
            day_quantity=Decimal(1), schedule_snapshot=basis)
        prepared.append(deepcopy(values))
        item.segments.append(LeaveSegment(id=uuid.uuid4(), request_id=item.id, user_id=owner,
            kind="full_day", status="pending", **values))
    session.add(item)
    session.commit()
    updates, queried_kinds = [], []
    def capture_update(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE") and "leave_segments" in statement:
            updates.append(statement.split(" SET ",1)[1].split(" WHERE ",1)[0])
    sa.event.listen(engine,"before_cursor_execute",capture_update)
    leave_type = SimpleNamespace(id=type_id, deducts_balance=True, name="Synthetic", is_sick=False, requires_medical_document=False)
    actor = SimpleNamespace(id=owner)
    def query():
        session.scalar(sa.select(LeaveRequest.revision).where(LeaveRequest.id == item.id))
        queried_kinds.append(item.kind)
    def retention_months():
        query()
        return 6
    def attendance_review(*args):
        query()
        return False
    def prepare(data, clock):
        values = deepcopy(prepared[:1])
        if data["kind"] == "hourly":
            values[0].update(ends_at=values[0]["starts_at"]+timedelta(hours=1), duration_minutes=60, day_quantity=Decimal(0))
        return leave_type, data["kind"], "Synthetic", values
    monkeypatch.setattr(services, "authorize", lambda *args: actor)
    monkeypatch.setattr(services, "owned_pending", lambda *args: item)
    monkeypatch.setattr(services, "prepare", prepare)
    monkeypatch.setattr(services, "overlaps", lambda *args: None)
    monkeypatch.setattr(services, "attendance_review", attendance_review)
    monkeypatch.setattr(services, "audit", lambda *args: None)
    monkeypatch.setattr(store, "retention_months", retention_months)
    monkeypatch.setattr(store, "defer_identity", lambda: None)
    monkeypatch.setattr(store, "check_identity", lambda: None)
    monkeypatch.setattr(store, "flush", session.flush)
    monkeypatch.setattr(store, "commit", session.commit)
    try:
        yield SimpleNamespace(session=session, engine=engine, request=item, actor=actor, now=now,
            updates=updates,queried_kinds=queried_kinds)
    finally:
        session.close()
        engine.dispose()


def test_real_orm_conversion_preserves_units_ids_history_in_both_directions(conversion):
    s = conversion
    original = {segment.id for segment in s.request.segments}
    for revision, kind in ((1, "hourly"), (2, "full_day")):
        before_updates, before_queries = len(s.updates),len(s.queried_kinds)
        previous_kind = s.request.kind
        services.edit(s.actor.id, 1, s.request.id, revision, {"kind": kind}, "Synthetic conversion", s.now)
        assert s.queried_kinds[before_queries:] and all(k == previous_kind for k in s.queried_kinds[before_queries:])
        changed = s.updates[before_updates:]
        assert changed and all("kind=" in columns.replace(" ","") for columns in changed)
        # Select columns directly to verify stored rows without SQLite's loss of
        # timezone info on mapped timestamps affecting the next conversion.
        rows = s.session.execute(sa.select(LeaveSegment.id, LeaveSegment.kind, LeaveSegment.day_quantity,
            LeaveSegment.duration_minutes, LeaveSegment.status).where(LeaveSegment.request_id == s.request.id)).all()
        assert {row.id for row in rows} == original
        assert all(row.kind == kind for row in rows)
        assert all((row.kind == "full_day" and row.day_quantity == 1 and row.duration_minutes in (360, 480))
            or (row.kind == "hourly" and row.day_quantity == 0 and row.duration_minutes >= 60) for row in rows)
        assert sorted(row.status for row in rows) == ["pending", "withdrawn"]
    history = s.session.scalar(sa.select(LeaveRequest.policy_snapshot).where(LeaveRequest.id == s.request.id))
    assert len(history["draft_history"]) == 2
    assert s.session.scalar(sa.select(sa.func.count()).select_from(LeaveSegment).outerjoin(LeaveRequest,
        LeaveRequest.id == LeaveSegment.request_id).where(LeaveRequest.id.is_(None))) == 0


def test_real_orm_parent_autoflush_synchronizes_child_kind_without_updating_database(conversion):
    s = conversion
    s.request.kind = "hourly"
    s.session.scalar(sa.select(LeaveRequest.revision).where(LeaveRequest.id == s.request.id))
    assert all(segment.kind == "hourly" for segment in s.request.segments)
    stored = s.session.execute(sa.select(LeaveSegment.kind, LeaveSegment.day_quantity)).all()
    assert all(row.kind == "full_day" and row.day_quantity == 1 for row in stored)


def test_unchanged_start_is_omitted_but_changed_kind_is_written(conversion):
    s = conversion
    segment = s.request.segments[0]
    original_start = segment.starts_at
    assert segment.ends_at == original_start+timedelta(hours=6)
    assert segment.duration_minutes == 360 and segment.day_quantity == 1
    services.edit(s.actor.id,1,s.request.id,1,{"kind":"hourly"},"Synthetic conversion",s.now)
    changed_period = next(columns for columns in s.updates if "duration_minutes" in columns)
    assert "starts_at" not in changed_period and "kind=" in changed_period.replace(" ","")
    s.session.expire_all()
    persisted = s.session.get(LeaveSegment,segment.id)
    assert persisted.starts_at.replace(tzinfo=None) == original_start.replace(tzinfo=None)
    assert persisted.ends_at.replace(tzinfo=None) == (original_start+timedelta(hours=1)).replace(tzinfo=None)
    assert persisted.kind == "hourly" and persisted.day_quantity == 0 and persisted.duration_minutes == 60


def test_exact_unit_check_remains_enforced_in_offline_regression(conversion):
    s = conversion
    key = s.request.segments[0].id
    with pytest.raises(sa.exc.IntegrityError):
        s.session.execute(sa.update(LeaveSegment).where(LeaveSegment.id == key).values(day_quantity=0, duration_minutes=60))
    s.session.rollback()
