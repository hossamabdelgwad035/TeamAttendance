"""Authentication routes and signed-cookie session validation."""
from flask_babel import gettext as _, lazy_gettext as _l
from datetime import datetime, timezone
import math
import time
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

from app.permissions import ROLES, ROLE_LABELS
from . import store
from .forms import LoginForm, PasswordChangeForm

auth = Blueprint("auth", __name__, url_prefix="/auth")
INVALID_LOGIN = _l('The email or password is incorrect.')
_DUMMY_HASH = generate_password_hash("non-account-timing-placeholder")


@auth.after_request
def prevent_auth_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def establish_session(user):
    session.clear()
    login_user(user, remember=False)
    session.permanent = True
    session["session_version"] = user.session_version
    session["last_activity"] = time.time()


def safe_next(value):
    if not value or not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    parsed = urlsplit(value)
    return value if not parsed.scheme and not parsed.netloc else None


def validate_session():
    # Clear stale IDs even when account loading fails after deactivation.
    if not current_user.is_authenticated:
        if "_user_id" in session:
            session.clear()
        return None
    now = time.time()
    last = session.get("last_activity")
    timeout = current_app.config["PERMANENT_SESSION_LIFETIME"].total_seconds()
    if (not current_user.is_active or current_user.role not in ROLES
            or session.get("session_version") != current_user.session_version
            or type(last) not in (int, float) or not math.isfinite(last)
            or last > now or now - last >= timeout):
        logout_user()
        session.clear()
        return redirect(url_for("auth.login"))
    # Passive WebSocket reconnects/token refreshes must not extend user inactivity.
    if request.endpoint not in {"socket_stream", "notifications.socket_token", "attendance.dashboard_live"}:
        session["last_activity"] = now
    if current_user.must_change_password and request.endpoint not in {
        "auth.change_password", "auth.logout", "static", "health", "language.switch",
    }:
        return redirect(url_for("auth.change_password"))
    return None


@auth.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("auth.landing"))
    form = LoginForm()
    if form.validate_on_submit():
        user = store.find_user(form.email.data.strip().lower())
        verified = (user.check_password(form.password.data) if user and user.password_hash
                    else check_password_hash(_DUMMY_HASH, form.password.data))
        success = bool(user and verified and user.is_active and user.role in ROLES)
        store.record_login(user, success, failure_code=None if success else "INVALID_CREDENTIALS")
        store.commit()
        if success:
            establish_session(user)
            if user.must_change_password:
                return redirect(url_for("auth.change_password"))
            return redirect(safe_next(request.args.get("next")) or url_for("auth.landing"))
        flash(INVALID_LOGIN, "danger")
    elif request.method == "POST":
        store.record_login(None, False, failure_code="INVALID_CREDENTIALS")
        store.commit()
        flash(INVALID_LOGIN, "danger")
    return render_template("auth/login.html", form=form)


@auth.get("/")
@login_required
def landing():
    steps = None
    if current_user.role == "team_leader":
        from app.attendance import store as calendar
        from app.attendance.rules import now_utc, work_date
        from app.leave import finance_store, store as leaves
        years = finance_store.years()
        open_years = [year for year in years if year.status == "open"]
        employees = [user for user in finance_store.participants() if user.role == "employee" and user.status == "active"]
        types = [kind for kind in leaves.types() if kind.deducts_balance]
        accounts = finance_store.accounts()
        funded = bool(open_years and employees and types) and all(
            any(account.user_id == user.id and account.leave_type_id == kind.id and
                account.leave_year_id in {year.id for year in open_years} for account in accounts)
            for user in employees for kind in types)
        planned = next((year for year in years if year.status == "planned"), None)
        year_url = url_for("balances.year_action", key=planned.id, action="open") if planned else url_for("balances.year_edit")
        steps = [
            {"done": calendar.rule(work_date(now_utc())) is not None, "text": _("Define work hours so attendance and leave dates can be checked."), "url": url_for("attendance.schedule"), "button": _("Work schedule")},
            {"done": bool(open_years), "text": _("Open a leave year before adding employee balances."), "url": url_for("balances.index") if open_years else year_url, "button": _("Leave years") if open_years else _("Open year") if planned else _("Add year")},
            {"done": funded, "text": _("Add a balance for every active employee and each balance-deducting leave type in an open year."), "url": url_for("balances.adjust"), "button": _("Add days")},
            {"done": bool(employees), "text": _("Create at least one active employee account."), "url": url_for("accounts.index"), "button": _("Employees")},
        ]
    return render_template("auth/landing.html", role_label=ROLE_LABELS[current_user.role], setup_steps=steps)


@auth.post("/logout")
@login_required
def logout():
    user = current_user._get_current_object()
    logout_user()
    session.clear()
    store.record_login(user, True, event_type="logout")
    store.commit()
    return redirect(url_for("auth.login"))


@auth.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    form = PasswordChangeForm()
    if form.validate_on_submit():
        user = store.lock_user(current_user.id)
        if (not user or not user.is_active or user.role not in ROLES
                or user.session_version != session.get("session_version")):
            logout_user()
            session.clear()
            abort(403)
        if not user.check_password(form.current_password.data):
            flash(_('The current password is incorrect.'), "danger")
        elif user.check_password(form.new_password.data):
            flash(_('Choose a different new password.'), "danger")
        else:
            user.set_password(form.new_password.data)
            user.password_changed_at = datetime.now(timezone.utc)
            user.must_change_password = False
            user.session_version += 1
            store.record_login(user, True, event_type="session_revoked")
            store.commit()
            establish_session(user)
            flash(_('Your password has been changed.'), "success")
            return redirect(url_for("auth.landing"))
    return render_template("auth/change_password.html", form=form)
