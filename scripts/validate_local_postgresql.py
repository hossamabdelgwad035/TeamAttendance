"""Run isolated PostgreSQL validation with private, interactive authentication.

No dotenv, application factory, production configuration, or Git commands.
Passwords and connection URLs exist only in this process and are never reported.
The workflow is non-destructive: no downgrade, schema reset, or resource deletion.
"""
import contextlib
import argparse
from datetime import datetime, timedelta, timezone
import getpass
from io import StringIO
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import uuid
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import psycopg2
from psycopg2 import sql
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL, Engine
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BindParameter, BinaryExpression

from app import models
from app.extensions import db
from app.local_postgres import (
    MARKER, normalize_loopback_address, snapshot, verify_disposable, verify_identity,
)

EXPECTED_MIGRATION_HEAD = "0002_defer_leave_request_fk"
RUN_CONTEXT = None
RETAINED_SUFFIX = "60ef2737f0494773"


def new_resource_suffix(value):
    return (isinstance(value,str) and re.fullmatch(r"[0-9a-f]{16}",value) is not None
            and value != RETAINED_SUFFIX)


def guard_connection(database,role):
    def guard(dialect,record,args,params):
        if (args or params.get("host") != "127.0.0.1" or params.get("port") != 5432
                or params.get("dbname") != database or params.get("user") != role
                or params.get("hostaddr","127.0.0.1") != "127.0.0.1" or params.get("service")):
            raise RuntimeError("UNAPPROVED_CONNECTION_REJECTED")
    return guard


def guard_transaction(connection):
    if connection.dialect.name == "postgresql" and connection.connection.driver_connection.autocommit is not False:
        raise RuntimeError("AUTOCOMMIT_REJECTED")


@contextlib.contextmanager
def expected_retention_delete(connection,entry_id):
    """One negative trigger test only; never a general DELETE/cleanup permission."""
    savepoint = connection.get_nested_transaction()
    if (RUN_CONTEXT is None or not isinstance(entry_id,uuid.UUID) or savepoint is None
            or not savepoint.is_active or connection.engine.url != RUN_CONTEXT["url"]
            or set(RUN_CONTEXT["resource_status"].values()) != {"confirmed_completed"}
            or "negative_retention_delete" in connection.info):
        raise RuntimeError("DESTRUCTIVE_SQL_REJECTED")
    connection.info["negative_retention_delete"] = (entry_id,connection.get_transaction(),savepoint)
    try:
        yield
    finally:
        connection.info.pop("negative_retention_delete",None)


def guard_statement(connection,cursor,statement,parameters,context,executemany):
    matches = list(re.finditer(r"(?im)(?:^|;)\s*(DROP|DELETE|TRUNCATE)\b",statement))
    if not matches:
        return
    # Only a bound DELETE of this test's newly inserted ledger row, on its
    # exact connection/root transaction/savepoint, can reach the retention trigger.
    ticket = connection.info.get("negative_retention_delete") if connection is not None else None
    compiled = getattr(context,"compiled",None)
    query = getattr(compiled,"statement",None)
    where = getattr(query,"whereclause",None)
    table = models.LeaveLedgerEntry.__table__
    rows = getattr(context,"compiled_parameters",None)
    if (RUN_CONTEXT is not None and ticket and len(matches) == 1 and matches[0][1].upper() == "DELETE"
            and not executemany and ";" not in statement.rstrip().rstrip(";")
            and connection.engine.url == RUN_CONTEXT["url"]
            and connection.get_transaction() is ticket[1]
            and connection.get_nested_transaction() is ticket[2] and ticket[2].is_active
            and getattr(query,"is_delete",False) and query.table.name == table.name and query.table.schema == table.schema
            and isinstance(where,BinaryExpression) and where.operator is operators.eq
            and where.left.compare(table.c.id) and isinstance(where.right,BindParameter)
            and isinstance(rows,list) and len(rows) == 1
            and rows[0].get(compiled.bind_names.get(where.right)) == ticket[0]):
        return
    raise RuntimeError("DESTRUCTIVE_SQL_REJECTED")


def validate_migration_version(version):
    """Require the reviewed current head, not merely the initial revision."""
    if version != EXPECTED_MIGRATION_HEAD:
        raise RuntimeError("Unexpected migration version.")


