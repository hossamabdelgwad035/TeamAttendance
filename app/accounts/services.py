"""Atomic account changes and approved role workflows; no new schema objects."""
from flask_babel import gettext, lazy_gettext
from datetime import datetime, timezone
import uuid

from app.models import AuditLog, RoleChangeRequest, User
from . import store


class AccountError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def snapshot(user):
    # Explicit allowlist: credentials and tokens must never enter audit payloads.
    return {"display_name": user.display_name, "email_normalized": user.email_normalized,
            "role": user.role, "status": user.status, "session_version": user.session_version}


def audit(actor, action, entity_id, old, new, reason, entity_type="users"):
    store.add(AuditLog(actor_id=actor.id if actor else None, actor_role_snapshot=actor.role if actor else None, action=action,
                       entity_type=entity_type, entity_id=entity_id, old_values=old, new_values=new,
                       reason=reason, request_id=uuid.uuid4(), operation_id=uuid.uuid4()))


def authorize(actor_id, version, role):
    # Lock ordering is consistent across every account/role mutation.
    leader = store.lock_leader()
    if leader is None:
        raise AccountError(gettext('The active team leader could not be found. Contact your team leader.'), 409)
    actor = store.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.role != role or actor.session_version != version:
        raise AccountError(gettext('Your account or permissions changed. Sign in again.'), 403)
    return actor, leader


def employee(user_id):
    user = store.lock_user(user_id)
    if not user:
        raise AccountError(gettext('The account was not found.'), 404)
    if user.role != "employee" or user.status not in store.MANAGEABLE_STATUSES:
        raise AccountError(gettext('This action is only available for employee accounts.'), 403)
    return user


def unique_email(email, excluding=None):
    if store.email_exists(email, excluding):
        raise AccountError(gettext('This email address is already in use.'), 409)


def create_employee(actor_id, version, name, email, password, reason):
    actor, _ = authorize(actor_id, version, "team_leader")
    unique_email(email)
    user = User(id=uuid.uuid4(), display_name=name, email_normalized=email,
                role="employee", status="invited", session_version=1,
                must_change_password=True, created_by_id=actor.id)
    user.set_password(password)
    store.add(user)
    audit(actor, "account_created", user.id, None, snapshot(user), reason)
    store.commit()
    return user


def edit_employee(actor_id, version, user_id, name, email, reason):
    actor, _ = authorize(actor_id, version, "team_leader")
    user = employee(user_id)
    unique_email(email, user.id)
    old = snapshot(user)
    user.display_name, user.email_normalized = name, email
    user.updated_at = datetime.now(timezone.utc)
    audit(actor, "profile_changed", user.id, old, snapshot(user), reason)
    store.commit()


def set_status(actor_id, version, user_id, activate, reason):
    actor, _ = authorize(actor_id, version, "team_leader")
    user = employee(user_id)
    if (activate and user.status not in {"invited", "disabled"}) or (not activate and user.status != "active"):
        raise AccountError(gettext('The account status changed. Reload the page.'), 409)
    if activate and (not user.email_normalized or not user.password_hash):
        raise AccountError(gettext('An email and password are required before activating the account.'), 409)
    old = snapshot(user)
    user.status = "active" if activate else "disabled"
    user.disabled_at = None if activate else datetime.now(timezone.utc)
    user.updated_at = datetime.now(timezone.utc)
    if not activate:
        user.session_version += 1
    audit(actor, "account_activated" if activate else "account_deactivated", user.id, old, snapshot(user), reason)
    store.commit()


def request_role(actor_id, version, user_id, new_role, reason):
    actor, _ = authorize(actor_id, version, "team_leader")
    user = employee(user_id)
    if user.status != "active" or new_role != "director":
        raise AccountError(gettext('Only the director can change the team leader. Choose an active employee.'))
    if store.pending_for(user.id):
        raise AccountError(gettext('This account already has a pending permission request.'), 409)
    change = RoleChangeRequest(id=uuid.uuid4(), target_user_id=user.id, old_role=user.role,
        new_role=new_role, requested_by_id=actor.id, status="pending", reason=reason, operation_id=uuid.uuid4())
    store.add(change)
    audit(actor, "role_change_requested", change.id, None,
          {"target_user_id": str(user.id), "old_role": user.role, "new_role": new_role, "status": "pending"},
          reason, "role_change_requests")
    store.commit()


def decide_role(actor_id, version, request_id, approve, reason):
    actor, _ = authorize(actor_id, version, "director")
    change = store.lock_request(request_id)
    if not change:
        raise AccountError(gettext('The request was not found.'), 404)
    if change.status != "pending":
        raise AccountError(gettext('This request has already been reviewed.'), 409)
    if change.requested_by_id == actor.id or change.target_user_id == actor.id:
        raise AccountError(gettext('You cannot approve your own request or change your own role.'), 403)
    if change.old_role != "employee" or change.new_role != "director":
        raise AccountError(gettext('Use the change team leader page for this request.'), 409)
    user = store.lock_user(change.target_user_id)
    if not user:
        raise AccountError(gettext('The account was not found.'), 404)
    if approve and (user.status != "active" or user.role != change.old_role):
        raise AccountError(gettext('The account status or role changed. Submit a new request.'), 409)
    old_user = snapshot(user)
    if approve:
        user.role = change.new_role
        user.session_version += 1
        user.updated_at = datetime.now(timezone.utc)
        audit(actor, "account_role_changed", user.id, old_user, snapshot(user), reason)
    change.status = "approved" if approve else "rejected"
    change.reviewed_by_id, change.reviewed_at, change.decision_reason = actor.id, datetime.now(timezone.utc), reason
    audit(actor, "role_change_approved" if approve else "role_change_rejected", change.id,
          {"status": "pending"}, {"status": change.status, "target_user_id": str(user.id),
                                    "old_role": change.old_role, "new_role": change.new_role}, reason,
          "role_change_requests")
    store.commit()


def replace_leader(actor_id, version, candidate_id, reason, expected_leader_id):
    actor, leader = authorize(actor_id, version, "director")
    if str(leader.id) != str(expected_leader_id):
        raise AccountError(gettext('The team leader changed. Review both accounts and confirm again.'), 409)
    candidate = employee(candidate_id)
    if candidate.status != "active" or store.pending_for(candidate.id) or store.pending_for(leader.id):
        raise AccountError(gettext('Choose an active employee. Neither account may have a pending permission request.'), 409)
    old_leader, old_candidate = snapshot(leader), snapshot(candidate)
    leader.role = "employee"
    leader.session_version += 1
    leader.updated_at = datetime.now(timezone.utc)
    # Flush demotion before promotion to satisfy the existing immediate unique index.
    # The existing exactly-one-leader trigger is deferred until transaction commit.
    store.flush()
    candidate.role = "team_leader"
    candidate.session_version += 1
    candidate.updated_at = datetime.now(timezone.utc)
    for user, old in ((leader, old_leader), (candidate, old_candidate)):
        change = RoleChangeRequest(id=uuid.uuid4(), target_user_id=user.id, old_role=old["role"],
            new_role=user.role, requested_by_id=actor.id, reviewed_by_id=actor.id, status="approved",
            reason=reason, decision_reason=reason, reviewed_at=datetime.now(timezone.utc), operation_id=uuid.uuid4())
        store.add(change)
        audit(actor, "team_leader_replaced", user.id, old, snapshot(user), reason)
        audit(actor, "director_role_change_approved", change.id, None,
              {"target_user_id": str(user.id), "old_role": old["role"], "new_role": user.role,
               "status": "approved", "initiated_and_approved_by_director": True}, reason, "role_change_requests")
    store.commit()
