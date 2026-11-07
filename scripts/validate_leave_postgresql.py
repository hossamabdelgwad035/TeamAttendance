"""One interactive, fresh-resource leave validation. No dotenv, deletion or downgrade."""
import argparse
import contextlib
from datetime import datetime, timedelta
from decimal import Decimal
from getpass import GetPassWarning
from io import StringIO
import os
from pathlib import Path
import re
import sys
import tempfile
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from app import create_app
from app.extensions import db
from app.local_maintenance import PREFIX, verify_local_target
from app.local_postgres import verify_disposable, snapshot
from scripts import validate_local_postgresql as foundation
from scripts.validate_maintenance_postgresql import verify_privileges, timeout_parameters

RUN_CONTEXT = None
EXPECTED_TEST_COUNT = 39
FOCUSED_TEST = "test_type_changes_keep_all_segment_ids_and_no_orphans"
ALLOWED_FOCUSED_TESTS = (FOCUSED_TEST, "test_concurrent_approval_deducts_and_notifies_once")


def safe_check_failure(error):
    """Report known catalog names and boolean checks, never row/parameter values."""
    original = getattr(error,"orig",None)
    diagnostic = getattr(original,"diag",None)
    if getattr(original,"pgcode",None) != "23514" or diagnostic is None:
        return None
    table_name = getattr(diagnostic,"table_name",None)
    constraint_name = getattr(diagnostic,"constraint_name",None)
    table = db.metadata.tables.get("team_attendance."+table_name) if isinstance(table_name,str) else None
    if (getattr(diagnostic,"schema_name",None) != "team_attendance" or table is None
            or constraint_name not in {str(c.name) for c in table.constraints if isinstance(c,sa.CheckConstraint)}):
        return None
    result = {"schema":"team_attendance","table":table_name,"constraint":constraint_name}
    # The failed process's exception is not recoverable from its old JSON report.
    # A new exception can expose its constraint name without exposing message_detail,
    # statement text, row values, JSON, reasons, UUIDs or credentials.
    if table_name != "leave_segments": return result
    parameters = getattr(error,"params",None)
    rows = [parameters] if isinstance(parameters,dict) else parameters if isinstance(parameters,(list,tuple)) else []
    checks = []
    for row in rows[:8]:
        if not isinstance(row,dict): continue
        groups = {}
        for key,value in row.items():
            if not isinstance(key,str): continue
            match = re.fullmatch(r"(kind|status|day_quantity|duration_minutes|starts_at|ends_at)(?:__(\d+))?",key)
            if match:
                groups.setdefault(match[2] or "single",{})[match[1]] = value
        for values in list(groups.values())[:8]:
            evaluated = {}
            if {"kind","day_quantity","duration_minutes"} <= values.keys():
                kind,quantity,minutes = (values[name] for name in ("kind","day_quantity","duration_minutes"))
                if isinstance(kind,str) and isinstance(quantity,(int,Decimal)) and type(minutes) is int:
                    if not isinstance(quantity,Decimal) or quantity.is_finite():
                        evaluated["day_or_hourly_units_matches"] = bool(
                            (kind == "full_day" and quantity == 1 and minutes in (360,480))
                            or (kind == "hourly" and quantity == 0 and minutes >= 60))
            start,end,minutes = (values.get(name) for name in ("starts_at","ends_at","duration_minutes"))
            if isinstance(start,datetime) and isinstance(end,datetime):
                evaluated["minute_precision_matches"] = not (start.second or start.microsecond or end.second or end.microsecond)
                if type(minutes) is int and 0 < minutes <= 10080 and (start.tzinfo is None) == (end.tzinfo is None):
                    evaluated["positive_period_matches"] = end > start
                    evaluated["duration_matches_period"] = end-start == timedelta(minutes=minutes)
            if evaluated: checks.append(evaluated)
    result["partial_parameter_checks"] = checks
    return result


def guard_statement(connection,cursor,statement,parameters,context,executemany):
    # This group never permits DELETE, including negative deletion tests.
    if re.search(r"(?im)(?:^|;)\s*(?:DROP|DELETE|TRUNCATE)\b",statement):
        raise RuntimeError("DESTRUCTIVE_SQL_REJECTED")


def guard_connection(database,role):
    return foundation.guard_connection(database,role)


