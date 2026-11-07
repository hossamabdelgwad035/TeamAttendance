"""Offline safety checks only; deny database, credentials and migrations."""
import ast
from datetime import datetime, timezone
from decimal import Decimal
import importlib.util
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from scripts import validate_leave_postgresql as runner


@pytest.fixture(autouse=True)
def prohibit_external_operations(monkeypatch):
    def forbidden(*args,**kwargs):
        pytest.fail("No database, credentials, dotenv or migrations are permitted")
    monkeypatch.setattr(runner.foundation,"provision",forbidden)
    monkeypatch.setattr(runner.foundation.psycopg2,"connect",forbidden)
    monkeypatch.setattr(runner.foundation.getpass,"getpass",forbidden)
    monkeypatch.setattr(runner.sa,"create_engine",forbidden)
    monkeypatch.setattr("config.load_dotenv",forbidden)
    monkeypatch.setattr(runner.foundation.command,"upgrade",forbidden)
    monkeypatch.setattr(runner.foundation.command,"downgrade",forbidden)


@pytest.mark.parametrize("suffix",[None,"","../unsafe","A"*16,"a"*15,"a"*17,123])
def test_invalid_suffix_stops_before_any_operations(suffix,capsys):
    assert runner.main(suffix) == 2
    assert "EXPLICIT_NEW_RESOURCE_SUFFIX_REQUIRED" in capsys.readouterr().out


def test_noninteractive_entry_never_prompts_or_connects(monkeypatch,capsys):
    monkeypatch.setattr(runner.sys,"stdin",SimpleNamespace(isatty=lambda:False))
    assert runner.main("796712e1426f4bfb") == 2
    assert "PRIVATE_INTERACTIVE_TERMINAL_REQUIRED" in capsys.readouterr().out
    assert runner.RUN_CONTEXT is None


@pytest.mark.parametrize("statement",["DROP SCHEMA x"," DELETE FROM x","\nTRUNCATE x","SELECT 1;\nDROP TABLE x","SELECT 1;DROP TABLE x"])
def test_destructive_statements_rejected_offline(statement):
    with pytest.raises(RuntimeError,match="DESTRUCTIVE_SQL_REJECTED"):
        runner.guard_statement(None,None,statement,None,None,False)


@pytest.mark.parametrize("statement",["SELECT 1","UPDATE team_attendance.leave_requests SET revision=2",
    "CREATE TRIGGER a BEFORE DELETE ON b EXECUTE FUNCTION x()"])
def test_safe_statement_shapes_do_not_execute_anything(statement):
    runner.guard_statement(None,None,statement,None,None,False)


@pytest.mark.parametrize("change",[{"host":"localhost"},{"host":"::1"},{"hostaddr":"10.0.0.1"},
    {"dbname":"postgres"},{"user":"postgres"},{"port":5433},{"service":"other"}])
def test_engine_connection_guard_rejects_routing_overrides(change):
    params = dict(host="127.0.0.1",hostaddr="127.0.0.1",port=5432,
        dbname="teamattendance_test_fake",user="teamattendance_test_role_fake")
    params.update(change)
    with pytest.raises(RuntimeError,match="UNAPPROVED_CONNECTION_REJECTED"):
        runner.guard_connection("teamattendance_test_fake","teamattendance_test_role_fake")(None,None,[],params)


def test_target_guard_accepts_only_exact_approved_names_without_connecting():
    params = dict(host="127.0.0.1",port=5432,dbname="teamattendance_test_fake",user="teamattendance_test_role_fake")
    runner.guard_connection(params["dbname"],params["user"])(None,None,[],params)


