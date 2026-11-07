"""Explicit, interactive password recovery for an existing active application user."""
from datetime import datetime, timezone
import re

import click
import sqlalchemy as sa
from flask import current_app
from flask.cli import with_appcontext
from wtforms import Form, PasswordField, TextAreaField

from app.accounts.forms import ConfirmForm, CreateForm
from app.accounts.services import audit
from app.app_db_upgrade import check_target
from app.extensions import db
from app.models import User


class ResetInput(Form):
    # Reuse the existing field validators without constructing a request/CSRF form.
    password = PasswordField(validators=CreateForm.password.kwargs["validators"])
    reason = TextAreaField(validators=ConfirmForm.reason.kwargs["validators"])


def normalize_email(value):
    return value.strip().lower()


def require_active_user(user):
    if user is None:
        raise click.ClickException("الحساب غير موجود؛ لم تُغيّر أي بيانات.")
    if user.status != "active":
        raise click.ClickException("الحساب غير نشط؛ لا يمكن إعادة تعيين كلمة مروره بهذا الأمر.")


@click.command("reset-user-password")
@with_appcontext
def reset_user_password():
    """Reset one active user's password; no password command-line options exist."""
    stage = "target_confirmation"
    try:
        engine = db.engine
        url = engine.url
        remote = check_target(url.database, url.host, allow_remote=True)
        click.echo(f"اسم قاعدة البيانات: {url.database}")
        click.echo(f"المضيف: {url.host or 'غير محدد في الإعداد'}")
        click.echo(f"المنفذ: {url.port if url.port is not None else 'غير محدد في الإعداد'}")
        if remote:
            if click.prompt("اكتب اسم قاعدة البيانات كاملًا لتأكيد إعادة تعيين كلمة المرور") != url.database:
                raise click.ClickException("لم يتطابق التأكيد؛ أُلغي التنفيذ.")
        else:
            click.confirm("هل تؤكد إعادة تعيين كلمة مرور على قاعدة التطبيق هذه؟", default=False, abort=True)
        stage = "input_validation"
        email = normalize_email(click.prompt("البريد الإلكتروني للحساب"))
        if not email:
            raise click.ClickException("البريد الإلكتروني مطلوب.")
        reason = click.prompt("سبب إعادة تعيين كلمة المرور").strip()
        click.echo("اكتب كلمة المرور ولوحة المفاتيح باللغة الإنجليزية؛ لا تستخدم اللصق.")
        password = click.prompt("كلمة المرور الجديدة (12 إلى 128 حرفًا)", hide_input=True,
                                confirmation_prompt="أعد كتابة كلمة المرور الجديدة")
        form = ResetInput(data={"password": password, "reason": reason})
        if not form.validate():
            raise click.ClickException("؛ ".join(message for errors in form.errors.values() for message in errors))
        stage = "connection_and_user_lock"
        with db.session.begin():
            user = db.session.scalar(sa.select(User).where(User.email_normalized == email)
                                     .with_for_update().execution_options(populate_existing=True))
            require_active_user(user)
            stage = "password_and_audit_update"
            old = {"session_version": user.session_version,
                   "must_change_password": user.must_change_password,
                   "password_changed_at": user.password_changed_at.isoformat() if user.password_changed_at else None}
            user.set_password(password)
            user.must_change_password = True
            user.session_version += 1
            user.password_changed_at = datetime.now(timezone.utc)
            user.updated_at = user.password_changed_at
            audit(None, "account_password_reset", user.id, old,
                  {"session_version": user.session_version, "must_change_password": True,
                   "password_changed_at": user.password_changed_at.isoformat()},
                  "إعادة تعيين بواسطة مشغّل الأمر المحلي دون جلسة مستخدم: " + reason)
            db.session.flush()
            stage = "transaction_commit"
        click.echo("أُعيد تعيين كلمة المرور وأُبطلت الجلسات السابقة؛ يلزم تغييرها عند تسجيل الدخول القادم.")
    except Exception as exc:
        original = getattr(exc, "orig", None)
        state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        safe_state = state if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else None
        current_app.logger.error("reset_user_password_failed stage=%s exception_class=%s sqlstate=%s",
                                 stage, type(exc).__name__, safe_state, exc_info=False, stack_info=False)
        if isinstance(exc, (click.ClickException, click.Abort)):
            raise
        raise click.ClickException("تعذرت إعادة تعيين كلمة المرور؛ أُلغيت المعاملة. راجع التشخيص الآمن.") from None
