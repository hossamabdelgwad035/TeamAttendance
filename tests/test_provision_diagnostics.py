"""Offline tests of the administrator address boundary and provisioning guards."""
from types import SimpleNamespace

import pytest

from scripts import validate_local_postgresql as validation


@pytest.mark.parametrize("value,expected", [
    ("127.0.0.1", "127.0.0.1"),
    ("127.0.0.1/32", "127.0.0.1"),
    ("192.168.1.1", None),
    ("::1", None),
    ("not-an-address", None),
    ("127.0.0.2", None),
    ("127.0.0.1/8", None),
    ("127.0.0.1/255.255.255.255", None),
    (" 127.0.0.1", None),
    ("127.0.0.1/032", None),
    ("::ffff:127.0.0.1", None),
    (b"127.0.0.1", None),
    (None, None),
])
def test_administrator_address_boundary(value, expected):
    assert validation.normalize_administrator_address(value) == expected


@pytest.mark.parametrize("identity,expected_code", [
    (("127.0.0.1/32", 5432, "postgres", "postgres"), "GENERATED_TEST_NAME_COLLISION"),
    (("127.0.0.1/32", 5433, "postgres", "postgres"), "ADMIN_IDENTITY_MISMATCH"),
    (("127.0.0.1/32", 5432, "other", "postgres"), "ADMIN_IDENTITY_MISMATCH"),
    (("127.0.0.1/32", 5432, "postgres", "other"), "ADMIN_IDENTITY_MISMATCH"),
    (("192.168.1.1", 5432, "postgres", "postgres"), "ADMIN_IDENTITY_MISMATCH"),
])
def test_provision_stops_at_safety_guards(monkeypatch, identity, expected_code):
    class Cursor:
        def __init__(self):
            self.rows = iter((identity, (True, False)))
            self.queries = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement, *args):
            assert statement.startswith("SELECT ")
            self.queries.append(statement)

        def fetchone(self):
            return next(self.rows)

    cursor = Cursor()
    closed = []
    connection = SimpleNamespace(cursor=lambda: cursor, close=lambda: closed.append(True))
    monkeypatch.setattr(validation.getpass, "getpass", lambda _: None)
    monkeypatch.setattr(validation.psycopg2, "connect", lambda **kwargs: connection)
    diagnostics = {}
    with pytest.raises(RuntimeError):
        validation.provision(diagnostics)
    assert diagnostics["failure_code"] == expected_code
    assert len(cursor.queries) == (2 if expected_code == "GENERATED_TEST_NAME_COLLISION" else 1)
    assert diagnostics["identity_fields"]["server_address"]["matches_expected"] == (
        identity[0] == "127.0.0.1/32"
    )
    assert closed == [True]
    assert set(diagnostics["resource_status"].values()) == {"not_attempted"}


@pytest.mark.parametrize("failure_step,close_fails", [
    (3, False), (4, False), (5, False), (6, False), (7, False),
    (5, True), (None, False), (None, True),
])
def test_provision_operation_status_and_close_failure(monkeypatch, failure_step, close_fails):
    import json

    operations = {3: "role_creation", 5: "database_creation", 6: "isolation_marker",
                  7: "public_privilege_revocation"}
    diagnostics = {}
    original_error = RuntimeError("private-original-sentinel")
    close_error = RuntimeError("private-close-sentinel")

    class Cursor:
        step = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement, *args):
            # This mock receives command objects; it never sends SQL anywhere.
            self.step += 1
            if self.step in operations:
                assert diagnostics["resource_status"][operations[self.step]] == "outcome_unknown"
            if self.step == failure_step:
                raise original_error

        def fetchone(self):
            return {
                1: ("127.0.0.1/32", 5432, "postgres", "postgres"),
                2: (False, False),
                4: ("private-test-password-sentinel",),
            }[self.step]

    def close():
        if close_fails:
            raise close_error

    cursor = Cursor()
    connection = SimpleNamespace(cursor=lambda: cursor, close=close)
    monkeypatch.setattr(validation.getpass, "getpass", lambda _: "private-admin-password-sentinel")
    monkeypatch.setattr(validation.psycopg2, "connect", lambda **kwargs: connection)
    if failure_step is not None or close_fails:
        with pytest.raises(RuntimeError) as caught:
            validation.provision(diagnostics)
        if failure_step is not None:
            assert caught.value is original_error
        else:
            assert "details suppressed" in str(caught.value)
    else:
        validation.provision(diagnostics)
    for step, operation in operations.items():
        expected = "confirmed_completed"
        if failure_step is not None:
            if step == failure_step:
                expected = "outcome_unknown"
            elif step > failure_step:
                expected = "not_attempted"
        assert diagnostics["resource_status"][operation] == expected
    assert diagnostics["generated_names"]["existence_check_before_creation"] is True
    assert diagnostics.get("administrator_close_failed", False) is close_fails
    assert "private-" not in json.dumps(diagnostics)
