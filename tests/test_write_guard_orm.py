"""Actual ORM flushes against private SQLite memory; never a PostgreSQL connection."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList, BinaryExpression
from app.models import LeaveRequest, LeaveSegment
from scripts.leave_postgresql_reuse import WriteGuard, ReuseError


@pytest.fixture(autouse=True)
def memory_only():
    def reject_external(dialect,record,args,params):
        if dialect.name != "sqlite" or tuple(args) != (":memory:",):
            pytest.fail("Only private SQLite memory is permitted")
    sa.event.listen(Engine,"do_connect",reject_external)
    try: yield
    finally: sa.event.remove(Engine,"do_connect",reject_external)


def draft():
    now = datetime(2030,1,1,tzinfo=timezone.utc)
    item = LeaveRequest(id=uuid.uuid4(),requester_id=uuid.uuid4(),leave_type_id=uuid.uuid4(),kind="full_day",
        status="pending",revision=1,operation_id=uuid.uuid4(),policy_snapshot={},reason="Synthetic original",
        submitted_at=now,updated_at=now,retain_until=now+timedelta(days=365),attendance_review_required=False)
    item.segments.append(LeaveSegment(id=uuid.uuid4(),request_id=item.id,user_id=item.requester_id,kind="full_day",
        workday_id=uuid.uuid4(),work_date=now.date(),leave_year_id=uuid.uuid4(),starts_at=now,
        ends_at=now+timedelta(hours=6),duration_minutes=360,day_quantity=Decimal(1),schedule_snapshot={},status="pending"))
    return item


@pytest.fixture
def system():
    # Clone DDL only; production models/constraints are never changed. PostgreSQL
    # calendar/FK/interval semantics are outside this ORM-shape regression.
    metadata = sa.MetaData()
    for model in (LeaveRequest,LeaveSegment):
        table = model.__table__.to_metadata(metadata)
        for constraint in tuple(table.constraints):
            if isinstance(constraint,sa.ForeignKeyConstraint):
                table.constraints.remove(constraint)
                for fk in constraint.elements:
                    table.foreign_keys.discard(fk); fk.parent.foreign_keys.discard(fk)
            elif isinstance(constraint,sa.CheckConstraint) and str(constraint.name) != "ck_leave_segments_day_or_hourly_units":
                table.constraints.remove(constraint)
    engine = sa.create_engine("sqlite:///:memory:",execution_options={"schema_translate_map":{"team_attendance":None}})
    metadata.create_all(engine)
    session = Session(engine,expire_on_commit=False)
    baseline,unregistered = draft(),draft()
    session.add_all([baseline,unregistered]); session.commit()
    protected = {"leave_requests":{str(baseline.id):"protected"},
        "leave_segments":{str(baseline.segments[0].id):"protected"}}
    guard = WriteGuard(protected)
    observed = []
    def observe(connection,cursor,statement,parameters,context,executemany):
        if statement.lstrip().upper().startswith("UPDATE"):
            observed.append((context.compiled.statement.whereclause,len(context.compiled_parameters)))
    sa.event.listen(engine,"before_cursor_execute",observe)
    sa.event.listen(engine,"before_cursor_execute",guard)
    try: yield SimpleNamespace(session=session,guard=guard,baseline=baseline,unregistered=unregistered,observed=observed)
    finally:
        session.close(); engine.dispose()


@pytest.mark.parametrize("target",["request","segment"])
def test_actual_orm_flush_accepts_single_and_wrapper_for_registered_rows(system,target):
    item = draft()
    system.session.add(item); system.session.flush()
    assert str(item.id) in system.guard.inserted["leave_requests"]
    assert str(item.segments[0].id) in system.guard.inserted["leave_segments"]
    if target == "request": item.reason = "Synthetic changed"
    else: item.segments[0].status = "withdrawn"
    system.session.flush()
    assert len(system.observed) == 1
    where,count = system.observed[0]
    assert isinstance(where,BooleanClauseList) and where.operator is operators.and_
    assert len(where.clauses) == 1 and isinstance(where.clauses[0],BinaryExpression)
    assert where.clauses[0].operator is operators.eq and count == 1
    if target == "request":
        assert system.session.scalar(sa.select(LeaveRequest.reason).where(LeaveRequest.id == item.id)) == "Synthetic changed"
    else:
        assert system.session.scalar(sa.select(LeaveSegment.status).where(LeaveSegment.id == item.segments[0].id)) == "withdrawn"


def test_actual_orm_executemany_checks_every_registered_id(system):
    items = [draft(),draft()]
    system.session.add_all(items); system.session.flush()
    for item in items: item.reason = "Synthetic batch update"
    system.session.flush()
    assert len(system.observed) == 1 and system.observed[0][1] == 2
    assert system.session.scalar(sa.select(sa.func.count()).select_from(LeaveRequest)
        .where(LeaveRequest.reason == "Synthetic batch update")) == 2


@pytest.mark.parametrize("target",["baseline","unregistered"])
@pytest.mark.parametrize("kind",["request","segment"])
def test_actual_orm_rejects_protected_and_unregistered_preexisting_rows(system,target,kind):
    item = getattr(system,target) if kind == "request" else getattr(system,target).segments[0]
    key = item.id
    if kind == "request": item.reason = "Must not be persisted"
    else: item.status = "withdrawn"
    with pytest.raises(ReuseError) as error: system.session.flush()
    assert error.value.code == "BASELINE_UPDATE_REJECTED"
    system.session.rollback()
    if kind == "request":
        assert system.session.scalar(sa.select(LeaveRequest.reason).where(LeaveRequest.id == key)) == "Synthetic original"
    else:
        assert system.session.scalar(sa.select(LeaveSegment.status).where(LeaveSegment.id == key)) == "pending"


def test_actual_orm_mixed_batch_is_rejected_before_any_update(system):
    new = draft()
    system.session.add(new); system.session.commit()
    new_id,old_id = new.id,system.baseline.id
    new.reason = system.baseline.reason = "Must not be persisted"
    with pytest.raises(ReuseError) as error: system.session.flush()
    assert error.value.code == "BASELINE_UPDATE_REJECTED"
    assert system.observed[-1][1] == 2
    system.session.rollback()
    rows = system.session.scalars(sa.select(LeaveRequest.reason).where(LeaveRequest.id.in_([new_id,old_id]))).all()
    assert rows == ["Synthetic original","Synthetic original"]
