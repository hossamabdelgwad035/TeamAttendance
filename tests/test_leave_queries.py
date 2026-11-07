"""Compile/capture repository queries only; never execute SQL or open a connection."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
from sqlalchemy.dialects import postgresql
from app.leave import store


def sql(statement):
    return str(statement.compile(dialect=postgresql.dialect()))


@pytest.fixture
def session(monkeypatch):
    session = SimpleNamespace(scalar=Mock(return_value=0), scalars=Mock(return_value=SimpleNamespace(all=lambda: [])),
        execute=Mock(), get=Mock())
    monkeypatch.setattr(store, "db", SimpleNamespace(session=session))
    return session


def test_listing_owner_filter_count_and_twenty_item_pagination(session):
    owner = uuid.uuid4()
    store.listing(owner, 2)
    count_query = session.scalar.call_args.args[0]
    listing = session.scalars.call_args.args[0]
    assert "requester_id =" in sql(count_query) and "requester_id =" in sql(listing)
    assert owner in listing.compile().params.values()
    assert listing._limit_clause.value == 20 and listing._offset_clause.value == 20
    assert {option.path.path[1].key for option in listing._with_options} == {"requester", "leave_type", "segments"}


def test_team_listing_does_not_filter_owner(session):
    store.listing(None, 1)
    assert "WHERE" not in sql(session.scalars.call_args.args[0])


def test_active_segments_checks_both_parent_child_and_locks(session):
    store.active_segments(uuid.uuid4())
    query = session.scalars.call_args.args[0]
    text = sql(query)
    assert "leave_segments.status IN" in text and "leave_requests.status IN" in text
    assert "FOR UPDATE OF leave_segments" in text
    assert "JOIN team_attendance.leave_requests" in text
    assert query.get_execution_options()["populate_existing"]


def test_request_lock_preserves_eager_relations_and_refreshes(session):
    store.get_request(uuid.uuid4(), lock=True)
    query = session.scalar.call_args.args[0]
    assert "FOR UPDATE" in sql(query)
    assert query.get_execution_options()["populate_existing"]
    assert len(query._with_options) == 3


def test_type_choices_only_active_including_medical_types_pending_upload(session):
    store.types()
    query = sql(session.scalars.call_args.args[0])
    assert "is_active IS true" in query and "requires_medical_document IS false" not in query


def test_year_selection_requires_covering_dates_and_not_closed(session):
    store.years(date(2026,11,2))
    query = sql(session.scalars.call_args.args[0])
    assert "starts_on <=" in query and "ends_on >=" in query and "status !=" in query


def test_only_named_identity_constraint_is_deferred_and_restored(session):
    store.defer_identity()
    store.check_identity()
    assert [str(call.args[0]) for call in session.execute.call_args_list] == [
        'SET CONSTRAINTS "team_attendance"."fk_leave_segments_request_identity" DEFERRED',
        'SET CONSTRAINTS "team_attendance"."fk_leave_segments_request_identity" IMMEDIATE']


@pytest.mark.parametrize("owner", [None, uuid.uuid4()])
def test_recent_leaves_bounded_read_current_periods_and_scope(session, owner):
    today = date(2026, 11, 7)
    assert store.recent_leaves(owner, today) == []
    session.scalars.assert_called_once()
    session.scalar.assert_not_called()
    session.execute.assert_not_called()
    query = session.scalars.call_args.args[0]
    compiled = query.compile(dialect=postgresql.dialect())
    statement = str(compiled)
    assert query._limit_clause.value == 15 and query._for_update_arg is None
    assert query.get_execution_options()["autoflush"] is False
    assert {o.path.path[1].key for o in query._with_options} == {"requester", "leave_type", "segments"}
    assert "min(team_attendance.leave_segments.work_date)" in statement
    assert "first_day DESC" in statement and "current_segment_ids" in compiled.params.values()
    assert date(2026, 9, 8) in compiled.params.values()
    assert ("requester_id =" in statement) == (owner is not None)
    if owner: assert owner in compiled.params.values()
    assert "FOR UPDATE" not in statement and "DELETE" not in statement
