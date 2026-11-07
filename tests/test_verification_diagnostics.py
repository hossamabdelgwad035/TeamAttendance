"""Verification diagnostics tested without database connections or script execution."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import local_postgres as local
from scripts import validate_local_postgresql as validation


@pytest.mark.parametrize("relations,functions,code,failed_check", [
    ([("private-schema-sentinel", "private-name-sentinel", "r")], [],
     "RELATION_OUTSIDE_APPLICATION_SCHEMA", "relation_schema_allowed"),
    ([("team_attendance", "private-name-sentinel", "r")], [],
     "APPLICATION_RELATION_REJECTED", "relation_name_allowed"),
    ([("team_attendance", "users", "v")], [],
     "APPLICATION_RELATION_REJECTED", "relation_is_ordinary_table"),
    ([], [("private-schema-sentinel", "enforce_single_leader", "private-definition-sentinel")],
     "USER_FUNCTION_REJECTED", "function_schemas_allowed"),
    ([], [("team_attendance", "private-function-sentinel", "private-definition-sentinel")],
     "USER_FUNCTION_REJECTED", "function_names_allowed"),
])
def test_catalog_guards_preserve_error_and_hide_catalog_values(
        monkeypatch, relations, functions, code, failed_check):
    monkeypatch.setattr(local, "verify_identity", lambda connection, url: None)
    responses = iter((relations, functions))
    calls = []

    def fake_execute(statement):
        calls.append(statement)
        return SimpleNamespace(all=lambda: next(responses))

    # No real engine, driver, SQL execution, or row access is available here.
    connection = SimpleNamespace(execute=fake_execute)
    with pytest.raises(RuntimeError) as caught:
        local.snapshot(connection, None)
    assert type(caught.value) is RuntimeError
    diagnostic = caught.value.verification_diagnostics
    assert diagnostic["failure_code"] == code
    assert diagnostic["checks"][failed_check] is False
    assert "private-" not in json.dumps(diagnostic)
    assert len(calls) == (1 if relations else 2)


@pytest.mark.parametrize("actual,expected,pristine,code", [
    ({"relations": ["private-relation-sentinel"], "functions": []}, None, True,
     "DISPOSABLE_DATABASE_NOT_PRISTINE"),
    ({"relations": [], "functions": ["private-function-sentinel"]}, None, True,
     "DISPOSABLE_DATABASE_NOT_PRISTINE"),
    ({"rows": {"private-row-sentinel": "private-fingerprint-sentinel"}}, {}, False,
     "DISPOSABLE_INVENTORY_MISMATCH"),
])
def test_inventory_diagnostics_do_not_expose_inventory(monkeypatch, actual, expected, pristine, code):
    monkeypatch.setattr(local, "snapshot", lambda *args, **kwargs: actual)
    with pytest.raises(RuntimeError) as caught:
        local.verify_disposable(None, None, expected=expected, pristine=pristine)
    diagnostic = caught.value.verification_diagnostics
    assert type(caught.value) is RuntimeError
    assert diagnostic["failure_code"] == code
    assert all(type(value) is bool for value in diagnostic["checks"].values())
    assert "private-" not in json.dumps(diagnostic)


def test_url_rejection_does_not_expose_input():
    with pytest.raises(RuntimeError) as caught:
        local.validate_test_url("private-input-sentinel")
    assert caught.value.verification_diagnostics == {
        "failure_code": "TEST_URL_REJECTED", "checks": {"test_url_accepted": False},
    }
    assert "private-input-sentinel" not in str(caught.value)


def test_success_returns_original_inventory(monkeypatch):
    inventory = {"relations": [], "functions": [], "rows": {}, "triggers": []}
    monkeypatch.setattr(local, "snapshot", lambda *args, **kwargs: inventory)
    assert local.verify_disposable(None, None, pristine=True) is inventory
    assert local.verify_disposable(None, None, expected=inventory) is inventory


def test_outer_exception_handler_preserves_json_diagnostics():
    # Execute only the exception-handler statements, not main() or the script.
    path = Path(__file__).resolve().parents[1] / "scripts" / "validate_local_postgresql.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    guarded = next(node for node in main.body if isinstance(node, ast.Try))
    handler = ast.Module(body=guarded.handlers[0].body, type_ignores=[])
    exc = local._verification_error("DISPOSABLE_INVENTORY_MISMATCH", "safe message", inventory_matches=False)
    report = {"stage": "provision", "provision_diagnostics": {"identity_passed": True}}
    scope = {"exc": exc, "report": report, "ValidationFailure": type("UnusedFailure", (RuntimeError,), {}),
             "safe_verification_diagnostics": validation.safe_verification_diagnostics,
             "print": lambda *args: None}
    exec(compile(handler, "<exception-handler-only>", "exec"), scope)
    restored = json.loads(json.dumps(report))
    assert restored["verification_diagnostics"] == exc.verification_diagnostics
    assert restored["error_type"] == "RuntimeError"
    assert restored["provision_diagnostics"] == {"identity_passed": True}


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
def test_pytest_verification_failure_survives_summary_and_json(monkeypatch, phase):
    error = local._verification_error("DISPOSABLE_IDENTITY_REJECTED", "private-error-sentinel",
                                      marker_matches=False)

    def fake_pytest_main(args, plugins):
        plugin = plugins[0]
        hook = plugin.pytest_runtest_makereport(None, SimpleNamespace(excinfo=SimpleNamespace(value=error)))
        next(hook)
        with pytest.raises(StopIteration):
            hook.send(SimpleNamespace(get_result=lambda: SimpleNamespace(failed=True, when=phase)))
        return 1

    monkeypatch.setattr(validation.pytest, "main", fake_pytest_main)
    with pytest.raises(validation.ValidationFailure) as caught:
        validation.run_pytest(["unused-mock-target"])
    report = json.loads(json.dumps({"test_failure": caught.value.result}))
    assert report["test_failure"]["verification_failures"] == [{
        "phase": phase, "failure_code": "DISPOSABLE_IDENTITY_REJECTED",
        "checks": {"marker_matches": False},
    }]
    assert "private-" not in json.dumps(report)


def test_diagnostics_filter_rejects_unknown_fields_and_values():
    error = RuntimeError("private-error-sentinel")
    error.verification_diagnostics = {
        "failure_code": "DISPOSABLE_IDENTITY_REJECTED",
        "private-extra-sentinel": "private-value-sentinel",
        "checks": {"marker_matches": False, "owner_matches": "private-value-sentinel",
                   "private-key-sentinel": True},
    }
    assert validation.safe_verification_diagnostics(error) == {
        "failure_code": "DISPOSABLE_IDENTITY_REJECTED", "checks": {"marker_matches": False},
    }
    error.verification_diagnostics["failure_code"] = "private-code-sentinel"
    assert validation.safe_verification_diagnostics(error) is None


@pytest.mark.parametrize("dispose_fails,write_fails", [(False, False), (True, False), (False, True), (True, True)])
def test_finalize_preserves_original_failure_and_reports_safely(monkeypatch, capsys, dispose_fails, write_fails):
    report = {"completed": False, "error_type": "OriginalFailure",
              "verification_diagnostics": {"failure_code": "DISPOSABLE_INVENTORY_MISMATCH",
                                           "checks": {"inventory_matches": False}}}
    writes = []

    def dispose():
        if dispose_fails:
            raise RuntimeError("private-disposal-sentinel")

    def write_text(payload, encoding):
        assert encoding == "utf-8"
        writes.append(json.loads(payload))
        if write_fails:
            raise OSError("private-write-sentinel")

    monkeypatch.setenv("TEAMATTENDANCE_TEST_DATABASE_URL", "private-environment-sentinel")
    path = SimpleNamespace(write_text=write_text)
    validation.finalize_report(report, path, SimpleNamespace(dispose=dispose))
    output = capsys.readouterr().out
    assert "private-" not in output
    assert report["error_type"] == "OriginalFailure"
    assert report.get("engine_disposal_failed", False) is dispose_fails
    assert (report.get("report_write_failure") == "REPORT_WRITE_FAILED") is write_fails
    assert len(writes) == 1
    assert ("REPORT_WRITE_FAILED" in output) is write_fails
    assert "DISPOSABLE_INVENTORY_MISMATCH" in output
    assert "TEAMATTENDANCE_TEST_DATABASE_URL" not in validation.os.environ


def test_disposal_failure_turns_success_into_failure():
    report = {"completed": True}
    written = []

    def dispose():
        raise RuntimeError("private-disposal-sentinel")

    path = SimpleNamespace(write_text=lambda payload, encoding: written.append(json.loads(payload)))
    validation.finalize_report(report, path, SimpleNamespace(dispose=dispose))
    assert written[0]["completed"] is False
    assert written[0]["engine_disposal_failed"] is True


def non_destructive_report():
    """Evaluate only the report literal, never the validation entry point."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "validate_local_postgresql.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    assignment = next(node for node in main.body if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == "report" for target in node.targets))
    scope = {}
    exec(compile(ast.Module(body=[assignment], type_ignores=[]), "<report-literal-only>", "exec"), scope)
    return scope["report"]