def test_runner_and_live_cases_have_no_deletion_downgrade_or_cleanup_calls():
    root = Path(__file__).resolve().parents[1]
    for path in (root/"scripts/validate_leave_postgresql.py",root/"tests/test_leave_postgresql.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute):
                assert node.func.attr not in {"delete","unlink","drop","drop_all","downgrade","reset_empty_schema","rmtree"}
                if node.func.attr == "migration": assert node.args[2].value == "upgrade"
    source = (root/"tests/test_leave_postgresql.py").read_text(encoding="utf-8")
    assert "ThreadPoolExecutor" in source and "Barrier(2" in source and "pg_backend_pid()" in source
    assert 'sa.event.listen(session,"before_commit",failure)' in source
    assert runner.EXPECTED_TEST_COUNT == 39


def test_pytest_failure_diagnostics_exclude_exception_text():
    error = RuntimeError("never-report-this-value")
    error.orig = SimpleNamespace(pgcode="23505")
    item = SimpleNamespace(name="test_known_case")
    call = SimpleNamespace(excinfo=SimpleNamespace(value=error))
    report = SimpleNamespace(failed=True,when="call")
    results = runner.Results()
    hook = results.pytest_runtest_makereport(item,call)
    next(hook)
    with pytest.raises(StopIteration): hook.send(SimpleNamespace(get_result=lambda:report))
    assert results.error_codes == [{"test":"test_known_case","phase":"call","exception_type":"RuntimeError","sqlstate":"23505"}]
    assert "never-report-this-value" not in repr(vars(results))


def test_failure_hook_flushes_before_injecting_without_executing_sql(monkeypatch):
    path = Path(__file__).with_name("test_leave_postgresql.py")
    spec = importlib.util.spec_from_file_location("offline_leave_integration_definitions",path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    captured,sequence = [],[]
    session = SimpleNamespace(flush=lambda:sequence.append("flush"))
    monkeypatch.setattr(module,"db",SimpleNamespace(session=lambda:session))
    monkeypatch.setattr(module.sa.event,"listen",lambda s,name,hook:captured.append(hook))
    monkeypatch.setattr(module.sa.event,"remove",lambda *args:None)
    with module.fail_commit(nth=2,probe=lambda s:sequence.append("probe")) as status:
        captured[0](session)
        assert not status["fired"] and not sequence
        with pytest.raises(module.InjectedFailure): captured[0](session)
        assert status["fired"] and sequence == ["flush","probe"]


def check_error(**changes):
    diagnostic = SimpleNamespace(schema_name="team_attendance",table_name="leave_segments",
        constraint_name="ck_leave_segments_day_or_hourly_units",message_detail="do-not-read-private-row")
    values = dict(orig=SimpleNamespace(pgcode="23514",diag=diagnostic),params={
        "kind":"full_day","day_quantity":Decimal(0),"duration_minutes":60,
        "starts_at":datetime(2030,1,6,8,tzinfo=timezone.utc),
        "reason":"do-not-report-private-reason","password":"do-not-report-password",
        "policy_snapshot":{"secret":"do-not-report-json"}})
    values.update(changes)
    return SimpleNamespace(**values)


def test_check_constraint_diagnostic_preserves_only_catalog_names_and_boolean_outcomes():
    result = runner.safe_check_failure(check_error())
    assert result["constraint"] == "ck_leave_segments_day_or_hourly_units"
    assert result["partial_parameter_checks"] == [{"day_or_hourly_units_matches":False}]
    assert "do-not-" not in repr(result)
    assert "2030" not in repr(result) and "60" not in repr(result) and "full_day" not in repr(result)


def test_unknown_or_unrelated_constraint_diagnostics_are_not_reported():
    error = check_error()
    error.orig.diag.constraint_name = "unrecognized-sensitive-value"
    assert runner.safe_check_failure(error) is None
    error.orig.diag.constraint_name = "ck_leave_segments_day_or_hourly_units"
    error.orig.diag.schema_name = "other"
    assert runner.safe_check_failure(error) is None
    assert runner.safe_check_failure(check_error(orig=SimpleNamespace(pgcode="23505"))) is None


def test_single_test_mode_selects_only_the_investigated_case(monkeypatch):
    captured = []
    def fake_pytest(args,plugins):
        captured.extend(args)
        plugins[0].passed = plugins[0].collected = 1
        return 0
    monkeypatch.setattr(runner.pytest,"main",fake_pytest)
    assert runner.integration_suite(runner.FOCUSED_TEST)["passed"] == 1
    assert captured[-1].endswith("test_leave_postgresql.py::"+runner.FOCUSED_TEST)
    assert "tests" not in captured


def test_unapproved_focused_test_stops_before_prompt_or_resources(capsys):
    assert runner.main("796712e1426f4bfb","other_test") == 2
    assert "UNAPPROVED_FOCUSED_TEST_REJECTED" in capsys.readouterr().out


def test_retained_target_is_rejected_by_all_three_entries_before_prompt():
    from scripts import validate_maintenance_postgresql as maintenance
    suffix = runner.foundation.RETAINED_SUFFIX
    assert runner.main(suffix) == 2
    assert runner.foundation.main(suffix) == 2
    assert maintenance.main(resource_suffix=suffix) == 2


def test_active_cli_has_no_reuse_entry_and_does_not_call_receipt_lifecycle():
    source = Path(runner.__file__).read_text(encoding="utf-8")
    assert "--reuse-existing-isolated-database" not in source
    assert "reuse_entry(" not in source
    main = next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name == "main")
    assert not any(isinstance(n,ast.Name) and n.id in {"ReceiptStore","SessionLifecycle"} for n in ast.walk(main))


def test_foundation_selects_only_eight_cases_and_stops_on_first_failure(monkeypatch):
    captured = []
    def simulated(args,plugins):
        captured.extend(args)
        p = plugins[0]
        p.passed = p.postgresql_passed = p.collected = 8
        p.seed_inventory = {"synthetic":"inventory"}
        return 0
    monkeypatch.setattr(runner.foundation.pytest,"main",simulated)
    result,_ = runner.foundation.run_pytest(["tests/test_postgresql.py"])
    assert result["passed"] == 8 and "-x" in captured
    assert captured[-1] == "tests/test_postgresql.py"


@pytest.mark.parametrize("value",[True,None])
def test_autocommit_or_unknown_transaction_mode_is_rejected(value):
    connection = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"),
        connection=SimpleNamespace(driver_connection=SimpleNamespace(autocommit=value)))
    with pytest.raises(RuntimeError,match="AUTOCOMMIT_REJECTED"):
        runner.foundation.guard_transaction(connection)


