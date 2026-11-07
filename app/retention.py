"""Explicit, guarded expiration dispatch. This module never loads dotenv."""
import click
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.local_maintenance import verify_local_target, LocalMaintenanceError
from app.attendance.rules import now_utc
from app.leave import store as leaves
from app.documents import services as documents
from app.notifications import store as notifications
from app.accounts.services import audit


def run_retention():
    # Reuse the established explicit-local target and full inventory checks before writes.
    verify_local_target()
    if leaves.lock_leader() is None:
        raise LocalMaintenanceError("تعذر التحقق من صلاحية هدف الاحتفاظ.")
    now = now_utc()
    counts = documents.expire(now)
    count = notifications.purge(now)
    counts["notifications_deleted"] = count
    if count:
        audit(None,"notifications_retention_deleted",None,None,{"count":count},"انتهاء احتفاظ 30 يومًا","notifications")
    db.session.commit()
    return counts


@click.command()
@click.option("--confirm-retention",is_flag=True,required=True,help="Confirm expired private-file and notification deletion only.")
def main(confirm_retention):
    from app import create_app
    try:
        app = create_app(local_maintenance=True)
        with app.app_context():
            try:
                counts = run_retention()
            except Exception:
                db.session.rollback()
                raise
    except (LocalMaintenanceError,SQLAlchemyError,OSError):
        raise click.ClickException("تعذر إكمال الاحتفاظ؛ راجع سجل التشغيل الآمن دون عرض تفاصيل الاتصال.") from None
    click.echo("; ".join(f"{key}={value}" for key,value in counts.items()))


if __name__ == "__main__":
    from app.retention import main as entry_point
    entry_point()
