"""Explicit application maintenance; the disposable-local command stays separate."""
from datetime import timedelta
import re
import sys

import click
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy import text

from .app_db_upgrade import check_target, inspect_state
from .attendance import rules, services
from .extensions import db


@click.command("attendance-maintenance-prod")
@click.option("--yes", is_flag=True, help="Confirm this application target for unattended scheduling.")
@with_appcontext
def attendance_maintenance_prod(yes):
    """Run once on the configured application database, never a validation database."""
    stage = "target_confirmation"
    try:
        engine = db.engine
        url = engine.url
        check_target(url.database, url.host, allow_remote=True)
        if engine.dialect.name != "postgresql":
            raise click.ClickException("هذا الأمر مخصص لقاعدة تطبيق PostgreSQL فقط.")
        click.echo(f"اسم قاعدة البيانات: {url.database}")
        click.echo(f"المضيف: {url.host or 'غير محدد في الإعداد'}")
        click.echo(f"المنفذ: {url.port if url.port is not None else 'غير محدد في الإعداد'}")
        if not yes:
            if not sys.stdin.isatty():
                raise click.ClickException("التشغيل غير التفاعلي يتطلب --yes بعد اعتماد قاعدة التطبيق.")
            click.confirm("هل تؤكد تشغيل صيانة الحضور على قاعدة التطبيق هذه؟", abort=True)
        stage = "readonly_migration_check"
        with engine.connect() as connection:
            with connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                actual = connection.scalar(text("SELECT current_database()"))
                if actual != url.database or actual.startswith("teamattendance_test_"):
                    raise click.ClickException("لم تتطابق هوية قاعدة التطبيق؛ توقف التنفيذ.")
                if inspect_state(connection) != "current":
                    raise click.ClickException("قاعدة التطبيق ليست عند الترحيل المطلوب؛ شغّل الترقية يدويًا أولًا.")
        stage = "attendance_maintenance"
        now = rules.now_utc()
        today = rules.work_date(now)
        # The existing leader-row lock serializes overlapping maintenance transactions.
        counts = services.maintenance([today - timedelta(days=1), today], now)
        current_app.logger.info("attendance_maintenance_prod_completed automatic_checkouts=%s needs_review=%s",
                                counts["automatic_checkouts"], counts["needs_review"])
        click.echo(f"automatic_checkouts={counts['automatic_checkouts']}; needs_review={counts['needs_review']}")
    except click.ClickException as exc:
        current_app.logger.warning("attendance_maintenance_prod_refused stage=%s exception_class=%s sqlstate=None",
                                   stage, type(exc).__name__, exc_info=False, stack_info=False)
        raise
    except click.Abort:
        raise
    except Exception as exc:
        original = getattr(exc, "orig", None)
        state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        safe_state = state if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else None
        current_app.logger.error("attendance_maintenance_prod_failed stage=%s exception_class=%s sqlstate=%s",
                                 stage, type(exc).__name__, safe_state, exc_info=False, stack_info=False)
        try:
            db.session.rollback()
        except Exception as cleanup:
            current_app.logger.error("attendance_maintenance_prod_rollback_failed exception_class=%s",
                                     type(cleanup).__name__, exc_info=False, stack_info=False)
        raise click.ClickException("تعذرت صيانة الحضور؛ راجع التشخيص الآمن دون عرض تفاصيل الاتصال.") from None
