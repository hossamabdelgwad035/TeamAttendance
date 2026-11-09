"""Persisted inbox, scoped by recipient and current record permissions."""
from sqlalchemy import select, func, delete
from app.extensions import db
from app.models import Notification, LeaveRequest, User
from app.accounts.store import add, commit, rollback


def active_directors():
    return db.session.scalars(select(User).where(User.role == "director", User.status == "active")
                              .order_by(User.id)).all()


def pending_decision_ids(user, items):
    """One bounded read for actionable leave-submission links, never per notice."""
    role = {"team_leader": "employee", "director": "team_leader"}.get(user.role)
    ids = [item.entity_id for item in items if item.notification_type == "leave_submitted"]
    if not role or not ids:
        return set()
    return set(db.session.scalars(select(LeaveRequest.id).join(User, User.id == LeaveRequest.requester_id)
        .where(LeaveRequest.id.in_(ids), LeaveRequest.status == "pending", User.role == role,
               LeaveRequest.requester_id != user.id)).all())


def query(user,now):
    statement = select(Notification).join(LeaveRequest,Notification.entity_id == LeaveRequest.id).where(
        Notification.recipient_id == user.id, Notification.expires_at > now,
        Notification.entity_type == "leave_requests")
    if user.role == "employee": statement = statement.where(LeaveRequest.requester_id == user.id)
    return statement


def inbox(user,now,page):
    statement = query(user,now)
    return db.session.scalars(statement.order_by(Notification.created_at.desc(),Notification.id)
        .offset((page-1)*20).limit(20)).all()


def unread(user,now):
    return db.session.scalar(select(func.count()).select_from(query(user,now).where(Notification.read_at.is_(None)).subquery()))


def get(user,key,now):
    return db.session.scalar(query(user,now).where(Notification.id == key).with_for_update(of=Notification)
        .execution_options(populate_existing=True))


def purge(now):
    return db.session.execute(delete(Notification).where(Notification.expires_at <= now)).rowcount


def cancellation_links(items):
    """Resolve existing event keys against actual cancellations, without new payloads."""
    from app.models import LeaveCancellationRequest
    notices = [item for item in items if item.notification_type == "leave_cancellation_requested"]
    if not notices:
        return {}
    rows = db.session.scalars(select(LeaveCancellationRequest).where(
        LeaveCancellationRequest.leave_request_id.in_([item.entity_id for item in notices]))).all()
    keys = {(row.leave_request_id, "leave_cancellation_requested:" + str(row.id)): row.id for row in rows}
    return {item.id: keys[(item.entity_id, item.event_key)] for item in notices
            if (item.entity_id, item.event_key) in keys}
