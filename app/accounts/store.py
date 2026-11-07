"""Existing schema persistence; all account mutations serialize on the leader."""
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from app.auth.store import lock_user, commit
from app.extensions import db
from app.models import RoleChangeRequest, User

MANAGEABLE_STATUSES = ("invited", "active", "disabled")


def list_employees(page, query):
    statement = select(User).where(User.role == "employee", User.status.in_(MANAGEABLE_STATUSES))
    if query:
        statement = statement.where(or_(
            func.lower(User.display_name).contains(query.lower(), autoescape=True),
            User.email_normalized.contains(query.lower(), autoescape=True),
        ))
    count = db.session.scalar(select(func.count()).select_from(statement.subquery()))
    users = db.session.scalars(statement.order_by(User.display_name, User.id)
                               .offset((page - 1) * 20).limit(20)).all()
    return users, count


def email_exists(email, excluding=None):
    statement = select(User.id).where(User.email_normalized == email)
    if excluding is not None:
        statement = statement.where(User.id != excluding)
    return db.session.scalar(statement.limit(1)) is not None


def lock_leader():
    return db.session.execute(select(User).where(User.role == "team_leader", User.status == "active")
                              .with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()


def get_leader():
    return db.session.execute(select(User).where(User.role == "team_leader", User.status == "active")).scalar_one_or_none()


def pending_for(user_id):
    return db.session.scalar(select(RoleChangeRequest.id).where(
        RoleChangeRequest.target_user_id == user_id, RoleChangeRequest.status == "pending").limit(1)) is not None


def lock_request(request_id):
    return db.session.execute(select(RoleChangeRequest).where(RoleChangeRequest.id == request_id)
                              .with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()


def pending_requests():
    return db.session.scalars(select(RoleChangeRequest).where(RoleChangeRequest.status == "pending")
                              .options(selectinload(RoleChangeRequest.target_user),
                                       selectinload(RoleChangeRequest.requested_by))
                              .order_by(RoleChangeRequest.created_at, RoleChangeRequest.id)).all()


def candidates():
    return db.session.scalars(select(User).where(User.role == "employee", User.status == "active")
                              .order_by(User.display_name, User.id)).all()


def add(entity):
    db.session.add(entity)


def flush():
    db.session.flush()


def rollback():
    db.session.rollback()
