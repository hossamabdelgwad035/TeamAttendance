"""Compile captured PostgreSQL queries without any database connection or SQL execution."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import uuid
import pytest
from sqlalchemy.dialects import postgresql
from app.leave import finance_store as repo


@pytest.fixture
def session(monkeypatch):
    result = Mock()
    result.all.return_value = []
    session = SimpleNamespace(scalars=Mock(return_value=result),scalar=Mock(return_value=False),execute=Mock())
    monkeypatch.setattr(repo,"db",SimpleNamespace(session=session))
    return session


def sql(query):
    return str(query.compile(dialect=postgresql.dialect()))


@pytest.mark.parametrize("method",["year","account","adjustment","impact"])
def test_finance_records_locked_and_refreshed(session,method):
    key = uuid.uuid4()
    getattr(repo,method)(key,True)
    query = session.scalar.call_args.args[0]
    assert "FOR UPDATE" in sql(query) and query.get_execution_options()["populate_existing"]
    assert key in query.compile().params.values()
    assert "team_attendance." in sql(query)


def test_account_listing_scopes_both_owner_and_year(session):
    owner,year = uuid.uuid4(),uuid.uuid4()
    repo.accounts(owner,year,True)
    query = session.scalars.call_args.args[0]
    assert "user_id =" in sql(query) and "leave_year_id =" in sql(query) and "FOR UPDATE" in sql(query)
    assert set(query.compile().params.values()) == {owner,year}


def test_closing_blocks_all_four_pending_workflows(session):
    key = uuid.uuid4()
    assert repo.blockers(key) is False
    assert session.scalar.call_count == 4
    texts = [sql(call.args[0]) for call in session.scalar.call_args_list]
    for expected in ("leave_balance_adjustments","leave_impact_reviews","leave_requests","leave_cancellation_requests"):
        assert any(expected in text and "EXISTS" in text for text in texts)
    for call in session.scalar.call_args_list:
        assert key in call.args[0].compile().params.values()
        assert "pending" in call.args[0].compile().params.values()


def test_impacts_only_approved_or_cancelled_historical_requests(session):
    key = uuid.uuid4()
    repo.affected_requests(key)
    query = session.scalars.call_args.args[0]
    assert "DISTINCT" in sql(query) and "leave_year_id =" in sql(query)
    assert ["approved","partially_cancelled","cancelled"] in query.compile().params.values()


def test_summary_retention_uses_six_calendar_months(session):
    now = datetime(2026,1,31,tzinfo=timezone.utc)
    repo.retention_deadline(now)
    query = session.scalar.call_args.args[0]
    assert "interval '6 months'" in sql(query) and now in query.compile().params.values()


@pytest.mark.parametrize("method",["years","participants","entries","adjustments","operation","impacts","year_audits"])
def test_repository_read_queries_compile_in_application_schema(session,method):
    if method in ("years","participants","impacts"): getattr(repo,method)()
    else: getattr(repo,method)(uuid.uuid4())
    calls = session.scalars.call_args_list+session.scalar.call_args_list
    assert len(calls) == 1 and "team_attendance." in sql(calls[0].args[0])


def test_leaves_taken_is_one_bounded_read_scoped_to_account(session):
    account = SimpleNamespace(user_id=uuid.uuid4(),leave_type_id=uuid.uuid4(),leave_year_id=uuid.uuid4())
    rows = [{"id":uuid.uuid4()} for _ in range(21)]
    session.execute.return_value.mappings.return_value.all.return_value = rows
    result, more = repo.leaves_taken(account, 2)
    assert session.execute.call_count == 1 and result == rows[:20] and more
    query = session.execute.call_args.args[0]
    text = sql(query)
    assert text.startswith("SELECT") and "FOR UPDATE" not in text and "GROUP BY" in text
    assert "leave_requests.requester_id =" in text and "leave_requests.leave_type_id =" in text
    assert "leave_segments.leave_year_id =" in text and "leave_segments.user_id =" in text
    assert query.get_execution_options()["autoflush"] is False
    assert query._limit_clause.value == 21 and query._offset_clause.value == 20
    assert {account.user_id, account.leave_type_id, account.leave_year_id}.issubset(set(v for v in query.compile().params.values() if not isinstance(v,list)))
    assert all(values == ["approved","partially_cancelled","cancelled"] for values in query.compile().params.values() if isinstance(values,list))
