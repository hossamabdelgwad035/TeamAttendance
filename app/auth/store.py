"""Persistence through existing models only; no configuration or schema changes."""
import ipaddress
import uuid

from flask import request
from sqlalchemy import select

from app.extensions import db
from app.models import LoginHistory, User


def get_user(user_id):
    try:
        key = uuid.UUID(str(user_id))
    except (ValueError, TypeError, AttributeError):
        return None
    return db.session.get(User, key)


def find_user(email):
    return db.session.execute(select(User).where(User.email_normalized == email)).scalar_one_or_none()


def lock_user(user_id):
    return db.session.execute(select(User).where(User.id == user_id).with_for_update()
                              .execution_options(populate_existing=True)).scalar_one_or_none()


def record_login(user, success, *, event_type="login", failure_code=None):
    try:
        address = str(ipaddress.ip_address(request.remote_addr))
    except (ValueError, TypeError):
        address = None
    # Do not trust forwarded IP headers without an explicitly configured proxy.
    db.session.add(LoginHistory(
        user_id=user.id if user else None, success=success, event_type=event_type,
        failure_code=failure_code, ip_address=address,
        device_browser=(request.user_agent.string or "")[:512], request_id=uuid.uuid4(),
        # Existing server defaults share PostgreSQL's clock and interval rules.
    ))


def commit():
    db.session.commit()