def safe_verification_diagnostics(error):
    """Copy only known verification codes and strictly boolean check outcomes."""
    diagnostic = getattr(error, "verification_diagnostics", None)
    codes = {
        "TEST_URL_REJECTED", "DISPOSABLE_IDENTITY_REJECTED",
        "RELATION_OUTSIDE_APPLICATION_SCHEMA", "APPLICATION_RELATION_REJECTED",
        "USER_FUNCTION_REJECTED", "DISPOSABLE_DATABASE_NOT_PRISTINE",
        "DISPOSABLE_INVENTORY_MISMATCH",
    }
    checks = {
        "test_url_accepted", "address_matches", "port_matches", "database_matches",
        "database_prefix_matches", "marker_matches", "owner_matches", "login_matches",
        "owner_prefix_matches", "not_superuser", "cannot_create_database",
        "cannot_create_role", "cannot_replicate", "cannot_bypass_rls",
        "no_role_memberships", "relation_schema_allowed", "relation_is_ordinary_table",
        "relation_name_allowed", "function_schemas_allowed", "function_names_allowed",
        "no_relations", "no_functions", "inventory_matches",
    }
    if (not isinstance(diagnostic, dict)
            or not isinstance(diagnostic.get("failure_code"), str)
            or diagnostic["failure_code"] not in codes
            or not isinstance(diagnostic.get("checks"), dict)):
        return None
    return {
        "failure_code": diagnostic["failure_code"],
        "checks": {name: value for name, value in diagnostic["checks"].items()
                   if isinstance(name, str) and name in checks and type(value) is bool},
    }


def finalize_report(report, report_path, engine):
    """Disposal failures cannot hide the original failure or prevent reporting."""
    try:
        if engine is not None:
            engine.dispose()
    except Exception:
        report["engine_disposal_failed"] = True
        report["completed"] = False
        report.setdefault("error_type", "RuntimeError")
    finally:
        os.environ.pop("TEAMATTENDANCE_TEST_DATABASE_URL", None)
        try:
            report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        except Exception:
            report["report_write_failure"] = "REPORT_WRITE_FAILED"
            report["completed"] = False
            report.setdefault("error_type", "RuntimeError")
            print("STOP: REPORT_WRITE_FAILED; sanitized report follows on console only.")
        print(json.dumps(report, indent=2))
        if "report_write_failure" not in report:
            print("Sanitized report:", report_path)


class ValidationResults:
    def __init__(self):
        self.passed = 0
        self.skipped = 0
        self.failures = []
        self.seed_inventory = None
        self.verification_failures = []
        self.postgresql_passed = 0
        self.postgresql_skipped = 0
        self.collected = 0

    def pytest_collection_finish(self,session):
        self.collected = len(session.items)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        outcome = yield
        report = outcome.get_result()
        if report.failed and call.excinfo is not None:
            diagnostic = safe_verification_diagnostics(call.excinfo.value)
            if diagnostic is not None:
                self.verification_failures.append({"phase": report.when, **diagnostic})

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(self, fixturedef, request):
        outcome = yield
        if fixturedef.argname == "local_database" and outcome.excinfo is None:
            engine, ids, _ = outcome.get_result()
            allowed_rows = {
                "users": {ids["leader"], ids["employee"]},
                "schedule_rules": {ids["rule"]}, "workdays": {ids["day"]},
                "leave_types": {ids["type"]}, "leave_years": {ids["year"]},
                "leave_accounts": {ids["account"]},
            }
            with engine.connect() as connection:
                url = engine.url
                verify_identity(connection, url)
                for table in db.metadata.tables.values():
                    actual = set(connection.execute(sa.select(table.c.id)).scalars())
                    if actual != allowed_rows.get(table.name, set()):
                        raise RuntimeError("Unexpected fixture rows; validation stopped.")
                self.seed_inventory = snapshot(connection, url)

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and report.passed:
            self.passed += 1
            if report.nodeid.startswith("tests/test_postgresql.py::"):
                self.postgresql_passed += 1
        elif report.skipped:
            self.skipped += 1
            if report.nodeid.startswith("tests/test_postgresql.py::"):
                self.postgresql_skipped += 1
        elif report.failed:
            # Node IDs are sanitized: parametrized tests can include fake URLs.
            node = re.sub(r"\[.*\]", "[case]", report.nodeid)
            self.failures.append({"test": node, "phase": report.when})