class Results(foundation.ValidationResults):
    def __init__(self):
        super().__init__()
        self.outcomes = []
        self.error_codes = []
        self.collected = 0

    def pytest_collection_finish(self,session):
        self.collected = len(session.items)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self,item,call):
        outcome = yield
        report = outcome.get_result()
        if report.failed and call.excinfo:
            error = call.excinfo.value
            diagnostic = foundation.safe_verification_diagnostics(error)
            if diagnostic: self.verification_failures.append({"phase":report.when,**diagnostic})
            original = getattr(error,"orig",None)
            code = getattr(original,"pgcode",None)
            self.error_codes.append({"test":item.name,"phase":report.when,
                "exception_type":type(error).__name__,
                "sqlstate":code if isinstance(code,str) and re.fullmatch(r"[A-Z0-9]{5}",code) else None})
            from scripts.leave_postgresql_reuse import ReuseError
            guard_codes = {"MULTI_STATEMENT_REJECTED","REUSE_SQL_REJECTED","REUSE_TABLE_WRITE_REJECTED",
                "UNBOUND_WRITE_REJECTED","BASELINE_INSERT_REJECTED","BASELINE_UPDATE_REJECTED","UNSCOPED_UPDATE_REJECTED"}
            if isinstance(error,ReuseError) and error.code in guard_codes:
                self.error_codes[-1]["guard_failure_code"] = error.code
            from scripts.leave_validation_receipts import ReceiptError, FAILURE_CODES
            if isinstance(error,ReceiptError) and error.code in FAILURE_CODES:
                self.error_codes[-1]["receipt_failure_code"] = error.code
            check = safe_check_failure(error)
            if check is not None: self.error_codes[-1]["check_constraint"] = check
            trace = getattr(call.excinfo,"traceback",None)
            if trace is not None:
                for frame in reversed(trace):
                    try: relative = Path(str(frame.path)).resolve().relative_to(ROOT)
                    except ValueError: continue
                    if relative.parts[0] in ("app","tests"):
                        self.error_codes[-1]["location"] = {"file":relative.as_posix(),"line":frame.lineno+1}
                        break
                for frame in trace:
                    if Path(str(frame.path)).resolve() == ROOT/"tests/test_leave_postgresql.py":
                        self.error_codes[-1]["test_location"] = {"file":"tests/test_leave_postgresql.py","line":frame.lineno+1}

    def pytest_runtest_logreport(self,report):
        super().pytest_runtest_logreport(report)
        if report.when == "call" or report.failed or report.skipped:
            self.outcomes.append({"test":report.nodeid,"phase":report.when,"outcome":report.outcome})


def integration_suite(focused_test=None):
    plugin = Results()
    target = str(ROOT/"tests/test_leave_postgresql.py")
    if focused_test is not None:
        if focused_test not in ALLOWED_FOCUSED_TESTS: raise RuntimeError("UNAPPROVED_FOCUSED_TEST_REJECTED")
        target += "::"+focused_test
    with contextlib.redirect_stdout(StringIO()),contextlib.redirect_stderr(StringIO()):
        code = pytest.main(["-p","no:terminal","-x","-W","error::sqlalchemy.exc.SAWarning",
            target],plugins=[plugin])
    result = {"exit_code":int(code),"collected":plugin.collected,"passed":plugin.passed,"skipped":plugin.skipped,
        "failures":plugin.failures,"verification_failures":plugin.verification_failures,
        "error_codes":plugin.error_codes,"outcomes":plugin.outcomes}
    expected = 1 if focused_test else EXPECTED_TEST_COUNT
    if code or plugin.skipped or plugin.passed != plugin.collected or plugin.collected != expected:
        raise foundation.ValidationFailure("Leave integration validation incomplete",result)
    return result


