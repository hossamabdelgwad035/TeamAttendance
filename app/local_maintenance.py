"""Explicit local-only maintenance entry point; never loads dotenv or default settings."""
import os
import re
import secrets

import click
from flask import current_app
from sqlalchemy import event
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from .extensions import db
from .local_postgres import validate_test_url, verify_disposable

PREFIX = "TEAMATTENDANCE_MAINTENANCE_LOCAL_"
FIELDS = {PREFIX + name for name in ("DATABASE", "ROLE", "PASSWORD", "APPROVED_DATABASE")}
ERROR = "تعذر إكمال الصيانة المحلية: يلزم هدف محلي معزول وموافق عليه صراحة واجتياز فحوص الأمان؛ توقف التنفيذ."


class LocalMaintenanceError(RuntimeError):
    """A fixed, non-sensitive failure message only."""


def local_settings(environ=None):
    """Build a URL from separate process-only fields, never a default connection URL."""
    env = os.environ if environ is None else environ
    database = env.get(PREFIX + "DATABASE", "")
    role = env.get(PREFIX + "ROLE", "")
    password = env.get(PREFIX + "PASSWORD", "")
    approved = env.get(PREFIX + "APPROVED_DATABASE", "")
    if (not isinstance(database, str) or not isinstance(role, str)
            or not re.fullmatch(r"teamattendance_test_[a-z0-9_]{1,43}", database)
            or not re.fullmatch(r"teamattendance_test_role_[a-z0-9_]{1,38}", role)
            or not isinstance(password, str) or not password.strip() or approved != database
            or any(key.startswith(PREFIX) and key not in FIELDS for key in env)
            or any(key.startswith("PG") and value for key, value in env.items())):
        raise LocalMaintenanceError(ERROR)
    url = URL.create("postgresql+psycopg2", username=role, password=password,
                     host="127.0.0.1", port=5432, database=database,
                     query={"sslmode": "disable"})
    validate_test_url(url)
    return {
        "SECRET_KEY": secrets.token_hex(32), "DEBUG": False,
        "SQLALCHEMY_DATABASE_URI": url,
        "SQLALCHEMY_ENGINE_OPTIONS": {"pool_pre_ping": False, "connect_args": {
            "hostaddr": "127.0.0.1", "connect_timeout": 10,
            "options": "-c search_path=team_attendance,pg_catalog"}},
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "SESSION_COOKIE_HTTPONLY": True, "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": True,
        "ATTENDANCE_MAINTENANCE_LOCAL": True,
    }


def check_connection_parameters(dialect, connection_record, cargs, cparams):
    """Fail before calling the driver if the fixed local endpoint is overridden."""
    expected = local_settings()["SQLALCHEMY_DATABASE_URI"]
    if (cargs or cparams.get("host") != "127.0.0.1" or cparams.get("hostaddr") != "127.0.0.1"
            or cparams.get("port") != 5432 or cparams.get("dbname") != expected.database
            or cparams.get("user") != expected.username or cparams.get("password") != expected.password
            or cparams.get("sslmode") != "disable" or cparams.get("service")):
        raise LocalMaintenanceError(ERROR)


def bind_local_guard(app):
    """Register the pre-connect check without opening any connection."""
    with app.app_context():
        event.listen(db.engine, "do_connect", check_connection_parameters)


def verify_local_target():
    """Verify static approval, engine target, then the existing live isolation guards."""
    if current_app.config.get("ATTENDANCE_MAINTENANCE_LOCAL") is not True:
        raise LocalMaintenanceError(ERROR)
    expected = local_settings()["SQLALCHEMY_DATABASE_URI"]
    if db.engine.url != expected or current_app.config.get("SQLALCHEMY_DATABASE_URI") != expected:
        raise LocalMaintenanceError(ERROR)
    try:
        # The service reuses this same session/transaction. No writes precede verification.
        inventory = verify_disposable(db.session.connection(), expected)
        tables = {name for _, name, kind, _ in inventory["relations"] if kind == "r"}
        if tables != {table.name for table in db.metadata.tables.values()} | {"alembic_version"}:
            raise LocalMaintenanceError(ERROR)
    except (RuntimeError, SQLAlchemyError):
        raise LocalMaintenanceError(ERROR) from None


def run_local_maintenance(day=None):
    """Shared guarded dispatch; no default or production maintenance mode."""
    from .attendance import rules, services
    from datetime import timedelta

    try:
        verify_local_target()
        now = rules.now_utc()
        today = rules.work_date(now)
        dates = [day] if day is not None else [today - timedelta(days=1), today]
        return services.maintenance(dates, now)
    except (LocalMaintenanceError, rules.AttendanceError, SQLAlchemyError):
        try:
            db.session.rollback()
        except SQLAlchemyError:
            pass
        raise LocalMaintenanceError(ERROR) from None


@click.command()
@click.option("--date", "day", type=click.DateTime(formats=["%Y-%m-%d"]), default=None)
def main(day):
    """Run only against an explicitly approved, existing disposable local database."""
    from . import create_app

    try:
        app = create_app(local_maintenance=True)
        with app.app_context():
            counts = run_local_maintenance(day.date() if day else None)
    except (LocalMaintenanceError, SQLAlchemyError):
        raise click.ClickException(ERROR) from None
    click.echo(f"automatic_checkouts={counts['automatic_checkouts']}; needs_review={counts['needs_review']}")


if __name__ == "__main__":
    # Use one canonical module/class identity when invoked with python -m.
    from app.local_maintenance import main as entry_point
    entry_point()