def run_pytest(targets):
    plugin = ValidationResults()
    with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
        code = pytest.main(["-p", "no:terminal", "-x", "-W", "error::sqlalchemy.exc.SAWarning", *targets], plugins=[plugin])
    summary = {"exit_code": int(code), "passed": plugin.passed,
               "skipped": plugin.skipped, "failures": plugin.failures,
               "postgresql_passed": plugin.postgresql_passed,
               "postgresql_skipped": plugin.postgresql_skipped,
               "verification_failures": plugin.verification_failures}
    if code or plugin.skipped or plugin.seed_inventory is None or plugin.collected != 8 or plugin.passed != 8:
        raise ValidationFailure("PostgreSQL tests did not complete successfully", summary)
    return summary, plugin.seed_inventory


class ValidationFailure(RuntimeError):
    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


def normalize_administrator_address(value):
    """Use the same address boundary as the disposable database connection."""
    return normalize_loopback_address(value)


def provision(diagnostics=None, *, resource_suffix=None):
    if diagnostics is None:
        diagnostics = {}
    resource_status = diagnostics["resource_status"] = {
        operation: "not_attempted" for operation in (
            "role_creation", "database_creation", "isolation_marker",
            "public_privilege_revocation",
        )
    }
    if resource_suffix is not None and (not isinstance(resource_suffix, str)
                                        or not re.fullmatch(r"[0-9a-f]{16}", resource_suffix)):
        raise RuntimeError("Invalid approved resource suffix; provisioning was not attempted.")
    suffix = resource_suffix if resource_suffix is not None else uuid.uuid4().hex[:16]
    role = "teamattendance_test_role_" + suffix
    database = "teamattendance_test_" + suffix
    password = getpass.getpass("Local PostgreSQL administrator password (hidden; never saved): ")
    if resource_suffix is not None and (not isinstance(password, str) or not password):
        raise RuntimeError("Administrator password is required; no connection was attempted.")
    administrator = psycopg2.connect(host="127.0.0.1", hostaddr="127.0.0.1", port=5432, dbname="postgres",
                                    user="postgres", password=password, connect_timeout=5)
    password = None
    administrator.autocommit = True
    try:
        with administrator.cursor() as cursor:
            cursor.execute("SELECT inet_server_addr()::text, inet_server_port(), current_database(), current_user")
            identity = cursor.fetchone()
            expected_identity = ("127.0.0.1", 5432, "postgres", "postgres")
            normalized_address = normalize_administrator_address(identity[0])
            checked_identity = (normalized_address, *identity[1:])
            # Only these four non-secret identity fields are diagnostic output.
            # repr preserves bytes evidence without changing the comparison.
            diagnostics["identity_fields"] = {
                name: {
                    "value": repr(value) if isinstance(value, bytes) else value,
                    "python_type": type(value).__name__,
                    "expected_value": expected,
                    "matches_expected": checked == expected,
                }
                for name, value, checked, expected in zip(
                    ("server_address", "server_port", "database_name", "login_role"),
                    identity, checked_identity, expected_identity,
                )
            }
            diagnostics["normalized_server_address"] = normalized_address
            if checked_identity != ("127.0.0.1", 5432, "postgres", "postgres"):
                diagnostics["failure_code"] = "ADMIN_IDENTITY_MISMATCH"
                raise RuntimeError("Administrator connection is not the expected local server.")
            cursor.execute("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=%s), EXISTS(SELECT 1 FROM pg_database WHERE datname=%s)", (role, database))
            name_exists = cursor.fetchone()
            diagnostics["generated_names"] = {
                "role": role, "role_exists": name_exists[0],
                "database": database, "database_exists": name_exists[1],
                "existence_check_before_creation": True,
            }
            if any(name_exists):
                diagnostics["failure_code"] = "GENERATED_TEST_NAME_COLLISION"
                raise RuntimeError("Generated test name already exists; nothing was overwritten.")
            # Generate the test password inside PostgreSQL. The SQL text itself
            # contains no password, and only a generic error may escape the block.
            block = sql.SQL("""
                DO $bootstrap$
                DECLARE generated_password text := gen_random_uuid()::text || gen_random_uuid()::text;
                BEGIN
                    EXECUTE format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L VALID UNTIL %L',
                                   {role}, generated_password, {expiry});
                    PERFORM set_config('teamattendance.test_password', generated_password, false);
                EXCEPTION WHEN OTHERS THEN
                    RAISE EXCEPTION 'Disposable test role creation failed';
                END;
                $bootstrap$;
            """).format(role=sql.Literal(role), expiry=sql.Literal((datetime.now(timezone.utc)+timedelta(hours=24)).isoformat()))
            resource_status["role_creation"] = "outcome_unknown"
            cursor.execute(block)
            resource_status["role_creation"] = "confirmed_completed"
            cursor.execute("SELECT current_setting('teamattendance.test_password')")
            test_password = cursor.fetchone()[0]
            resource_status["database_creation"] = "outcome_unknown"
            cursor.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(sql.Identifier(database), sql.Identifier(role)))
            resource_status["database_creation"] = "confirmed_completed"
            resource_status["isolation_marker"] = "outcome_unknown"
            cursor.execute(sql.SQL("COMMENT ON DATABASE {} IS %s").format(sql.Identifier(database)), (MARKER,))
            resource_status["isolation_marker"] = "confirmed_completed"
            resource_status["public_privilege_revocation"] = "outcome_unknown"
            cursor.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database)))
            resource_status["public_privilege_revocation"] = "confirmed_completed"
        return URL.create("postgresql+psycopg2", username=role, password=test_password,
                          host="127.0.0.1", port=5432, database=database,
                          query={"sslmode": "disable"})
    finally:
        original_error_active = sys.exc_info()[0] is not None
        try:
            administrator.close()
        except Exception:
            diagnostics["administrator_close_failed"] = True
            if not original_error_active:
                raise RuntimeError("Administrator connection close failed; details suppressed.") from None


