"""Private-terminal validation of 0001 -> 0002 -> 0001 -> 0002 on NEW local resources.

No application factory, dotenv, test-row writes, resource deletion or schema reset.
Only the explicitly bounded downgrade of 0002 is permitted.
"""
import argparse
import contextlib
from getpass import GetPassWarning
from io import StringIO
import os
from pathlib import Path
import re
import sys
import tempfile
import uuid
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.extensions import db
from app.local_postgres import verify_disposable
from scripts import validate_local_postgresql as foundation
from scripts.validate_maintenance_postgresql import verify_privileges

INITIAL = "0001_foundation"
HEAD = "0002_defer_leave_request_fk"
FK_NAME = "fk_leave_segments_request_identity"


class VerificationError(RuntimeError):
    def __init__(self, code):
        super().__init__("Isolated migration verification failed; details suppressed.")
        self.code = code


def require(condition, code):
    if condition is not True:
        raise VerificationError(code)


def check_chain():
    config = Config(str(ROOT / "migrations/alembic.ini"))
    scripts = ScriptDirectory.from_config(config)
    require(scripts.get_heads() == [HEAD], "UNEXPECTED_MIGRATION_HEAD")
    require([(r.revision, r.down_revision) for r in scripts.walk_revisions()] ==
            [(HEAD, INITIAL), (INITIAL, None)], "UNEXPECTED_MIGRATION_CHAIN")


def check_fk(row, deferrable):
    expected = {
        "schema_name": "team_attendance", "table_name": "leave_segments", "name": FK_NAME,
        "kind": "f", "referenced_schema": "team_attendance", "referenced_table": "leave_requests",
        "local_columns": ["request_id", "user_id", "kind"],
        "referenced_columns": ["id", "requester_id", "kind"],
        "delete_action": "r", "update_action": "a", "match_type": "s", "validated": True,
        "deferrable": deferrable, "initially_deferred": False,
    }
    require(all(row.get(key) == value for key, value in expected.items()), "FOREIGN_KEY_PROPERTIES_REJECTED")


def normalized_constraints(rows):
    normalized = []
    for row in rows:
        value = dict(row)
        if (value["schema_name"], value["table_name"], value["name"]) == ("team_attendance", "leave_segments", FK_NAME):
            # Only these fields may change. OID, columns and referential actions must not.
            for field in ("deferrable", "initially_deferred", "definition"):
                value.pop(field)
            value["catalog_properties"] = {
                key: item for key, item in value["catalog_properties"].items()
                if key not in {"condeferrable", "condeferred"}
            }
        normalized.append(value)
    return normalized


def compare_catalogs(baseline, actual):
    require(normalized_constraints(baseline["constraints"]) == normalized_constraints(actual["constraints"]),
            "UNEXPECTED_CONSTRAINT_CHANGE")
    for key in ("columns", "permissions", "relations", "functions", "triggers", "row_counts"):
        require(baseline[key] == actual[key], "UNEXPECTED_" + key.upper() + "_CHANGE")


