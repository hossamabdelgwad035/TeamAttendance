"""Offline boundary tests: no CLI execution, driver calls, SQL, or real maintenance."""
from datetime import date, datetime, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

import app as application
import config
from app import create_app
from app.attendance import rules, services
from app.extensions import db
from app import local_maintenance as local


def settings():
    return {local.PREFIX + "DATABASE": "teamattendance_test_offline",
            local.PREFIX + "ROLE": "teamattendance_test_role_offline",
            local.PREFIX + "PASSWORD": "offline-secret-sentinel",
            local.PREFIX + "APPROVED_DATABASE": "teamattendance_test_offline"}


@pytest.fixture(autouse=True)
def no_database_or_dotenv(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No database connection or dotenv/default configuration is permitted")

    event.listen(Engine, "do_connect", forbidden)
    monkeypatch.setattr(config, "load_dotenv", forbidden)
    monkeypatch.setattr(application, "environment_config", forbidden)
    for key in list(__import__("os").environ):
        if key.startswith(local.PREFIX) or key.startswith("PG"):
            monkeypatch.delenv(key)
    yield
    event.remove(Engine, "do_connect", forbidden)


def configure(monkeypatch):
    for key, value in settings().items():
        monkeypatch.setenv(key, value)


def connection_parameters():
    return dict(host="127.0.0.1", hostaddr="127.0.0.1", port=5432,
                dbname="teamattendance_test_offline", user="teamattendance_test_role_offline",
                password="offline-secret-sentinel", sslmode="disable")


@pytest.mark.parametrize("missing", ["DATABASE", "ROLE", "PASSWORD", "APPROVED_DATABASE"])
def test_missing_local_field_fails_before_factory_or_connection(missing):
    env = settings()
    del env[local.PREFIX + missing]
    with pytest.raises(local.LocalMaintenanceError) as caught:
        local.local_settings(env)
    assert str(caught.value) == local.ERROR
    assert "offline-secret-sentinel" not in str(caught.value)


@pytest.mark.parametrize("field,value", [
    ("DATABASE", "postgres"), ("DATABASE", "unrelated"),
    ("DATABASE", "teamattendance_test_name/remote"), ("DATABASE", "teamattendance_test_"),
    ("DATABASE", "teamattendance_test_" + "a" * 64),
    ("ROLE", "postgres"), ("ROLE", "ordinary_role"),
    ("APPROVED_DATABASE", "true"), ("APPROVED_DATABASE", "teamattendance_test_other"),
    ("PASSWORD", ""), ("PASSWORD", " "),
    ("HOST", "remote.invalid"), ("PORT", "5433"), ("URL", "secret-url-sentinel"),
])
def test_unsafe_or_ambiguous_local_settings_fail_closed(field, value):
    env = {**settings(), local.PREFIX + field: value}
    with pytest.raises(local.LocalMaintenanceError) as caught:
        local.local_settings(env)
    assert str(caught.value) == local.ERROR
    assert "secret-url-sentinel" not in str(caught.value)


@pytest.mark.parametrize("field", ["PGHOST", "PGHOSTADDR", "PGSERVICE", "PGDATABASE", "PGOPTIONS", "PGSSLMODE", "PGPASSWORD"])
def test_ambient_libpq_settings_are_rejected(field):
    with pytest.raises(local.LocalMaintenanceError):
        local.local_settings({**settings(), field: "private-sentinel"})


def test_safe_settings_pin_endpoint_and_ignore_application_defaults():
    result = local.local_settings({**settings(), "DATABASE_URL": "remote-secret-sentinel",
                                   "SECRET_KEY": "production-secret-sentinel", "APP_ENV": "production"})
    url = result["SQLALCHEMY_DATABASE_URI"]
    assert url.host == "127.0.0.1" and url.port == 5432
    assert url.database == "teamattendance_test_offline" and url.username == "teamattendance_test_role_offline"
    assert url.password == "offline-secret-sentinel"
    assert url.query == {"sslmode": "disable"}
    assert result["SQLALCHEMY_ENGINE_OPTIONS"]["connect_args"]["hostaddr"] == "127.0.0.1"
    assert result["SECRET_KEY"] != "production-secret-sentinel"
    assert "TESTING" not in result


def test_factory_missing_settings_never_reads_default_configuration():
    with pytest.raises(local.LocalMaintenanceError):
        create_app(local_maintenance=True)


def test_factory_uses_only_explicit_local_settings_without_connecting(monkeypatch):
    configure(monkeypatch)
    app = create_app(local_maintenance=True)
    assert app.config["ATTENDANCE_MAINTENANCE_LOCAL"] is True
    with app.app_context():
        assert db.engine.url == local.local_settings()["SQLALCHEMY_DATABASE_URI"]
        assert event.contains(db.engine, "do_connect", local.check_connection_parameters)


def test_real_dialect_parameters_pass_preconnect_guard_without_calling_driver(monkeypatch):
    configure(monkeypatch)
    app = create_app(local_maintenance=True)
    with app.app_context():
        engine = db.engine
        args, params = engine.dialect.create_connect_args(engine.url)
        params.update(app.config["SQLALCHEMY_ENGINE_OPTIONS"]["connect_args"])
        local.check_connection_parameters(engine.dialect, None, args, params)


def test_factory_rejects_mixed_test_and_local_modes(monkeypatch):
    configure(monkeypatch)
    with pytest.raises(local.LocalMaintenanceError):
        create_app({"TESTING": True}, local_maintenance=True)


@pytest.mark.parametrize("field,value", [
    ("host", "remote.invalid"), ("hostaddr", "192.0.2.1"), ("port", 5433),
    ("dbname", "postgres"), ("user", "postgres"), ("password", "other-secret-sentinel"),
    ("sslmode", "require"), ("service", "other"),
])
def test_pre_driver_guard_rejects_any_target_override(monkeypatch, field, value):
    configure(monkeypatch)
    params = {**connection_parameters(), field: value}
    with pytest.raises(local.LocalMaintenanceError) as caught:
        local.check_connection_parameters(None, None, [], params)
    assert str(caught.value) == local.ERROR


def test_pre_driver_guard_accepts_only_fixed_local_parameters(monkeypatch):
    configure(monkeypatch)
    local.check_connection_parameters(None, None, [], connection_parameters())
    with pytest.raises(local.LocalMaintenanceError):
        local.check_connection_parameters(None, None, ["raw-connection-string-sentinel"], connection_parameters())


def test_default_app_cannot_dispatch_maintenance_even_with_local_environment(monkeypatch):
    configure(monkeypatch)
    app = create_app({"TESTING": True, "SECRET_KEY": "offline-key", "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    work = Mock(side_effect=AssertionError("Real maintenance must not execute"))
    monkeypatch.setattr(services, "maintenance", work)
    with app.app_context(), pytest.raises(local.LocalMaintenanceError):
        local.run_local_maintenance()
    work.assert_not_called()


@pytest.fixture
def guarded_app(monkeypatch):
    configure(monkeypatch)
    app = create_app(local_maintenance=True)
    connection = object()
    monkeypatch.setattr(db.session, "connection", lambda: connection)
    monkeypatch.setattr(db.session, "rollback", Mock())
    inventory = {"relations": [("team_attendance", table.name, "r", "") for table in db.metadata.tables.values()]
                 + [("team_attendance", "alembic_version", "r", "")]}
    return app, connection, inventory


@pytest.mark.parametrize("error", [RuntimeError("private-marker-sentinel"),
    OperationalError("private-sql-sentinel", {}, Exception("private-driver-sentinel"))])
def test_verification_failure_prevents_service_and_suppresses_details(monkeypatch, guarded_app, error):
    app, _, _ = guarded_app
    verify = Mock(side_effect=error)
    work = Mock()
    monkeypatch.setattr(local, "verify_disposable", verify)
    monkeypatch.setattr(services, "maintenance", work)
    with app.app_context(), pytest.raises(local.LocalMaintenanceError) as caught:
        local.run_local_maintenance()
    assert str(caught.value) == local.ERROR
    assert "private-" not in str(caught.value)
    work.assert_not_called()
    db.session.rollback.assert_called_once()


def test_missing_schema_tables_block_maintenance(monkeypatch, guarded_app):
    app, _, _ = guarded_app
    monkeypatch.setattr(local, "verify_disposable", Mock(return_value={"relations": []}))
    work = Mock()
    monkeypatch.setattr(services, "maintenance", work)
    with app.app_context(), pytest.raises(local.LocalMaintenanceError):
        local.run_local_maintenance()
    work.assert_not_called()


def test_environment_target_change_blocks_before_read_only_verification(monkeypatch, guarded_app):
    app, _, _ = guarded_app
    monkeypatch.setenv(local.PREFIX + "DATABASE", "teamattendance_test_other")
    monkeypatch.setenv(local.PREFIX + "APPROVED_DATABASE", "teamattendance_test_other")
    verify = Mock()
    monkeypatch.setattr(local, "verify_disposable", verify)
    with app.app_context(), pytest.raises(local.LocalMaintenanceError):
        local.verify_local_target()
    verify.assert_not_called()


@pytest.mark.parametrize("day", [None, date(2026, 11, 2)])
def test_mock_dispatch_verifies_same_session_before_any_work(monkeypatch, guarded_app, day):
    app, connection, inventory = guarded_app
    sequence = []
    expected = local.local_settings()["SQLALCHEMY_DATABASE_URI"]

    def verify(actual_connection, actual_url):
        assert actual_connection is connection and actual_url == expected
        sequence.append("verified")
        return inventory

    def simulated_work(dates, now):
        assert sequence == ["verified"]
        sequence.append("mock_only")
        assert dates == ([day] if day else [date(2026, 11, 1), date(2026, 11, 2)])
        return {"automatic_checkouts": 0, "needs_review": 0}

    monkeypatch.setattr(local, "verify_disposable", verify)
    monkeypatch.setattr(services, "maintenance", simulated_work)
    monkeypatch.setattr(rules, "now_utc", lambda: datetime(2026, 11, 2, 8, tzinfo=timezone.utc))
    with app.app_context():
        assert local.run_local_maintenance(day) == {"automatic_checkouts": 0, "needs_review": 0}
    assert sequence == ["verified", "mock_only"]