@pytest.mark.parametrize("suite_fails", [False, True])
def test_non_destructive_workflow_never_downgrades_or_deletes(monkeypatch, suite_fails):
    report = non_destructive_report()
    inventory = {"rows": {"private-inventory-sentinel": "private-value-sentinel"}}
    calls = []

    def forbidden(*args, **kwargs):
        pytest.fail("Destructive operation or real database access attempted")

    for name in ("migration", "reset_empty_schema"):
        monkeypatch.setattr(validation, name, forbidden)
    monkeypatch.setattr(validation.command, "downgrade", forbidden)
    monkeypatch.setattr(validation.command, "upgrade", forbidden)
    monkeypatch.setattr(validation.psycopg2, "connect", forbidden)
    monkeypatch.setattr(validation.sa, "create_engine", forbidden)

    def suite(targets):
        calls.append(targets)
        if suite_fails:
            raise validation.ValidationFailure("safe failure", {"exit_code": 1})
        return {"exit_code": 0, "passed": 8, "skipped": 0,
                "postgresql_passed": 8, "postgresql_skipped": 0}, inventory

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        execute = forbidden
        exec_driver_sql = forbidden

    def verify(connection, url, **kwargs):
        assert kwargs == {"expected": inventory}
        calls.append("inventory_verified")

    monkeypatch.setattr(validation, "run_pytest", suite)
    monkeypatch.setattr(validation, "verify_disposable", verify)
    monkeypatch.setattr(validation, "verify_actual_schema", lambda *args: {"migration": "0002_defer_leave_request_fk"})
    engine = SimpleNamespace(connect=FakeConnection)
    if suite_fails:
        with pytest.raises(validation.ValidationFailure):
            validation.validate_non_destructive(engine, None, report)
        assert calls == [[str(validation.ROOT/"tests/test_postgresql.py")]]
        assert report["checks"]["initial_migration"]["status"] == "NOT_VERIFIED"
    else:
        validation.validate_non_destructive(engine, None, report)
        assert calls == [[str(validation.ROOT/"tests/test_postgresql.py")], "inventory_verified"]
        assert report["checks"]["initial_migration"]["status"] == "PASSED"
        assert report["postgresql_tests"] == {"passed": 8, "skipped": 0}
    for name in ("downgrade", "reversibility", "reupgrade", "schema_reset"):
        assert report["checks"][name]["status"] == "SKIPPED"
    assert report["mode"] == "non_destructive"
    assert "private-" not in json.dumps(report)


