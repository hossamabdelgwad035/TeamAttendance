"""Arabic employee administration and director-only role decisions."""
from flask_babel import gettext, lazy_gettext as _l
from functools import wraps
import uuid

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_login import current_user
from sqlalchemy.exc import IntegrityError
from wtforms.fields import SelectChoice

from app.auth import store as auth_store
from app.permissions import ROLE_LABELS, roles_required
from . import services, store
from .forms import ConfirmForm, CreateForm, DecisionForm, ProfileForm, ReplacementForm, RoleRequestForm

accounts = Blueprint("accounts", __name__, url_prefix="/accounts")
STATUS_LABELS = {"invited": _l('Awaiting activation'), "active": _l('Active'), "disabled": _l('Disabled'),
                 "deleted": _l('Deleted'), "anonymized": _l('De-identified')}


@accounts.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@accounts.context_processor
def labels():
    return {"role_labels": ROLE_LABELS, "status_labels": STATUS_LABELS}


@accounts.errorhandler(400)
def invalid_submission(error):
    return render_template("error.html", message=gettext('Check the form, reload the page and try again.')), 400


@accounts.errorhandler(404)
def missing_account(error):
    return render_template("error.html", message=gettext('The account or request was not found.')), 404


def mutation_errors(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except services.AccountError as error:
            store.rollback()
            return render_template("error.html", message=error.message), error.status
        except IntegrityError:
            store.rollback()
            return render_template("error.html", message=gettext('These details conflict with an existing account or request. Reload the page.')), 409
    return wrapped


def validate(form):
    if request.method != "POST":
        return False
    # Reject protected/unknown fields and duplicate form parameters, not just mass assignment.
    if set(request.form) - set(form._fields) or any(len(request.form.getlist(key)) != 1 for key in request.form):
        abort(400)
    return form.validate_on_submit()


def actor_args():
    return current_user.id, session["session_version"]


def load_employee(user_id):
    user = auth_store.get_user(user_id)
    if not user:
        abort(404)
    if user.role != "employee" or user.status not in store.MANAGEABLE_STATUSES:
        abort(403)
    return user


def form_page(form, title, user=None):
    status = 422 if request.method == "POST" else 200
    return render_template("accounts/form.html", form=form, title=title, account=user), status


@accounts.get("/")
@roles_required("team_leader")
def index():
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        abort(400)
    query = request.args.get("q", "").strip()
    if page < 1 or page > 1000000 or len(query) > 120 or any(ord(char) < 32 for char in query):
        abort(400)
    users, total = store.list_employees(page, query)
    return render_template("accounts/index.html", users=users, total=total,
                           page=page, pages=max(1, (total + 19) // 20), query=query)


@accounts.route("/create", methods=["GET", "POST"])
@roles_required("team_leader")
@mutation_errors
def create():
    form = CreateForm()
    if validate(form):
        services.create_employee(*actor_args(), form.display_name.data, form.email.data,
                                 form.password.data, form.reason.data.strip())
        flash(gettext('The employee account was created. Activate it before use; the employee must change the password at first login.'), "success")
        return redirect(url_for("accounts.index"))
    return form_page(form, gettext('Create employee account'))


@accounts.route("/<uuid:user_id>/edit", methods=["GET", "POST"])
@roles_required("team_leader")
@mutation_errors
def edit(user_id):
    user = load_employee(user_id)
    form = ProfileForm()
    if request.method == "GET":
        form.display_name.data, form.email.data = user.display_name, user.email_normalized
    if validate(form):
        services.edit_employee(*actor_args(), user_id, form.display_name.data, form.email.data, form.reason.data.strip())
        flash(gettext('Employee details were updated.'), "success")
        return redirect(url_for("accounts.index"))
    return form_page(form, gettext('Edit employee details'), user)


@accounts.route("/<uuid:user_id>/<operation>", methods=["GET", "POST"])
@roles_required("team_leader")
@mutation_errors
def status(user_id, operation):
    if operation not in {"activate", "deactivate"}:
        abort(404)
    user = load_employee(user_id)
    form = ConfirmForm()
    if validate(form):
        services.set_status(*actor_args(), user_id, operation == "activate", form.reason.data.strip())
        flash(gettext('The account status was updated.'), "success")
        return redirect(url_for("accounts.index"))
    return form_page(form, gettext('Activate account') if operation == "activate" else gettext('Deactivate account'), user)


@accounts.route("/<uuid:user_id>/role-request", methods=["GET", "POST"])
@roles_required("team_leader")
@mutation_errors
def role_request(user_id):
    user = load_employee(user_id)
    form = RoleRequestForm()
    if validate(form):
        services.request_role(*actor_args(), user_id, form.new_role.data, form.reason.data.strip())
        flash(gettext('The permission request was sent to the director. Only the director can change the team leader.'), "success")
        return redirect(url_for("accounts.index"))
    return form_page(form, gettext('Request employee permission change'), user)


@accounts.get("/role-requests")
@roles_required("director")
def requests_list():
    return render_template("accounts/requests.html", changes=store.pending_requests())


@accounts.route("/role-requests/<uuid:request_id>", methods=["GET", "POST"])
@roles_required("director")
@mutation_errors
def decision(request_id):
    # GET needs no write lock; the service rechecks everything under locks on POST.
    changes = store.pending_requests()
    change = next((item for item in changes if item.id == request_id), None)
    if change is None:
        abort(404)
    form = DecisionForm()
    if validate(form):
        services.decide_role(*actor_args(), request_id, form.decision.data == "approved", form.reason.data.strip())
        flash(gettext('The permission decision was saved.'), "success")
        return redirect(url_for("accounts.requests_list"))
    return render_template("accounts/decision.html", change=change, form=form), (422 if request.method == "POST" else 200)


@accounts.route("/replace-leader", methods=["GET", "POST"])
@roles_required("director")
@mutation_errors
def replace_leader():
    form = ReplacementForm()
    leader = store.get_leader()
    if leader is None:
        raise services.AccountError(gettext('The active team leader could not be found. Contact your team leader.'), 409)
    if request.method == "GET":
        form.expected_leader_id.data = str(leader.id)
    form.candidate_id.choices = [SelectChoice(str(user.id), user.display_name + " — " + user.email_normalized)
                                 for user in store.candidates()]
    if validate(form):
        try:
            candidate_id = uuid.UUID(form.candidate_id.data)
        except ValueError:
            abort(400)
        services.replace_leader(*actor_args(), candidate_id, form.reason.data.strip(), form.expected_leader_id.data)
        flash(gettext('The team leader was changed. Both accounts must sign in again.'), "success")
        return redirect(url_for("accounts.requests_list"))
    return render_template("accounts/form.html", form=form, title=gettext('Change team leader'),
                           current_leader=leader), (422 if request.method == "POST" else 200)