def migration(engine, url, direction, expected):
    # Independent fresh connection check before invoking any migration.
    with engine.connect() as connection:
        verify_disposable(connection, url, expected=expected)
    cfg = Config(str(ROOT / "migrations/alembic.ini"))
    cfg.attributes["validation_inventory"] = expected
    with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
        if direction == "downgrade":
            command.downgrade(cfg, "base")
        else:
            command.upgrade(cfg, "head")
    with engine.connect() as connection:
        return snapshot(connection, url)


def verify_actual_schema(engine, url):
    from sqlalchemy.dialects import postgresql
    dialect = postgresql.dialect()
    with engine.connect() as connection:
        verify_identity(connection, url)
        snapshot(connection, url)
        inspector = sa.inspect(connection)
        expected_tables = {t.name for t in db.metadata.tables.values()}
        if set(inspector.get_table_names(schema="team_attendance")) != expected_tables | {"alembic_version"}:
            raise RuntimeError("Actual PostgreSQL tables do not match model metadata.")
        counts = {"application_tables": len(expected_tables), "foreign_keys": 0,
                  "check_constraints": 0, "unique_constraints": 0, "model_indexes": 0}
        for table in db.metadata.tables.values():
            columns = {c["name"]: c for c in inspector.get_columns(table.name, schema="team_attendance")}
            if not isinstance(columns["id"]["type"], sa.Uuid):
                raise RuntimeError("A primary key is not UUID.")
            if inspector.get_pk_constraint(table.name, schema="team_attendance")["constrained_columns"] != ["id"]:
                raise RuntimeError("Unexpected primary key columns.")
            for column in table.columns:
                if isinstance(column.type, sa.DateTime) and not columns[column.name]["type"].timezone:
                    raise RuntimeError("A timestamp is missing timezone support.")
                if isinstance(column.type, sa.Date) and not isinstance(column.type, sa.DateTime):
                    if not isinstance(columns[column.name]["type"], sa.Date):
                        raise RuntimeError("A work-date column has the wrong type.")
            foreign = inspector.get_foreign_keys(table.name, schema="team_attendance")
            if len(foreign) != len(table.foreign_key_constraints) or any(f["referred_schema"] != "team_attendance" or f["options"].get("ondelete") != "RESTRICT" for f in foreign):
                raise RuntimeError("Foreign key scope or deletion policy mismatch.")
            checks = inspector.get_check_constraints(table.name, schema="team_attendance")
            unique = inspector.get_unique_constraints(table.name, schema="team_attendance")
            if len(checks) != sum(isinstance(c,sa.CheckConstraint) for c in table.constraints):
                raise RuntimeError("Missing PostgreSQL check constraints.")
            if len(unique) != sum(isinstance(c,sa.UniqueConstraint) for c in table.constraints):
                raise RuntimeError("Missing PostgreSQL unique constraints.")
            indexes = {i["name"]: i for i in inspector.get_indexes(table.name, schema="team_attendance")}
            for index in table.indexes:
                name = dialect.identifier_preparer.format_index(index).strip('"')
                if name not in indexes or indexes[name]["unique"] != bool(index.unique):
                    raise RuntimeError("Missing or mismatched index.")
                if index.dialect_options["postgresql"].get("where") is not None and not indexes[name].get("dialect_options",{}).get("postgresql_where"):
                    raise RuntimeError("Missing PostgreSQL partial-index predicate.")
            counts["foreign_keys"] += len(foreign)
            counts["check_constraints"] += len(checks)
            counts["unique_constraints"] += len(unique)
            counts["model_indexes"] += len(table.indexes)
        version = connection.exec_driver_sql("SELECT version_num FROM team_attendance.alembic_version").scalar_one()
        validate_migration_version(version)
        trigger_count = connection.exec_driver_sql("SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='team_attendance' AND NOT t.tgisinternal").scalar_one()
        if trigger_count != 8:
            raise RuntimeError("Missing PostgreSQL integrity triggers.")
        counts.update({"triggers": trigger_count, "migration": version})
        return counts


