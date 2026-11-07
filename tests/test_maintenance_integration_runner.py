"""Offline review of the single-use integration runner; no provisioning or CLI runs."""
import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import validate_local_postgresql as foundation
from scripts import validate_maintenance_postgresql as runner


def test_no_implicit_old_resource_names_or_creation_receipt():
    assert runner.SUFFIX is runner.DATABASE is runner.ROLE is None
    assert runner.RUN_CONTEXT is None


@pytest.mark.parametrize("suffix", ["", "../other", "77d0bbe6beb84bd1x", "77D0BBE6BEB84BD1", 123])
def test_invalid_resource_suffix_fails_before_password_or_connection(monkeypatch, suffix):
    forbidden = Mock(side_effect=AssertionError("No credential prompt or database operation permitted"))
    monkeypatch.setattr(foundation.getpass, "getpass", forbidden)
    monkeypatch.setattr(foundation.psycopg2, "connect", forbidden)
    diagnostics = {}
    with pytest.raises(RuntimeError, match="Invalid approved resource suffix"):
        foundation.provision(diagnostics, resource_suffix=suffix)
    forbidden.assert_not_called()
    assert set(diagnostics["resource_status"].values()) == {"not_attempted"}


def test_approved_names_collision_stops_without_writing(monkeypatch):
    queries = []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass

        def execute(self, statement, params=None):
            assert isinstance(statement, str) and statement.startswith("SELECT ")
            queries.append((statement, params))

        def fetchone(self):
            return ("127.0.0.1/32", 5432, "postgres", "postgres") if len(queries) == 1 else (True, False)

    connection = SimpleNamespace(cursor=Cursor, close=lambda: None)

    def fake_connect(**params):
        assert params["host"] == params["hostaddr"] == "127.0.0.1"
        assert params["port"] == 5432
        return connection

    monkeypatch.setattr(foundation.getpass, "getpass", lambda prompt: "offline-only")
    monkeypatch.setattr(foundation.psycopg2, "connect", fake_connect)
    diagnostics = {}
    with pytest.raises(RuntimeError, match="already exists"):
        foundation.provision(diagnostics, resource_suffix="0123456789abcdef")
    assert queries[1][1] == ("teamattendance_test_role_0123456789abcdef", "teamattendance_test_0123456789abcdef")
    assert diagnostics["failure_code"] == "GENERATED_TEST_NAME_COLLISION"
    assert set(diagnostics["resource_status"].values()) == {"not_attempted"}


@pytest.mark.parametrize("outcome", [False, None])
def test_public_privilege_check_fails_closed_without_sql(outcome):
    connection = SimpleNamespace(execute=lambda statement: SimpleNamespace(scalar_one=lambda: outcome))
    with pytest.raises(RuntimeError, match="PUBLIC_PRIVILEGES_REJECTED"):
        runner.verify_privileges(connection)


