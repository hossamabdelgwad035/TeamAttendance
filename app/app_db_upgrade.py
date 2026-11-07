"""Explicit application-only upgrade using the existing migration revisions."""
from pathlib import Path
import re

import click
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from flask import current_app
from flask.cli import with_appcontext

from app.database import SCHEMA
from app.extensions import db

HEAD = "0002_defer_leave_request_fk"
BASE = "0001_foundation"


def check_target(database, host, allow_remote):
    if not database or database.startswith("teamattendance_test_"):
        raise click.ClickException("رُفض الهدف: يلزم اسم قاعدة تطبيق وليست قاعدة تحقق معزولة.")
    remote = host not in {"127.0.0.1", "::1", "localhost"}
    if remote and not allow_remote:
        raise click.ClickException("الاتصال غير محلي؛ يلزم اعتماد صريح باستخدام --allow-remote.")
    return remote


def decide_upgrade(schema_exists, objects, versions, expected_tables):
    if not schema_exists and not objects and versions is None:
        return "upgrade"
    if (not schema_exists or objects != set(expected_tables) | {"alembic_version"}
            or versions is None or len(versions) != 1):
        raise click.ClickException("حالة مخطط التطبيق أو سجل الترحيلات غير متسقة؛ توقف دون تغيير.")
    if versions[0] == HEAD:
        return "current"
    if versions[0] == BASE:
        return "upgrade"
    raise click.ClickException("نسخة الترحيل غير معروفة لهذا الأمر؛ توقف دون تغيير.")


def inspect_state(connection):
    expected = {table.name for table in db.metadata.tables.values() if table.schema == SCHEMA}
    exists = connection.scalar(sa.text("SELECT to_regnamespace('team_attendance') IS NOT NULL"))
    objects = set(connection.scalars(sa.text(
        "SELECT c.relname FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'team_attendance' AND c.relkind IN ('r','p','v','m','f','S')"
    )))
    # Detect application tables accidentally created in public without touching them.
    public_tables = set(connection.scalars(sa.text(
        "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
    )))
    if public_tables & expected:
        raise click.ClickException("توجد أسماء جداول تطبيق في public؛ يلزم مراجعة المخطط قبل الترقية.")
    versions = None
    if "alembic_version" in objects:
        versions = list(connection.scalars(sa.text("SELECT version_num FROM team_attendance.alembic_version")))
    return decide_upgrade(exists, objects, versions, expected)


@click.command("app-db-upgrade")
@click.option("--allow-remote", is_flag=True, help="Explicitly authorize a remote application database.")
@with_appcontext
def app_db_upgrade(allow_remote):
    """Upgrade only the explicitly confirmed application database to the reviewed head."""
    stage = "target_confirmation"
    try:
        engine = db.engine
        url = engine.url
        remote = check_target(url.database, url.host, allow_remote)
        if engine.dialect.name != "postgresql":
            raise click.ClickException("هذا الأمر مخصص لـ PostgreSQL فقط.")
        click.echo(f"اسم قاعدة البيانات: {url.database}")
        click.echo(f"المضيف: {url.host or 'غير محدد في الإعداد'}")
        click.echo(f"المنفذ: {url.port if url.port is not None else 'غير محدد في الإعداد'}")
        if url.port == 6543:
            click.echo("تحذير: المنفذ 6543 قد يكون transaction pooler؛ استخدم اتصالًا مباشرًا أو session للترحيلات.", err=True)
        if remote:
            if click.prompt("اكتب اسم قاعدة البيانات كاملًا لتأكيد الترقية") != url.database:
                raise click.ClickException("لم يتطابق التأكيد؛ أُلغي التنفيذ.")
        else:
            click.confirm("هل تؤكد ترقية قاعدة التطبيق هذه؟", abort=True)
        stage = "connection_and_state_check"
        with engine.begin() as connection:
            actual = connection.scalar(sa.text("SELECT current_database()"))
            if actual != url.database or actual.startswith("teamattendance_test_"):
                raise click.ClickException("لم تتطابق هوية قاعدة التطبيق؛ توقف دون تغيير.")
            decision = inspect_state(connection)
            if decision == "current":
                click.echo("قاعدة التطبيق محدثة بالفعل (already up to date).")
                return
            root = Path(__file__).resolve().parents[1]
            config = Config()
            config.set_main_option("script_location", str(root / "migrations" / "application").replace("%", "%%"))
            config.set_main_option("version_locations", str(root / "migrations" / "versions").replace("%", "%%"))
            config.attributes["application_upgrade_connection"] = connection
            stage = "migration_upgrade"
            command.upgrade(config, "head")
            stage = "transaction_commit"
        click.echo(f"اكتملت ترقية قاعدة التطبيق إلى {HEAD}.")
    except (click.ClickException, click.Abort):
        raise
    except Exception as exc:
        original = getattr(exc, "orig", None)
        state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        safe_state = state if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else None
        current_app.logger.error("app_db_upgrade_failed stage=%s exception_class=%s sqlstate=%s",
                                 stage, type(exc).__name__, safe_state, exc_info=False, stack_info=False)
        raise click.ClickException("تعذرت ترقية قاعدة التطبيق؛ أُلغيت المعاملة بقدر ما تسمح به قاعدة البيانات. راجع التشخيص الآمن.") from None