def test_entry_point_has_no_destructive_workflow_calls():
    path = Path(__file__).resolve().parents[1] / "scripts" / "validate_local_postgresql.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in ("main", "validate_non_destructive"):
            for call in (part for part in ast.walk(node) if isinstance(part, ast.Call)):
                if isinstance(call.func, ast.Name):
                    assert call.func.id not in {"migration", "reset_empty_schema"}
                elif isinstance(call.func, ast.Attribute):
                    assert call.func.attr not in {"downgrade", "execute", "exec_driver_sql"}


def test_postgresql_test_counts_are_separate_from_offline_tests():
    plugin = validation.ValidationResults()
    for nodeid, skipped in [("tests/test_postgresql.py::test_one", False),
                            ("tests/test_postgresql.py::test_two", True),
                            ("tests/test_app.py::test_home", False)]:
        plugin.pytest_runtest_logreport(SimpleNamespace(
            nodeid=nodeid, when="call", passed=not skipped, skipped=skipped, failed=False))
    assert plugin.passed == 2
    assert plugin.skipped == 1
    assert plugin.postgresql_passed == 1
    assert plugin.postgresql_skipped == 1


def test_reviewed_migration_head_is_accepted():
    assert validation.EXPECTED_MIGRATION_HEAD == "0002_defer_leave_request_fk"
    validation.validate_migration_version("0002_defer_leave_request_fk")


@pytest.mark.parametrize("version", ["0001_foundation", "unknown_revision", "head", None])
def test_old_or_unknown_migration_heads_are_rejected(version):
    with pytest.raises(RuntimeError, match="Unexpected migration version"):
        validation.validate_migration_version(version)


def test_migration_chain_has_one_reviewed_head_without_database_access(monkeypatch):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    def forbidden(*args, **kwargs):
        pytest.fail("Migration-chain inspection must not load dotenv or connect")

    monkeypatch.setattr("config.load_dotenv", forbidden)
    monkeypatch.setattr("psycopg2.connect", forbidden)
    root = Path(__file__).resolve().parents[1]
    scripts = ScriptDirectory.from_config(Config(str(root / "migrations/alembic.ini")))
    assert scripts.get_heads() == [validation.EXPECTED_MIGRATION_HEAD]
    chain = list(scripts.walk_revisions())
    assert [(revision.revision, revision.down_revision) for revision in chain] == [
        ("0002_defer_leave_request_fk", "0001_foundation"), ("0001_foundation", None),
    ]


def test_maintenance_report_uses_the_verified_migration_revision():
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "scripts/validate_maintenance_postgresql.py").read_text(encoding="utf-8"))
    assignment = next(node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                      and len(node.targets) == 1
                      and ast.unparse(node.targets[0]) == "report['checks']['initial_migration']")
    report = {"checks": {}, "objects": {"migration": "0002_defer_leave_request_fk"}}
    # Evaluate this one assignment only, never the runner or any migration.
    exec(compile(ast.Module(body=[assignment], type_ignores=[]), "<report-head-only>", "exec"), {"report": report})
    assert report["checks"]["initial_migration"] == {
        "status": "PASSED", "revision": "0002_defer_leave_request_fk",
    }
