"""Server-side authorization primitives; business workflows remain separate."""
from flask_babel import gettext as _, lazy_gettext as _l
from functools import wraps

from flask import abort
from flask_login import current_user, login_required

ROLES = frozenset({"employee", "team_leader", "director"})
ROLE_LABELS = {"employee": _l('Employee'), "team_leader": _l('Team leader'), "director": _l('Director')}


def roles_required(*roles):
    if not roles or not set(roles) <= ROLES:
        raise ValueError("Only approved roles are allowed")

    def decorate(view):
        @wraps(view)
        @login_required
        def protected(*args, **kwargs):
            if current_user.role not in roles:
                abort(403)
            return view(*args, **kwargs)
        return protected
    return decorate


def can_access_record(user, owner_id, *, write=False):
    """Attendance/leave record scope, not account administration or approval."""
    if not user.is_authenticated or not user.is_active or user.role not in ROLES:
        return False
    if user.role == "team_leader":
        return True
    if user.role == "director":
        return not write
    return str(user.id) == str(owner_id)


def require_record_access(owner_id, *, write=False):
    if not can_access_record(current_user, owner_id, write=write):
        abort(403)


def can_decide_leave_or_balance(user, beneficiary):
    """Only the approved beneficiary-role exceptions; no self approval."""
    if (not user.is_authenticated or not user.is_active
            or str(user.id) == str(beneficiary.id)):
        return False
    return ((user.role == "team_leader" and beneficiary.role == "employee")
            or (user.role == "director" and beneficiary.role == "team_leader"))
