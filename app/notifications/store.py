"""Persisted inbox, scoped by recipient and current record permissions."""
from sqlalchemy import select, func, delete
from app.extensions import db
from app.models import Notification, LeaveRequest
from app.accounts.store import add, commit, rollback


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
