"""Offline captures of ledger queries: no SQL execution or connection."""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy.dialects import postgresql
from app.leave import store


@pytest.fixture
def session(monkeypatch):
    session = SimpleNamespace(scalar=Mock(return_value=Decimal("2.5000")))
    monkeypatch.setattr(store,"db",SimpleNamespace(session=session))
    return session


def sql(query):
    return str(query.compile(dialect=postgresql.dialect()))


def test_account_query_scoped_to_exact_user_type_and_year_and_locked(session):
    keys = [uuid.uuid4() for _ in range(3)]
    store.account(*keys,lock=True)
    query = session.scalar.call_args.args[0]
    text = sql(query)
    assert "user_id =" in text and "leave_type_id =" in text and "leave_year_id =" in text
    assert "FOR UPDATE" in text and query.get_execution_options()["populate_existing"]
    assert set(query.compile().params.values()) == set(keys)


def test_balance_is_exact_sum_of_existing_account_entries(session):
    key = uuid.uuid4()
    balance = store.balance(SimpleNamespace(id=key,summarized_at=None))
    assert balance == Decimal("2.5000")
    query = session.scalar.call_args.args[0]
    assert "sum(team_attendance.leave_ledger_entries.days_delta)" in sql(query)
    assert "account_id =" in sql(query)
    assert key in query.compile().params.values()


def test_empty_account_zero_and_summary_not_double_counted(session):
    assert store.balance(None) == Decimal(0)
    session.scalar.return_value = Decimal(0)
    summary = datetime(2026,1,1,tzinfo=timezone.utc)
    account = SimpleNamespace(id=uuid.uuid4(),summarized_at=summary,final_balance_days=Decimal("3.2500"))
    assert store.balance(account) == Decimal("3.2500")
    query = session.scalar.call_args.args[0]
    assert "effective_at >" in sql(query) and summary in query.compile().params.values()
    session.scalar.return_value = Decimal("2.5000")
    assert store.balance(account) == Decimal("5.7500")


def test_pending_impact_query_checks_request_and_status(session):
    store.pending_impacts(uuid.uuid4())
    query = session.scalar.call_args.args[0]
    assert "leave_impact_reviews.request_id =" in sql(query) and "leave_impact_reviews.status =" in sql(query)
    assert "pending" in query.compile().params.values()
