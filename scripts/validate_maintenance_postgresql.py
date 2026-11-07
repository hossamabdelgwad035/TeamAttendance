"""One approved, non-destructive maintenance integration run; private terminal only."""
import contextlib
import argparse
from io import StringIO
import os
import re
from pathlib import Path
import sys
import tempfile
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from getpass import GetPassWarning

from app import create_app
from app.extensions import db
from app.local_maintenance import PREFIX, verify_local_target
from app.local_postgres import snapshot, verify_disposable
from scripts import validate_local_postgresql as foundation

SUFFIX = DATABASE = ROLE = None
BASE_TEST_COUNT = 8
RECOVERY_TEST_COUNT = 4
# A module-local receipt exists only after this process created and verified the resources.
RUN_CONTEXT = None


def verify_privileges(connection):
    public_clear = connection.execute(sa.text("""
        SELECT NOT EXISTS (
            SELECT 1 FROM aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
            WHERE a.grantee = 0
        ) FROM pg_database d WHERE d.datname = current_database()
    """)).scalar_one()
    if public_clear is not True:
        raise RuntimeError("PUBLIC_PRIVILEGES_REJECTED")


def timeout_parameters(dialect, record, args, params):
    """Bound test lock waits using session-only settings, not server configuration."""
    params["options"] = params.get("options", "") + " -c statement_timeout=15000 -c lock_timeout=10000"


def integration_suite(include_recovery=True):
    plugin = foundation.ValidationResults()
    targets = ["tests/test_maintenance_postgresql.py"]
    if not include_recovery:
        targets += ["-k", "not test_recovery_"]
    with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
        code = pytest.main(["-p", "no:terminal", "-x", "-W", "error::sqlalchemy.exc.SAWarning",
                            *targets], plugins=[plugin])
    result = {"exit_code": int(code), "passed": plugin.passed, "skipped": plugin.skipped,
              "failures": plugin.failures, "verification_failures": plugin.verification_failures}
    expected = BASE_TEST_COUNT + (RECOVERY_TEST_COUNT if include_recovery else 0)
    if code or plugin.skipped or plugin.passed != expected:
        raise foundation.ValidationFailure("Integration tests did not all pass", result)
    return result


