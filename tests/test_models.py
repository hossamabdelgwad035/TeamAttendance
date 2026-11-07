"""Offline metadata and migration checks. No application settings are loaded."""
import ast
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers

from app import create_app, models
from app.database import SCHEMA, include_name, include_object
from app.extensions import db

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {
    "users", "account_tokens", "role_change_requests", "login_history",
    "schedule_rules", "workdays", "holidays", "attendance_records",
    "attendance_events", "leave_types", "leave_years", "leave_requests",
    "leave_segments", "leave_accounts", "leave_ledger_entries",
    "leave_balance_adjustments", "leave_cancellation_requests",
    "leave_cancellation_segments", "leave_impact_reviews", "documents",
    "notifications", "audit_logs", "app_settings", "operational_runs",
}
PG = postgresql.dialect()


@pytest.fixture(autouse=True)
def no_secrets_or_connections(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Offline tests must not load .env or connect to a database")
    monkeypatch.setattr("config.load_dotenv", forbidden)
    monkeypatch.setattr("psycopg2.connect", forbidden)


def test_all_models_and_relationships_import():
    configure_mappers()
    assert {t.name for t in db.metadata.tables.values()} == EXPECTED
    assert len(models.__all__) == 24
    assert all(t.schema == SCHEMA for t in db.metadata.tables.values())


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_postgresql_table_definition(name):
    table = db.metadata.tables[f"{SCHEMA}.{name}"]
    assert list(table.primary_key.columns.keys()) == ["id"]
    assert isinstance(table.c.id.type, sa.Uuid)
    assert all(c.name for c in table.constraints)
    assert all(i.name for i in table.indexes)
    for fk in table.foreign_key_constraints:
        assert fk.ondelete == "RESTRICT"
        assert all(e.column.table.schema == SCHEMA for e in fk.elements)
    for column in table.columns:
        if isinstance(column.type, sa.DateTime):
            assert column.type.timezone is True
    ddl = str(sa.schema.CreateTable(table).compile(dialect=PG))
    assert f"CREATE TABLE {SCHEMA}.{name}" in ddl
    for index in table.indexes:
        assert str(sa.schema.CreateIndex(index).compile(dialect=PG))


def test_schema_filters_exclude_platform_and_default_schema():
    for schema in (None, "public", "auth", "storage", "realtime", "vault", "extensions"):
        assert not include_name(schema, "schema", {})
        table = sa.Table("external", sa.MetaData(), sa.Column("id", sa.Integer), schema=schema)
        assert not include_object(table, "external", "table", True, None)
    assert include_name(SCHEMA, "schema", {})
    assert not include_name("alembic_version", "table", {"schema_name": SCHEMA})
    assert include_object(models.User.__table__, "users", "table", False, None)


def test_test_factory_does_not_load_environment():
    app = create_app({"TESTING": True, "SECRET_KEY": "test-only",
                      "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    assert app.test_client().get("/").status_code == 200
    assert app.test_client().get("/health").get_json() == {"status": "ok"}
    assert app.extensions["migrate"].configure_args["version_table_schema"] == SCHEMA
    assert app.extensions["migrate"].configure_args["include_schemas"] is True


def check_text(model):
    return " ".join(str(c.sqltext) for c in model.__table__.constraints
                    if isinstance(c, sa.CheckConstraint))


def test_attendance_evidence_and_auto_checkout_metadata():
    text = check_text(models.AttendanceEvent)
    assert "system_auto_checkout" in text and "latitude IS NULL" in text
    assert "source <> 'self_service'" in text and "reported_accuracy_m IS NOT NULL" in text
    assert "source <> 'manual'" in text and "length(trim(reason)) > 0" in text
    assert "interval '12 hours'" in check_text(models.AttendanceRecord)
    assert "needs_review" in check_text(models.AttendanceRecord)
    assert models.AttendanceEvent.__table__.c.effective_at.type.timezone
    assert models.AttendanceEvent.__table__.c.processed_at.type.timezone
    assert "correction_history" in models.AttendanceRecord.__table__.c


def test_day_balances_and_hourly_precision():
    text = check_text(models.LeaveSegment)
    assert "kind = 'full_day' AND day_quantity = 1" in text
    assert "kind = 'hourly' AND day_quantity = 0 AND duration_minutes >= 60" in text
    assert "extract(second" in text
    assert isinstance(models.LeaveSegment.__table__.c.duration_minutes.type, sa.Integer)
    assert models.LeaveLedgerEntry.__table__.c.days_delta.type.scale == 4
    assert not any("hours_delta" in t.c for t in db.metadata.tables.values())


def test_no_self_approval_and_retention_metadata():
    assert "reviewed_by_id <> requester_id" in check_text(models.LeaveRequest)
    assert "reviewed_by_id <> beneficiary_id" in check_text(models.LeaveBalanceAdjustment)
    for model in (models.Document, models.Notification, models.LoginHistory, models.AuditLog):
        assert "interval '30 days'" in check_text(model)
    for model in (models.LeaveYear, models.LeaveAccount):
        assert "interval '6 months'" in check_text(model)
    assert "final_balance_days" in models.LeaveAccount.__table__.c


def revision_module():
    spec = spec_from_file_location("initial_revision", ROOT / "migrations/versions/0001_foundation.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def constraint_signature(constraint):
    result = (type(constraint).__name__, str(constraint.name), tuple(constraint.columns.keys()))
    if isinstance(constraint, sa.CheckConstraint):
        result += (str(constraint.sqltext),)
    if isinstance(constraint, sa.ForeignKeyConstraint):
        result += (tuple(e.target_fullname for e in constraint.elements), constraint.ondelete,
                   constraint.deferrable, constraint.initially)
    return result


def index_signature(index):
    return (str(index.name), index.unique, tuple(c.name for c in index.columns),
            str(index.dialect_options["postgresql"].get("where")))


def test_static_migration_chain_matches_model_metadata(monkeypatch):
    revision = revision_module()
    captured = sa.MetaData()
    statements = []
    def create_table(name, *args, **kwargs):
        return sa.Table(name, captured, *args, **kwargs)
    def create_index(name, table_name, columns, schema=None, **kwargs):
        sa.Index(name, *(captured.tables[f"{schema}.{table_name}"].c[c] for c in columns), **kwargs)
    monkeypatch.setattr(revision.op, "f", lambda value: value)
    monkeypatch.setattr(revision.op, "create_table", create_table)
    monkeypatch.setattr(revision.op, "create_index", create_index)
    monkeypatch.setattr(revision.op, "execute", statements.append)
    revision.upgrade()
    # Apply the reviewed head's metadata effect in memory only. No migration SQL
    # is executed, and the original foundation must remain non-deferrable.
    head = ast.parse((ROOT / "migrations/versions/0002_defer_leave_request_fk.py").read_text(encoding="utf-8"))
    upgrade = next(node for node in head.body if isinstance(node, ast.FunctionDef) and node.name == "upgrade")
    assert len(upgrade.body) == 1
    call = upgrade.body[0].value
    assert isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
    assert isinstance(call.func.value, ast.Name) and call.func.value.id == "op" and call.func.attr == "execute"
    assert len(call.args) == 1 and not call.keywords
    assert ast.literal_eval(call.args[0]) == (
        'ALTER TABLE "team_attendance"."leave_segments" '
        'ALTER CONSTRAINT "fk_leave_segments_request_identity" DEFERRABLE INITIALLY IMMEDIATE'
    )
    identity = next(c for c in captured.tables["team_attendance.leave_segments"].foreign_key_constraints
                    if c.name == "fk_leave_segments_request_identity")
    assert identity.deferrable is None and identity.initially is None
    identity.deferrable, identity.initially = True, "IMMEDIATE"
    assert set(captured.tables) == set(db.metadata.tables)
    for key, expected in db.metadata.tables.items():
        actual = captured.tables[key]
        assert list(actual.columns.keys()) == list(expected.columns.keys())
        for column in expected.columns:
            counterpart = actual.c[column.name]
            assert str(column.type.compile(dialect=PG)) == str(counterpart.type.compile(dialect=PG))
            assert column.nullable == counterpart.nullable
            def default_text(c):
                return str(c.server_default.arg.compile(dialect=PG)) if c.server_default is not None and hasattr(c.server_default.arg, "compile") else str(c.server_default.arg) if c.server_default is not None else None
            assert default_text(column) == default_text(counterpart)
        assert {constraint_signature(c) for c in actual.constraints} == {constraint_signature(c) for c in expected.constraints}
        assert {index_signature(i) for i in actual.indexes} == {index_signature(i) for i in expected.indexes}
    assert any("DEFERRABLE INITIALLY DEFERRED" in s for s in statements)
    assert any("guard_ledger_sources" in s for s in statements)


def test_offline_upgrade_and_downgrade_are_scoped():
    for target, downgrade in (("head", False), ("head:base", True)):
        buf = StringIO()
        cfg = Config(str(ROOT / "migrations/alembic.ini"), output_buffer=buf)
        if downgrade:
            command.downgrade(cfg, target, sql=True)
        else:
            command.upgrade(cfg, target, sql=True)
        sql = buf.getvalue()
        for schema in ("auth", "public", "storage", "realtime", "vault", "extensions"):
            assert f"{schema}." not in sql
        assert "CASCADE" not in sql
        if not downgrade:
            assert sql.count("CREATE TABLE team_attendance.") == 25  # 24 models and version table.
            assert "TIMESTAMP WITH TIME ZONE" in sql
            assert "BOOLEAN DEFAULT 1" not in sql
            assert "tr_leave_ledger_retention" in sql
            assert "tr_attendance_events_no_update" in sql


def test_online_migrations_are_disabled_by_default(monkeypatch):
    monkeypatch.delenv("TEAMATTENDANCE_MIGRATION_MODE", raising=False)
    cfg = Config(str(ROOT / "migrations/alembic.ini"))
    with pytest.raises(RuntimeError, match="Online migrations are disabled"):
        command.upgrade(cfg, "head")


@pytest.mark.parametrize("unsafe_url", [
    "postgresql+psycopg2://example.invalid/teamattendance_test_fake",
    "postgresql+psycopg2://127.0.0.1/production",
    "postgresql+psycopg2://127.0.0.1/teamattendance_test_fake?hostaddr=example.invalid",
])
def test_online_guard_rejects_nonisolated_targets(monkeypatch, unsafe_url):
    monkeypatch.setenv("TEAMATTENDANCE_MIGRATION_MODE", "local-test")
    monkeypatch.setenv("TEAMATTENDANCE_TEST_DATABASE_URL", unsafe_url)
    with pytest.raises(RuntimeError, match="isolated loopback"):
        command.upgrade(Config(str(ROOT / "migrations/alembic.ini")), "head")


def test_retention_defaults_share_database_clock():
    # A Python created_at default would disagree with the server expiry timestamp.
    for model in (models.LoginHistory, models.Notification, models.AuditLog):
        table = model.__table__
        assert table.c.created_at.default is None
        assert str(table.c.created_at.server_default.arg) == "now()"
        assert "30 days" in str(table.c.expires_at.server_default.arg)
    assert models.Document.__table__.c.uploaded_at.default is None
    assert "30 days" in str(models.Document.__table__.c.delete_after.server_default.arg)