def reset_empty_schema(engine, url, expected):
    # Only known, empty objects left by the successful downgrade may be dropped.
    with engine.begin() as connection:
        verify_disposable(connection, url, expected=expected, lock_tables=True)
        if set(expected["rows"]) != {"alembic_version"} or expected["functions"]:
            raise RuntimeError("Downgrade did not leave only the version table.")
        if connection.exec_driver_sql("SELECT count(*) FROM team_attendance.alembic_version").scalar_one():
            raise RuntimeError("Version table is not empty.")
        connection.exec_driver_sql("DROP TABLE team_attendance.alembic_version")
        remaining = snapshot(connection, url)
        # Recheck identity and the new known-empty inventory before DROP SCHEMA.
        verify_disposable(connection, url, expected=remaining, pristine=True)
        connection.exec_driver_sql("DROP SCHEMA team_attendance")
    with engine.connect() as connection:
        verify_disposable(connection, url, pristine=True)


def validate_non_destructive(engine, url, report):
    """The foundation fixture alone migrates/seeds this new database; retain it."""
    report["stage"] = "foundation_tests"
    report["checks"]["initial_migration"] = {"status": "NOT_VERIFIED"}
    result, inventory = run_pytest([str(ROOT/"tests/test_postgresql.py")])
    report["tests"] = result
    report["postgresql_tests"] = {
        "passed": result["postgresql_passed"], "skipped": result["postgresql_skipped"],
    }
    with engine.connect() as connection:
        verify_disposable(connection, url, expected=inventory)
    report["objects"] = verify_actual_schema(engine, url)
    report["checks"]["initial_migration"] = {"status": "PASSED"}
    report["steps"].append("Eight foundation tests and migrated schema verified; all resources retained")