def test_live_cases_include_four_recovery_cases_without_destructive_calls():
    root = Path(__file__).resolve().parents[1]
    live = ast.parse((root / "tests/test_maintenance_postgresql.py").read_text(encoding="utf-8"))
    tests = [node for node in live.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")]
    assert len(tests) == runner.BASE_TEST_COUNT + runner.RECOVERY_TEST_COUNT == 12
    assert sum(node.name.startswith("test_recovery_") for node in tests) == 4
    for path in (root / "tests/test_maintenance_postgresql.py", root / "scripts/validate_maintenance_postgresql.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"delete", "drop", "drop_all", "downgrade", "reset_empty_schema"}
                if node.func.attr == "migration":
                    assert isinstance(node.args[2], ast.Constant) and node.args[2].value == "upgrade"


def test_noninteractive_entry_stops_without_database_or_password(monkeypatch, capsys):
    monkeypatch.setattr(runner.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    provision = Mock(side_effect=AssertionError("No provisioning permitted"))
    monkeypatch.setattr(foundation, "provision", provision)
    assert runner.main(resource_suffix="0123456789abcdef") == 2
    provision.assert_not_called()
    assert "PRIVATE_TERMINAL_REQUIRED" in capsys.readouterr().out


@pytest.mark.parametrize("suffix", [None, "", "unsafe-name", "a" * 17])
def test_recovery_requires_explicit_new_suffix_before_any_prompt_or_connection(monkeypatch, capsys, suffix):
    forbidden = Mock(side_effect=AssertionError("No provisioning permitted"))
    monkeypatch.setattr(foundation, "provision", forbidden)
    assert runner.main(resource_suffix=suffix, include_recovery=True) == 2
    forbidden.assert_not_called()
    assert "EXPLICIT_NEW_RESOURCE_SUFFIX_REQUIRED" in capsys.readouterr().out


@pytest.fixture
def recovery_helpers():
    # Import definitions only. No live fixture, maintenance call, or SQL is executed.
    path = Path(__file__).with_name("test_maintenance_postgresql.py")
    spec = importlib.util.spec_from_file_location("offline_recovery_definitions", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_failure_hook_flushes_two_real_delegated_operations_before_failure(recovery_helpers):
    sequence = []
    audit = Mock(side_effect=lambda *args: sequence.append("audit"))
    flush = Mock(side_effect=lambda: sequence.append("flush"))
    hook, processed = recovery_helpers.audit_failure_hook(audit, flush, "target_action", 2)
    hook(None, "target_action", "first")
    assert processed == ["first"]
    with pytest.raises(recovery_helpers.InjectedMaintenanceFailure):
        hook(None, "target_action", "second")
    assert processed == ["first", "second"]
    assert sequence == ["audit", "flush", "audit", "flush"]


def test_failure_hook_does_not_inject_for_other_actions(recovery_helpers):
    flush = Mock()
    hook, processed = recovery_helpers.audit_failure_hook(Mock(), flush, "target_action", 1)
    hook(None, "another_action", "ignored")
    assert processed == []
    flush.assert_not_called()


def test_commit_failure_hook_fails_only_after_real_commit_returns(recovery_helpers):
    real_commit = Mock()
    hook, completed = recovery_helpers.commit_failure_hook(real_commit)
    with pytest.raises(recovery_helpers.InjectedMaintenanceFailure):
        hook()
    real_commit.assert_called_once_with()
    assert completed == [True]


@pytest.mark.parametrize("recovery,expected", [(False, 8), (True, 12)])
def test_runner_selects_expected_live_cases_without_running_pytest(monkeypatch, recovery, expected):
    plugin = SimpleNamespace(passed=expected, skipped=0, failures=[], verification_failures=[])
    monkeypatch.setattr(foundation, "ValidationResults", lambda: plugin)
    simulated_pytest = Mock(return_value=0)
    monkeypatch.setattr(runner.pytest, "main", simulated_pytest)
    result = runner.integration_suite(include_recovery=recovery)
    assert result["passed"] == expected
    args = simulated_pytest.call_args.args[0]
    assert ("not test_recovery_" in args) is (not recovery)


def test_default_maintenance_selection_is_all_twelve(monkeypatch):
    plugin = SimpleNamespace(passed=12, skipped=0, failures=[], verification_failures=[])
    monkeypatch.setattr(foundation,"ValidationResults",lambda:plugin)
    simulated = Mock(return_value=0)
    monkeypatch.setattr(runner.pytest,"main",simulated)
    assert runner.integration_suite()["passed"] == 12
    assert "-k" not in simulated.call_args.args[0]
    assert "-x" in simulated.call_args.args[0]


def test_active_maintenance_entry_cannot_omit_recovery(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("No provisioning permitted"))
    monkeypatch.setattr(foundation,"provision",forbidden)
    assert runner.main(resource_suffix="0123456789abcdef",include_recovery=False) == 2
    forbidden.assert_not_called()
