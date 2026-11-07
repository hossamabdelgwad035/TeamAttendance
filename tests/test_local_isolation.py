"""Fail-closed checks for the local PostgreSQL validation boundary."""
from types import SimpleNamespace

import pytest
from sqlalchemy.engine import URL

from app.local_postgres import MARKER, validate_test_url, verify_identity


def local_url():
    return URL.create("postgresql+psycopg2", username="teamattendance_test_role_unit",
                      host="127.0.0.1", port=5432, database="teamattendance_test_unit")


def identity_row():
    return dict(database_name="teamattendance_test_unit", address="127.0.0.1", port=5432,
                login_role="teamattendance_test_role_unit", owner_role="teamattendance_test_role_unit",
                marker=MARKER, rolsuper=False, rolcreatedb=False, rolcreaterole=False,
                rolreplication=False, rolbypassrls=False, memberships=False)


def fake_connection(row):
    result=SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: row))
    return SimpleNamespace(execute=lambda statement: result)


def test_database_marker_query_reads_shared_object_comment():
    statements = []
    row = identity_row()

    def execute(statement):
        # Capture the query in memory; no driver or database is involved.
        statements.append(str(statement))
        return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: row))

    verify_identity(SimpleNamespace(execute=execute), local_url())
    assert len(statements) == 1
    assert "shobj_description(d.oid, 'pg_database') AS marker" in statements[0]
    assert " obj_description(" not in statements[0]
    assert "WHERE d.datname = current_database()" in statements[0]


@pytest.mark.parametrize("marker", [None, "incorrect marker", MARKER + " ", MARKER.lower()])
def test_missing_or_inexact_database_marker_is_rejected(marker):
    row = identity_row()
    row["marker"] = marker
    with pytest.raises(RuntimeError, match="check failed") as caught:
        verify_identity(fake_connection(row), local_url())
    assert caught.value.verification_diagnostics["checks"]["marker_matches"] is False


def test_exact_database_marker_is_accepted():
    row = identity_row()
    row["marker"] = "TeamAttendance disposable test database"
    assert row["marker"] == MARKER
    verify_identity(fake_connection(row), local_url())


@pytest.mark.parametrize("address", ["127.0.0.1", "127.0.0.1/32"])
def test_accepts_marked_local_dedicated_owner(address):
    url=validate_test_url(local_url())
    row = identity_row()
    row["address"] = address
    verify_identity(fake_connection(row), url)


@pytest.mark.parametrize("address", [
    "192.168.1.1", "127.0.0.2", "::1", "::ffff:127.0.0.1",
    "not-an-address", "127.0.0.1/8", "127.0.0.1/255.255.255.255",
    "127.0.0.1/032", " 127.0.0.1", "127.0.0.1 ", b"127.0.0.1", None,
])
def test_rejects_other_server_addresses(address):
    row = identity_row()
    row["address"] = address
    with pytest.raises(RuntimeError, match="check failed"):
        verify_identity(fake_connection(row), local_url())


@pytest.mark.parametrize("field,value", [
    ("address", "::1"), ("port", 5433), ("database_name", "unrelated"),
    ("marker", "wrong marker"), ("owner_role", "postgres"),
    ("login_role", "postgres"), ("rolsuper", True), ("rolcreatedb", True),
    ("rolcreaterole", True), ("rolreplication", True), ("rolbypassrls", True),
    ("memberships", True),
])
@pytest.mark.parametrize("address", ["127.0.0.1", "127.0.0.1/32"])
def test_rejects_identity_or_privilege_mismatch(field,value,address):
    row=identity_row()
    row["address"] = address
    row[field]=value
    with pytest.raises(RuntimeError,match="check failed"):
        verify_identity(fake_connection(row), local_url())


@pytest.mark.parametrize("field,value,failed_check", [
    ("address", "::1", "address_matches"),
    ("port", 5433, "port_matches"),
    ("database_name", "unrelated", "database_matches"),
    ("marker", "private-marker-sentinel", "marker_matches"),
    ("owner_role", "private-owner-sentinel", "owner_matches"),
    ("login_role", "private-login-sentinel", "login_matches"),
    ("rolsuper", True, "not_superuser"),
    ("rolcreatedb", True, "cannot_create_database"),
    ("rolcreaterole", True, "cannot_create_role"),
    ("rolreplication", True, "cannot_replicate"),
    ("rolbypassrls", True, "cannot_bypass_rls"),
    ("memberships", True, "no_role_memberships"),
])
def test_identity_failure_diagnostics_are_boolean_only(field, value, failed_check):
    import json

    row = identity_row()
    row[field] = value
    with pytest.raises(RuntimeError) as caught:
        verify_identity(fake_connection(row), local_url())
    assert type(caught.value) is RuntimeError
    diagnostic = caught.value.verification_diagnostics
    assert diagnostic["failure_code"] == "DISPOSABLE_IDENTITY_REJECTED"
    assert diagnostic["checks"][failed_check] is False
    assert all(type(outcome) is bool for outcome in diagnostic["checks"].values())
    assert "private-" not in json.dumps(diagnostic)