def main(resource_suffix=None):
    global RUN_CONTEXT
    if not new_resource_suffix(resource_suffix):
        print("STOP: EXPLICIT_NEW_RESOURCE_SUFFIX_REQUIRED; no connection attempted.")
        return 2
    if not sys.stdin.isatty():
        print("STOP: run this script yourself in a private local terminal; no credentials were requested.")
        return 2
    os.chdir(ROOT)
    report = {
        "stage": "provision", "steps": [], "completed": False,
        "mode": "non_destructive",
        "checks": {
            "initial_migration": {"status": "NOT_RUN"},
            **{name: {"status": "SKIPPED", "reason": "Non-destructive mode"}
               for name in ("downgrade", "reversibility", "reupgrade", "schema_reset")},
        },
    }
    database,role = "teamattendance_test_"+resource_suffix,"teamattendance_test_role_"+resource_suffix
    report.update(database=database,role=role,host="127.0.0.1",port=5432,group="foundation",expected_cases=8)
    report_path = Path(tempfile.gettempdir()) / ("TeamAttendance-foundation-" + resource_suffix + ".json")
    engine = None
    connect_guard = None
    environment = {}
    try:
        if report_path.exists(): raise RuntimeError("EXISTING_RUN_REPORT_REJECTED")
        if any(k.startswith("PG") and v for k,v in os.environ.items()): raise RuntimeError("AMBIENT_LIBPQ_SETTINGS_REJECTED")
        print("NEW database:",database,"; NEW limited role:",role)
        if input("Type the exact database name to authorize this one attempt: ") != database:
            raise RuntimeError("EXPLICIT_CONFIRMATION_REJECTED")
        with warnings.catch_warnings():
            warnings.simplefilter("error",getpass.GetPassWarning)
            url = provision(report.setdefault("provision_diagnostics", {}),resource_suffix=resource_suffix)
        if (url.host,url.port,url.database,url.username) != ("127.0.0.1",5432,database,role):
            raise RuntimeError("APPROVED_RESOURCE_IDENTITY_REJECTED")
        from scripts.validate_maintenance_postgresql import verify_privileges, timeout_parameters
        connect_guard = guard_connection(database,role)
        sa.event.listen(Engine,"do_connect",connect_guard)
        sa.event.listen(Engine,"begin",guard_transaction)
        sa.event.listen(Engine,"before_cursor_execute",guard_statement)
        settings = {"TEAMATTENDANCE_TEST_DATABASE_URL":url.render_as_string(hide_password=False),
            "TEAMATTENDANCE_MIGRATION_MODE":"local-test","TEAMATTENDANCE_RUN_LOCAL_POSTGRES_TESTS":"1",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD":"1","PYTEST_ADDOPTS":"","PYTEST_PLUGINS":""}
        environment = {k:os.environ.get(k) for k in settings}
        os.environ.update(settings)
        engine = sa.create_engine(url, hide_parameters=True, connect_args={"hostaddr":"127.0.0.1","connect_timeout":5})
        sa.event.listen(engine,"do_connect",timeout_parameters)
        with engine.connect() as connection:
            verify_disposable(connection, url, pristine=True)
            verify_privileges(connection)
        RUN_CONTEXT = {"url":url,"resource_status":report["provision_diagnostics"]["resource_status"]}
        report["steps"].append("New dedicated non-superuser role and pristine marked database verified")
        validate_non_destructive(engine, url, report)
        report["stage"] = "complete"
        report["completed"] = True
    except Exception as exc:
        report["error_type"] = type(exc).__name__
        if type(exc) is RuntimeError and str(exc) in {"EXISTING_RUN_REPORT_REJECTED","AMBIENT_LIBPQ_SETTINGS_REJECTED",
                "EXPLICIT_CONFIRMATION_REJECTED","APPROVED_RESOURCE_IDENTITY_REJECTED","PUBLIC_PRIVILEGES_REJECTED",
                "UNAPPROVED_CONNECTION_REJECTED","DESTRUCTIVE_SQL_REJECTED","AUTOCOMMIT_REJECTED"}:
            report["failure_code"] = str(exc)
        verification_diagnostics = safe_verification_diagnostics(exc)
        if verification_diagnostics is not None:
            report["verification_diagnostics"] = verification_diagnostics
        if isinstance(exc,ValidationFailure):
            report["test_failure"] = exc.result
        original = getattr(exc,"orig",exc)
        if getattr(original,"pgcode",None):
            report["sqlstate"] = original.pgcode
        diag=getattr(original,"diag",None)
        if diag and getattr(diag,"constraint_name",None):
            report["constraint"] = diag.constraint_name
        print("STOP: validation encountered an unexpected error. No further operations were attempted.")
    finally:
        RUN_CONTEXT = None
        if report.get("failure_code") == "EXISTING_RUN_REPORT_REJECTED":
            report_path = Path(tempfile.gettempdir())/("TeamAttendance-foundation-rejected-"+uuid.uuid4().hex+".json")
        finalize_report(report, report_path, engine)
        if connect_guard is not None:
            sa.event.remove(Engine,"do_connect",connect_guard)
            sa.event.remove(Engine,"begin",guard_transaction)
            sa.event.remove(Engine,"before_cursor_execute",guard_statement)
        for key,previous in environment.items():
            if previous is None: os.environ.pop(key,None)
            else: os.environ[key] = previous
    return 0 if report["completed"] else 1


if __name__ == "__main__":
    from scripts.validate_local_postgresql import main as entry_point
    parser = argparse.ArgumentParser(description="Fresh isolated PostgreSQL foundation validation (8 cases)")
    parser.add_argument("--resource-suffix",required=True)
    raise SystemExit(entry_point(parser.parse_args().resource_suffix))