def main(resource_suffix,focused_test=None):
    global RUN_CONTEXT
    if focused_test is not None and focused_test not in ALLOWED_FOCUSED_TESTS:
        print("STOP: UNAPPROVED_FOCUSED_TEST_REJECTED; no connection attempted.")
        return 2
    if not foundation.new_resource_suffix(resource_suffix):
        print("STOP: EXPLICIT_NEW_RESOURCE_SUFFIX_REQUIRED; no connection attempted.")
        return 2
    if not sys.stdin.isatty():
        print("STOP: PRIVATE_INTERACTIVE_TERMINAL_REQUIRED; no password requested or connection attempted.")
        return 2
    database,role = "teamattendance_test_"+resource_suffix,"teamattendance_test_role_"+resource_suffix
    path = Path(tempfile.gettempdir())/("TeamAttendance-leave-"+resource_suffix+".json")
    report = {"database":database,"role":role,"host":"127.0.0.1","port":5432,"stage":"preflight",
        "completed":False,"mode":"non_destructive","checks":{name:{"status":"SKIPPED"}
        for name in ("downgrade","schema_reset","deletion","cleanup")}}
    report["scope"] = focused_test or "all_leave_integration_tests"
    engine,app,connect_guard = None,None,None
    environment = {}
    try:
        if path.exists(): raise RuntimeError("EXISTING_RUN_REPORT_REJECTED")
        if any(key.startswith("PG") and value for key,value in os.environ.items()):
            raise RuntimeError("AMBIENT_LIBPQ_SETTINGS_REJECTED")
        print("NEW database:",database)
        print("NEW limited role:",role)
        print("Only 127.0.0.1:5432; resources, rows and synthetic private files will be retained.")
        if input("Type the exact database name to authorize this one attempt: ") != database:
            raise RuntimeError("EXPLICIT_CONFIRMATION_REJECTED")
        report["stage"] = "provision"
        with warnings.catch_warnings():
            warnings.simplefilter("error",GetPassWarning)
            url = foundation.provision(report.setdefault("provision_diagnostics",{}),resource_suffix=resource_suffix)
        if (url.host,url.port,url.database,url.username) != ("127.0.0.1",5432,database,role):
            raise RuntimeError("APPROVED_RESOURCE_IDENTITY_REJECTED")
        connect_guard = guard_connection(database,role)
        sa.event.listen(Engine,"do_connect",connect_guard)
        sa.event.listen(Engine,"begin",foundation.guard_transaction)
        sa.event.listen(Engine,"before_cursor_execute",guard_statement)
        engine = sa.create_engine(url,hide_parameters=True,connect_args={"hostaddr":"127.0.0.1","connect_timeout":5})
        sa.event.listen(engine,"do_connect",timeout_parameters)
        with engine.connect() as connection:
            pristine = verify_disposable(connection,url,pristine=True)
            verify_privileges(connection)
        report["checks"]["pristine_identity_and_privileges"] = {"status":"PASSED"}
        settings = {"TEAMATTENDANCE_TEST_DATABASE_URL":url.render_as_string(hide_password=False),
            "TEAMATTENDANCE_MIGRATION_MODE":"local-test","PYTEST_DISABLE_PLUGIN_AUTOLOAD":"1",
            "PYTEST_ADDOPTS":"","PYTEST_PLUGINS":"",
            PREFIX+"DATABASE":database,PREFIX+"ROLE":role,PREFIX+"PASSWORD":url.password,
            PREFIX+"APPROVED_DATABASE":database}
        environment = {key:os.environ.get(key) for key in settings}
        os.environ.update(settings)
        report["stage"] = "migrations"
        foundation.migration(engine,url,"upgrade",pristine)
        report["objects"] = foundation.verify_actual_schema(engine,url)
        report["checks"]["migrations"] = {"status":"PASSED","revision":report["objects"]["migration"]}
        app = create_app(local_maintenance=True)
        # A new synthetic-only directory; no project document directory is accessed.
        app.config["PRIVATE_DOCUMENT_ROOT"] = tempfile.mkdtemp(prefix="TeamAttendance-leave-private-"+resource_suffix+"-")
        with app.app_context():
            sa.event.listen(db.engine,"do_connect",timeout_parameters)
            verify_local_target()
            verify_privileges(db.session.connection())
            db.session.rollback()
        with engine.connect() as connection: inventory = snapshot(connection,url)
        RUN_CONTEXT = {"app":app,"engine":engine,"url":url,"inventory":inventory,
            "resource_status":report["provision_diagnostics"]["resource_status"]}
        report["stage"] = "leave_integration_tests"
        report["tests"] = integration_suite(focused_test)
        report["objects"] = foundation.verify_actual_schema(engine,url)
        with engine.connect() as connection:
            verify_disposable(connection,url,expected=RUN_CONTEXT["inventory"])
            verify_privileges(connection)
        report["checks"]["final_identity_inventory_schema"] = {"status":"PASSED"}
        report["stage"],report["completed"] = "complete",True
    except Exception as error:
        report["error_type"] = type(error).__name__
        diagnostic = foundation.safe_verification_diagnostics(error)
        if diagnostic: report["verification_diagnostics"] = diagnostic
        if isinstance(error,foundation.ValidationFailure): report["tests"] = error.result
        codes = {"EXISTING_RUN_REPORT_REJECTED","AMBIENT_LIBPQ_SETTINGS_REJECTED","EXPLICIT_CONFIRMATION_REJECTED",
            "APPROVED_RESOURCE_IDENTITY_REJECTED","PUBLIC_PRIVILEGES_REJECTED",
            "DESTRUCTIVE_SQL_REJECTED","UNAPPROVED_CONNECTION_REJECTED","AUTOCOMMIT_REJECTED"}
        if type(error) is RuntimeError and str(error) in codes: report["failure_code"] = str(error)
        print("STOP: sanitized failure; no retry, workaround or cleanup attempted.")
    finally:
        RUN_CONTEXT = None
        if app is not None:
            try:
                with app.app_context():
                    db.session.remove()
                    db.engine.dispose()
            except Exception:
                report["application_disposal_failed"],report["completed"] = True,False
        if report.get("failure_code") == "EXISTING_RUN_REPORT_REJECTED":
            path = Path(tempfile.gettempdir())/("TeamAttendance-leave-rejected-"+__import__("uuid").uuid4().hex+".json")
        foundation.finalize_report(report,path,engine)
        if connect_guard is not None:
            sa.event.remove(Engine,"do_connect",connect_guard)
            sa.event.remove(Engine,"begin",foundation.guard_transaction)
            sa.event.remove(Engine,"before_cursor_execute",guard_statement)
        for key,previous in environment.items():
            if previous is None: os.environ.pop(key,None)
            else: os.environ[key] = previous
    return 0 if report["completed"] else 1


if __name__ == "__main__":
    from scripts.validate_leave_postgresql import main as entry_point
    parser = argparse.ArgumentParser(description="Explicit isolated local leave integration validation")
    parser.add_argument("--resource-suffix",required=True)
    parser.add_argument("--test",choices=ALLOWED_FOCUSED_TESTS,default=None,help="Optional focused test on NEW resources only")
    args = parser.parse_args()
    raise SystemExit(entry_point(args.resource_suffix,args.test))