@pytest.mark.parametrize("shape",["exact","no_ticket","wrong_id","broad","other_table","raw","batch","outside_savepoint","multi_statement"])
def test_negative_delete_permission_is_exact_and_transaction_scoped(monkeypatch,shape):
    f = runner.foundation
    entry = uuid.uuid4()
    root,savepoint,url = object(),SimpleNamespace(is_active=True),object()
    current = {"savepoint":savepoint}
    c = SimpleNamespace(info={},engine=SimpleNamespace(url=url),get_transaction=lambda:root,
        get_nested_transaction=lambda:current["savepoint"])
    monkeypatch.setattr(f,"RUN_CONTEXT",{"url":url,"resource_status":{
        k:"confirmed_completed" for k in ("role_creation","database_creation","isolation_marker","public_privilege_revocation")}})
    query = sa.delete(f.models.LeaveLedgerEntry).where(f.models.LeaveLedgerEntry.id == (
        uuid.uuid4() if shape == "wrong_id" else entry))
    if shape == "broad": query = sa.delete(f.models.LeaveLedgerEntry)
    if shape == "other_table": query = sa.delete(f.models.User).where(f.models.User.id == entry)
    compiled = query.compile(dialect=postgresql.dialect())
    ctx = SimpleNamespace(compiled=compiled,compiled_parameters=[compiled.params])
    statement = str(compiled)
    if shape == "raw": ctx = None
    if shape == "multi_statement": statement += "; DROP SCHEMA team_attendance"
    with f.expected_retention_delete(c,entry):
        if shape == "no_ticket": c.info.clear()
        if shape == "outside_savepoint": current["savepoint"] = None
        if shape == "exact": f.guard_statement(c,None,statement,None,ctx,False)
        else:
            with pytest.raises(RuntimeError,match="DESTRUCTIVE_SQL_REJECTED"):
                f.guard_statement(c,None,statement,None,ctx,shape == "batch")
    assert "negative_retention_delete" not in c.info
    with pytest.raises(RuntimeError): f.guard_statement(c,None,statement,None,ctx,False)
