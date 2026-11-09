"""Transactional leave notifications; no email, reminders or external broker."""
from flask_babel import gettext as _, lazy_gettext as _l
from datetime import timedelta
import uuid
from app.models import Notification
from app.leave import store as leaves
from . import store


def emit(recipient,item,kind,now,event_key=None):
    store.add(Notification(id=uuid.uuid4(),recipient_id=recipient.id,event_key=f"{kind}:{event_key or item.id}",
        notification_type=kind,entity_type="leave_requests",entity_id=item.id,
        safe_payload={"status":item.status},created_at=now,expires_at=now+timedelta(days=30),delivery_attempts=0))


def new_request(item,actor,now):
    if actor.role == "employee":
        from app.leave.services import LeaveError
        leader = leaves.lock_leader()
        if leader is None: raise LeaveError(_('The notification recipient could not be found.'),409)
        emit(leader,item,"leave_submitted",now)
    elif actor.role == "team_leader":
        for director in store.active_directors():
            if director.id != actor.id:
                emit(director,item,"leave_submitted",now)


def cancellation_requested(item, actor, cancellation, now):
    if actor.role == "employee":
        leader = leaves.lock_leader()
        reviewers = [leader] if leader else []
    elif actor.role == "team_leader":
        reviewers = store.active_directors()
    else:
        reviewers = []
    for reviewer in reviewers:
        if reviewer.status == "active" and reviewer.id != actor.id:
            emit(reviewer,item,"leave_cancellation_requested",now,event_key=cancellation.id)


def decision(item,beneficiary,now):
    emit(beneficiary,item,"leave_"+item.status,now)


def mark_read(actor_id,version,key,now):
    from app.leave.services import LeaveError
    if leaves.lock_leader() is None: raise LeaveError(_('Your permissions could not be checked. Please reload the page.'),409)
    actor = leaves.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.session_version != version or actor.role not in ("employee","team_leader","director"):
        raise LeaveError(_('Your account or permissions have changed. Please sign in again.'),403)
    item = store.get(actor,key,now)
    if item is None: raise LeaveError(_('The notification was not found.'),404)
    if item.read_at is None: item.read_at = now
    store.commit()
