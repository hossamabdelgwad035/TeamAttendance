"""One-time, interactive initialization using existing models and audit records."""
import re
import uuid

import click
import sqlalchemy as sa
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.datastructures import MultiDict

from app.accounts.forms import CreateForm
from app.accounts.services import audit, snapshot
from app.extensions import db
from app.models import LeaveType, User


def prompt_account(label, role):
    name = click.prompt(f"اسم {label}").strip()
    email = click.prompt(f"البريد الإلكتروني لـ{label}").strip().lower()
    password = click.prompt(
        f"كلمة مرور {label} (من 12 إلى 128 حرفًا)",
        hide_input=True, confirmation_prompt="أعد إدخال كلمة المرور",
    )
    form = CreateForm(formdata=MultiDict({
        "display_name": name, "email": email, "password": password,
        "password_confirmation": password, "reason": "التهيئة الأولى", "confirm": "y",
    }), meta={"csrf": False})
    if not form.validate():
        # Existing validators return fixed messages, never submitted values.
        raise click.ClickException("؛ ".join(message for errors in form.errors.values() for message in errors))
    user = User(id=uuid.uuid4(), display_name=form.display_name.data,
                email_normalized=form.email.data, role=role, status="active",
                session_version=1, must_change_password=True)
    user.set_password(password)
    return user


@click.command("initial-setup")
@with_appcontext
def initial_setup():
    """Create the first leader/director and four explicitly configured leave types."""
    stage = "connection_table_lock"
    try:
        if db.engine.dialect.name != "postgresql":
            raise click.ClickException("التهيئة مخصصة لقاعدة PostgreSQL المهيأة مسبقًا بالترحيلات المعتمدة.")
        with db.session.begin():
            # Serialize setup and block concurrent account/type inserts until commit.
            db.session.execute(sa.text(
                "LOCK TABLE team_attendance.users, team_attendance.leave_types "
                "IN SHARE ROW EXCLUSIVE MODE"
            ))
            stage = "existing_data_check"
            if (db.session.scalar(sa.select(User.id).limit(1)) is not None
                    or db.session.scalar(sa.select(LeaveType.id).limit(1)) is not None):
                raise click.ClickException(
                    "توجد حسابات أو أنواع إجازات بالفعل؛ التهيئة الأولى غير متاحة. لم تُغيّر البيانات الموجودة."
                )
            click.echo("تهيئة أولى فقط: سيتم إنشاء قائد ومدير وأربعة أنواع إجازات دون أرصدة أو استحقاقات.")
            target = sa.engine.make_url(current_app.config["SQLALCHEMY_DATABASE_URI"])
            click.echo(f"اسم قاعدة البيانات: {target.database or 'غير محدد'}")
            click.echo(f"المضيف: {target.host or 'غير محدد في الإعداد'}")
            click.echo(f"المنفذ: {target.port if target.port is not None else 'غير محدد في الإعداد'}")
            click.confirm("هل تؤكد أن هذه هي قاعدة التطبيق المقصودة للتهيئة؟", abort=True)
            leader = prompt_account("قائد الفريق", "team_leader")
            director = prompt_account("المدير", "director")
            if leader.email_normalized == director.email_normalized:
                raise click.ClickException("يلزم بريد إلكتروني مختلف لكل حساب.")
            stage = "account_insertion"
            db.session.add_all([leader, director])
            db.session.flush()
            stage = "leave_type_audit_insertion"
            reason = "التهيئة الأولى بواسطة مشغّل الأمر المحلي؛ لا يوجد مستخدم مصادق عليه."
            for user in (leader, director):
                audit(None, "initial_account_created", user.id, None, snapshot(user), reason)
            for code, name in (("annual", "سنوية"), ("sick", "مرضية"),
                               ("casual", "عارضة"), ("unpaid", "بدون أجر")):
                deducts = click.confirm(f"إجازة {name}: هل تخصم من رصيد الأيام؟", default=None)
                medical = click.confirm(f"إجازة {name}: هل تتطلب شهادة طبية؟", default=None)
                leave_type = LeaveType(
                    id=uuid.uuid4(), code=code, name=name, deducts_balance=deducts,
                    is_annual=code == "annual", is_sick=code == "sick",
                    requires_medical_document=medical, is_active=True, created_by_id=leader.id,
                )
                db.session.add(leave_type)
                db.session.flush()
                audit(None, "initial_leave_type_created", leave_type.id, None,
                      {"code": code, "name": name, "deducts_balance": deducts,
                       "requires_medical_document": medical, "is_annual": code == "annual",
                       "is_sick": code == "sick", "is_active": True,
                       "created_by_id": str(leader.id)}, reason, "leave_types")
            click.confirm("هل تؤكد حفظ الحسابين وإعدادات أنواع الإجازات معًا؟", abort=True)
            stage = "transaction_commit"
    except SQLAlchemyError as exc:
        original = getattr(exc, "orig", None)
        diag = getattr(original, "diag", None)
        state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        # Only fixed-format codes and known application metadata names are eligible.
        # Never pass the exception object, message, SQL, or parameters to the logger.
        safe_state = state if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) else None
        schema = getattr(diag, "schema_name", None)
        table = getattr(diag, "table_name", None)
        constraint = getattr(diag, "constraint_name", None)
        known_tables = {item.name: item for item in db.metadata.tables.values()
                        if item.schema == "team_attendance"}
        safe_schema = schema if schema == "team_attendance" else None
        safe_table = table if safe_schema and isinstance(table, str) and table in known_tables else None
        known_constraints = ({item.name for item in known_tables[safe_table].constraints}
                             | {item.name for item in known_tables[safe_table].indexes}) if safe_table else set()
        safe_constraint = constraint if isinstance(constraint, str) and constraint in known_constraints else None
        exception_class = next((cls.__name__ for cls in type(exc).__mro__
                                if cls.__module__.startswith("sqlalchemy.")
                                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", cls.__name__)),
                               "SQLAlchemyError")
        current_app.logger.error(
            "initial_setup_failed stage=%s exception_class=%s sqlstate=%s schema=%s table=%s constraint=%s",
            stage, exception_class, safe_state, safe_schema, safe_table, safe_constraint,
            exc_info=False, stack_info=False,
        )
        raise click.ClickException("تعذرت التهيئة؛ أُلغيت المعاملة. تحقق من الترحيلات والصلاحيات دون عرض تفاصيل الاتصال.") from None
    click.echo("اكتملت التهيئة. يلزم تغيير كلمة المرور عند أول دخول لكلا الحسابين. لم تُنشأ أرصدة أو سنوات إجازات.")
