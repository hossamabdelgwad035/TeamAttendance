"""Compile cancellation queries only; no SQL execution or database connection."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock
import uuid
import pytest
from sqlalchemy.dialects import postgresql
from app.leave import cancellation_store as store


@pytest.fixture
def session(monkeypatch):
    session = SimpleNamespace(scalar=Mock(return_value=0),scalars=Mock(return_value=SimpleNamespace(all=lambda:[])))
    monkeypatch.setattr(store,"db",SimpleNamespace(session=session))
    return session


def sql(statement): return str(statement.compile(dialect=postgresql.dialect()))


def test_cancellation_lock_and_refresh(session):
    store.get(uuid.uuid4(),True)
    query = session.scalar.call_args.args[0]
    assert "FOR UPDATE" in sql(query) and query.get_execution_options()["populate_existing"]


def test_only_approved_cancellation_intervals_release_overlap(session):
    key = uuid.uuid4()
    store.approved_intervals(key)
    query = session.scalars.call_args.args[0]
    assert "leave_cancellation_requests.status =" in sql(query)
    assert "approved" in query.compile().params.values() and key in query.compile().params.values()


def test_original_deduction_selected_by_type_and_segment_and_locked(session):
    key = uuid.uuid4()
    store.deduction(key,True)
    query = session.scalar.call_args.args[0]
    assert "entry_type =" in sql(query) and "deduction" in query.compile().params.values()
    assert key in query.compile().params.values() and "FOR UPDATE" in sql(query)


def test_all_compensations_count_without_filtering_to_this_cancellation(session):
    key = uuid.uuid4()
    store.compensated(key)
    query = session.scalar.call_args.args[0]
    text = sql(query)
    assert "sum(abs(" in text and "reverses_entry_id =" in text
    assert "entry_type =" not in text and "cancellation_segment_id =" not in text
    assert key in query.compile().params.values()


def test_attendance_preview_does_not_take_mutation_locks(session):
    store.attendance_record(uuid.uuid4(),date(2026,11,2))
    query = session.scalar.call_args.args[0]
    assert "FOR UPDATE" not in sql(query) and "work_date =" in sql(query)