def read_catalog(connection, url):
    inventory = verify_disposable(connection, url)
    verify_privileges(connection)
    expected_tables = {table.name for table in db.metadata.tables.values()}
    actual_tables = {name for _, name, kind, _ in inventory["relations"] if kind == "r"}
    require(actual_tables == expected_tables | {"alembic_version"}, "APPLICATION_SCHEMA_REJECTED")
    constraints = [dict(row) for row in connection.execute(sa.text("""
        SELECT c.oid AS oid, n.nspname AS schema_name, t.relname AS table_name,
               c.conname AS name, c.contype AS kind, c.condeferrable AS deferrable,
               c.condeferred AS initially_deferred, c.convalidated AS validated,
               rn.nspname AS referenced_schema, rt.relname AS referenced_table,
               c.confdeltype AS delete_action, c.confupdtype AS update_action,
               c.confmatchtype AS match_type,
               ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY k(num, ord)
                     JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num ORDER BY k.ord) AS local_columns,
               ARRAY(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY k(num, ord)
                     JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num ORDER BY k.ord) AS referenced_columns,
               pg_get_constraintdef(c.oid) AS definition, to_jsonb(c) AS catalog_properties
        FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        LEFT JOIN pg_class rt ON rt.oid = c.confrelid
        LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
        WHERE n.nspname = 'team_attendance' ORDER BY t.relname, c.conname
    """)).mappings()]
    identity = [row for row in constraints if row["table_name"] == "leave_segments" and row["name"] == FK_NAME]
    require(len(identity) == 1, "FOREIGN_KEY_MISSING_OR_AMBIGUOUS")
    columns = [tuple(row) for row in connection.execute(sa.text("""
        SELECT t.relname, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod),
               a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attribute a JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE n.nspname = 'team_attendance' AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY t.relname, a.attnum
    """))]
    permissions = {}
    queries = {
        "database": "SELECT datdba, datacl::text FROM pg_database WHERE datname = current_database()",
        "schemas": "SELECT nspname, nspowner, nspacl::text FROM pg_namespace WHERE nspname NOT LIKE 'pg_%' AND nspname <> 'information_schema' ORDER BY nspname",
        "relations": "SELECT c.relname, c.relowner, c.relacl::text FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='team_attendance' ORDER BY c.relname",
        "columns": "SELECT c.relname,a.attnum,a.attacl::text FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='team_attendance' AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname,a.attnum",
        "functions": "SELECT p.proname,p.proowner,p.proacl::text FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='team_attendance' ORDER BY p.proname",
        "defaults": "SELECT defaclrole,defaclnamespace,defaclobjtype,defaclacl::text FROM pg_default_acl ORDER BY oid",
    }
    for key, query in queries.items():
        permissions[key] = [tuple(row) for row in connection.execute(sa.text(query))]
    schema_owner = connection.execute(sa.text(
        "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='team_attendance'"
    )).scalar_one()
    require(schema_owner == url.username, "APPLICATION_SCHEMA_OWNER_REJECTED")
    counts = {table.name: connection.scalar(sa.select(sa.func.count()).select_from(table))
              for table in db.metadata.tables.values()}
    require(all(count == 0 for count in counts.values()), "UNEXPECTED_APPLICATION_ROWS")
    return {
        "inventory": inventory, "constraints": constraints, "fk": identity[0],
        "columns": columns, "permissions": permissions, "row_counts": counts,
        **{key: inventory[key] for key in ("relations", "functions", "triggers")},
        "version": connection.exec_driver_sql("SELECT version_num FROM team_attendance.alembic_version").scalar_one(),
    }


def transition(engine, url, direction, target, expected):
    allowed = {(None, "upgrade", INITIAL), (INITIAL, "upgrade", HEAD), (HEAD, "downgrade", INITIAL)}
    current = expected.get("version")
    require((current, direction, target) in allowed, "MIGRATION_TRANSITION_REJECTED")
    # Recheck a fresh connection immediately before every migration, especially downgrade.
    with engine.connect() as connection:
        if current is None:
            verify_disposable(connection, url, expected=expected["inventory"], pristine=True)
            verify_privileges(connection)
        else:
            require(read_catalog(connection, url) == expected, "PRE_MIGRATION_CATALOG_CHANGED")
    config = Config(str(ROOT / "migrations/alembic.ini"))
    config.attributes["validation_inventory"] = expected["inventory"]
    with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
        if direction == "downgrade":
            command.downgrade(config, INITIAL)  # Never base, -1, or another user-supplied target.
        else:
            command.upgrade(config, target)
    with engine.connect() as connection:
        result = read_catalog(connection, url)
    require(result["version"] == target, "MIGRATION_VERSION_REJECTED")
    check_fk(result["fk"], target == HEAD)
    return result


def verification_cycle(engine, url, pristine, report):
    state = {"inventory": pristine}
    baseline = None
    for label, direction, target in (
        ("initial_upgrade", "upgrade", INITIAL), ("head_upgrade", "upgrade", HEAD),
        ("bounded_downgrade", "downgrade", INITIAL), ("head_reupgrade", "upgrade", HEAD),
    ):
        report["stage"] = label
        report["checks"][label] = {"status": "STARTED"}
        state = transition(engine, url, direction, target, state)
        if baseline is None:
            baseline = state
        else:
            compare_catalogs(baseline, state)
        report["checks"][label] = {
            "status": "PASSED", "revision": target,
            "foreign_key": {key: state["fk"][key] for key in (
                "name", "schema_name", "table_name", "kind", "local_columns", "referenced_schema",
                "referenced_table", "referenced_columns", "delete_action", "deferrable", "initially_deferred")},
            "other_catalog_objects_unchanged": True,
        }
    report["objects"] = foundation.verify_actual_schema(engine, url)
    report["checks"]["final_schema"] = {"status": "PASSED"}