def main(*, resource_suffix=None, include_recovery=True):
    global RUN_CONTEXT, SUFFIX, DATABASE, ROLE
    if not foundation.new_resource_suffix(resource_suffix) or include_recovery is not True:
        print("STOP: EXPLICIT_NEW_RESOURCE_SUFFIX_REQUIRED; no connection was attempted.")
        return 2
    if not sys.stdin.isatty():
        print("STOP: PRIVATE_TERMINAL_REQUIRED; no connection was attempted.")
        return 2
    if resource_suffix is not None:
        SUFFIX = resource_suffix
        DATABASE = "teamattendance_test_" + SUFFIX
        ROLE = "teamattendance_test_role_" + SUFFIX
    report = {"database": DATABASE, "role": ROLE, "host": "127.0.0.1", "port": 5432,
              "stage": "preflight", "completed": False, "mode": "non_destructive",
              "steps": [], "checks": {name: {"status": "SKIPPED", "reason": "Non-destructive run"}
              for name in ("downgrade", "schema_reset", "deletion", "cleanup")}}
    report["include_recovery"] = include_recovery
    report_path = Path(tempfile.gettempdir()) / ("TeamAttendance-maintenance-" + SUFFIX + ".json")
    engine = None
    app = None
    environment = {}
    connect_guard = None
    try:
        if report_path.exists():
            raise RuntimeError("EXISTING_RUN_REPORT_REJECTED")
        if any(key.startswith("PG") and value for key, value in os.environ.items()):
            raise RuntimeError("AMBIENT_LIBPQ_SETTINGS_REJECTED")
        print("Approved NEW database:", DATABASE)
        print("Approved NEW role:", ROLE)
        print("Local endpoint: 127.0.0.1:5432. No deletion or downgrade is permitted.")
        if input("Type the exact database name to authorize this one attempt: ") != DATABASE:
            raise RuntimeError("EXPLICIT_CONFIRMATION_REJECTED")
        report["stage"] = "provision"
        # Treat a non-hidden password fallback as an error before any connection.
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            url = foundation.provision(report.setdefault("provision_diagnostics", {}), resource_suffix=SUFFIX)
        if url.database != DATABASE or url.username != ROLE or url.host != "127.0.0.1" or url.port != 5432:
            raise RuntimeError("APPROVED_RESOURCE_IDENTITY_REJECTED")
        from scripts.validate_leave_postgresql import guard_statement
        connect_guard = foundation.guard_connection(DATABASE,ROLE)
        sa.event.listen(Engine,"do_connect",connect_guard)
        sa.event.listen(Engine,"begin",foundation.guard_transaction)
        sa.event.listen(Engine,"before_cursor_execute",guard_statement)
        engine = sa.create_engine(url, hide_parameters=True, connect_args={
            "hostaddr": "127.0.0.1", "connect_timeout": 5,
            "options": "-c statement_timeout=15000 -c lock_timeout=10000"})
        with engine.connect() as connection:
            pristine = verify_disposable(connection, url, pristine=True)
            verify_privileges(connection)
        report["checks"]["pristine_identity_and_privileges"] = {"status": "PASSED"}
        process_settings = {
            "TEAMATTENDANCE_TEST_DATABASE_URL": url.render_as_string(hide_password=False),
            "TEAMATTENDANCE_MIGRATION_MODE": "local-test",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "", "PYTEST_PLUGINS": "",
            PREFIX + "DATABASE": DATABASE, PREFIX + "ROLE": ROLE,
            PREFIX + "PASSWORD": url.password, PREFIX + "APPROVED_DATABASE": DATABASE,
        }
        environment = {key: os.environ.get(key) for key in process_settings}
        os.environ.update(process_settings)
        report["stage"] = "initial_migration"
        foundation.migration(engine, url, "upgrade", pristine)
        report["objects"] = foundation.verify_actual_schema(engine, url)
        report["checks"]["initial_migration"] = {"status": "PASSED", "revision": report["objects"]["migration"]}
        app = create_app(local_maintenance=True)
        with app.app_context():
            sa.event.listen(db.engine, "do_connect", timeout_parameters)
            verify_local_target()
            verify_privileges(db.session.connection())
            db.session.rollback()
        RUN_CONTEXT = {"app": app, "engine": engine, "url": url,
                       "resource_status": report["provision_diagnostics"]["resource_status"]}
        report["stage"] = "integration_tests"
        report["tests"] = integration_suite(include_recovery=include_recovery)
        report["objects"] = foundation.verify_actual_schema(engine, url)
        with engine.connect() as connection:
            verify_disposable(connection, url)
            verify_privileges(connection)
        report["checks"]["final_identity_and_schema"] = {"status": "PASSED"}
        report["steps"].append(f"{report['tests']['passed']} integration tests passed; all test resources and rows retained")
        report["stage"], report["completed"] = "complete", True
    except Exception as error:
        report["error_type"] = type(error).__name__
        diagnostic = foundation.safe_verification_diagnostics(error)
        if diagnostic:
            report["verification_diagnostics"] = diagnostic
        if isinstance(error, foundation.ValidationFailure):
            report["tests"] = error.result
        safe_codes = {"PUBLIC_PRIVILEGES_REJECTED", "EXISTING_RUN_REPORT_REJECTED",
                      "AMBIENT_LIBPQ_SETTINGS_REJECTED", "EXPLICIT_CONFIRMATION_REJECTED",
                      "APPROVED_RESOURCE_IDENTITY_REJECTED","AUTOCOMMIT_REJECTED",
                      "UNAPPROVED_CONNECTION_REJECTED","DESTRUCTIVE_SQL_REJECTED"}
        if type(error) is RuntimeError and str(error) in safe_codes:
            report["failure_code"] = str(error)
        print("STOP: sanitized failure recorded; no retry or cleanup was attempted.")
    finally:
        RUN_CONTEXT = None
        if app is not None:
            try:
                with app.app_context():
                    db.session.remove()
                    db.engine.dispose()
            except Exception:
                report["application_disposal_failed"] = True
                report["completed"] = False
        # Do not overwrite an existing report, even for a rejected repeated invocation.
        if report.get("failure_code") == "EXISTING_RUN_REPORT_REJECTED":
            report_path = Path(tempfile.gettempdir()) / ("TeamAttendance-maintenance-rejected-" + __import__("uuid").uuid4().hex + ".json")
        foundation.finalize_report(report, report_path, engine)
        if connect_guard is not None:
            sa.event.remove(Engine,"do_connect",connect_guard)
            sa.event.remove(Engine,"begin",foundation.guard_transaction)
            sa.event.remove(Engine,"before_cursor_execute",guard_statement)
        for key, previous in environment.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
    return 0 if report["completed"] else 1


if __name__ == "__main__":
    # Tests and the runner must share the same in-process creation receipt.
    from scripts.validate_maintenance_postgresql import main as entry_point
    parser = argparse.ArgumentParser(description="Non-destructive, explicitly approved local PostgreSQL integration")
    parser.add_argument("--resource-suffix", required=True, help="The reviewed NEW 16-character lowercase hexadecimal suffix")
    parser.add_argument("--include-recovery", action="store_true", help="Compatibility flag; recovery cases are always included")
    arguments = parser.parse_args()
    raise SystemExit(entry_point(resource_suffix=arguments.resource_suffix, include_recovery=True))