def main(resource_suffix):
    if not isinstance(resource_suffix, str) or not re.fullmatch(r"[0-9a-f]{16}", resource_suffix):
        print("STOP: INVALID_RESOURCE_SUFFIX; no connection attempted.")
        return 2
    if not sys.stdin.isatty():
        print("STOP: PRIVATE_INTERACTIVE_TERMINAL_REQUIRED; no connection attempted.")
        return 2
    database = "teamattendance_test_" + resource_suffix
    role = "teamattendance_test_role_" + resource_suffix
    report = {"database": database, "role": role, "host": "127.0.0.1", "port": 5432,
              "stage": "preflight", "completed": False, "mode": "bounded_migration_reversibility",
              "checks": {name: {"status": "NOT_RUN"} for name in (
                  "initial_upgrade", "head_upgrade", "bounded_downgrade", "head_reupgrade", "final_schema")},
              "deletion": "SKIPPED", "cleanup": "SKIPPED"}
    report_path = Path(tempfile.gettempdir()) / ("TeamAttendance-leave-fk-" + resource_suffix + ".json")
    engine = None
    previous_environment = {}
    try:
        require(not report_path.exists(), "EXISTING_REPORT_REJECTED")
        require(not any(key.startswith("PG") and value for key, value in os.environ.items()), "AMBIENT_LIBPQ_SETTINGS_REJECTED")
        check_chain()
        print("NEW database:", database)
        print("NEW dedicated role:", role)
        print("Only 127.0.0.1:5432; downgrade is bounded to 0001; resources will be retained.")
        require(input("Type the exact database name to authorize this one attempt: ") == database,
                "EXPLICIT_CONFIRMATION_REJECTED")
        report["stage"] = "provision"
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            url = foundation.provision(report.setdefault("provision_diagnostics", {}), resource_suffix=resource_suffix)
        require(url.database == database and url.username == role and url.host == "127.0.0.1" and url.port == 5432,
                "APPROVED_TARGET_REJECTED")
        engine = sa.create_engine(url, hide_parameters=True, connect_args={
            "hostaddr": "127.0.0.1", "connect_timeout": 5,
            "options": "-c statement_timeout=30000 -c lock_timeout=10000"})
        with engine.connect() as connection:
            pristine = verify_disposable(connection, url, pristine=True)
            verify_privileges(connection)
        report["checks"]["pristine_identity_and_privileges"] = {"status": "PASSED"}
        settings = {"TEAMATTENDANCE_TEST_DATABASE_URL": url.render_as_string(hide_password=False),
                    "TEAMATTENDANCE_MIGRATION_MODE": "local-test"}
        previous_environment = {key: os.environ.get(key) for key in settings}
        os.environ.update(settings)
        verification_cycle(engine, url, pristine, report)
        report["completed"], report["stage"] = True, "complete"
    except Exception as error:
        report["error_type"] = type(error).__name__
        if isinstance(error, VerificationError):
            report["failure_code"] = error.code
        diagnostic = foundation.safe_verification_diagnostics(error)
        if diagnostic:
            report["verification_diagnostics"] = diagnostic
        sqlstate = getattr(getattr(error, "orig", error), "pgcode", None)
        if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
            report["sqlstate"] = sqlstate
        print("STOP: sanitized failure recorded; no retry or resource cleanup attempted.")
    finally:
        if report.get("failure_code") == "EXISTING_REPORT_REJECTED":
            report_path = Path(tempfile.gettempdir()) / ("TeamAttendance-leave-fk-rejected-" + uuid.uuid4().hex + ".json")
        foundation.finalize_report(report, report_path, engine)
        for key, value in previous_environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return 0 if report["completed"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify the reviewed FK migration on NEW isolated local resources only")
    parser.add_argument("--resource-suffix", required=True)
    raise SystemExit(main(parser.parse_args().resource_suffix))
