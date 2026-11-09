"""Arabic leave routes; ownership and decision permissions are independently enforced."""
from flask_babel import gettext, lazy_gettext
from flask_babel import gettext as _, lazy_gettext as _l
from functools import wraps
import uuid

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for, current_app
from flask_login import current_user
from itsdangerous import URLSafeTimedSerializer, BadSignature
from sqlalchemy.exc import IntegrityError
from wtforms.fields import SelectChoice

from app.accounts import validate
from app.attendance.rules import AttendanceError, now_utc, display_time, CAIRO
from app.permissions import roles_required, can_access_record, can_decide_leave_or_balance
from . import services, store, decisions
from .forms import RequestForm, WithdrawForm, LeaveDecisionForm
from app.i18n import leave_type_label

leave = Blueprint("leave", __name__, url_prefix="/leave")
STATUS = {"pending": _l('Pending'), "approved": _l('Approved'), "rejected": _l('Rejected'), "withdrawn": _l('Withdrawn'),
          "partially_cancelled": _l('Partially cancelled'), "cancelled": _l('Cancelled')}


def leave_hours(start, end):
    return start.astimezone(CAIRO).strftime("%H:%M") + "–" + end.astimezone(CAIRO).strftime("%H:%M")


def leave_period(item):
    """Current request range before cancellation; never include retired draft segments."""
    ids = item.policy_snapshot.get("current_segment_ids")
    segments = [segment for segment in item.segments if
        (str(segment.id) in ids if ids is not None else segment.status != "withdrawn" or item.status == "withdrawn")]
    if not segments:
        return None
    first, last = min(segments, key=lambda s: s.starts_at), max(segments, key=lambda s: s.ends_at)
    return {"start": first.work_date, "end": last.work_date,
            "days": sum(segment.day_quantity for segment in segments),
            "minutes": sum(segment.duration_minutes for segment in segments),
            "hours": leave_hours(first.starts_at, last.ends_at)}


@leave.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@leave.context_processor
def labels():
    from .cancellation_store import restoration_totals
    return {"leave_status": STATUS, "leave_time": display_time, "can_decide_leave": can_decide_leave_or_balance,
            "sick_leave_late_days": services.SICK_LEAVE_LATE_DAYS,
            "late_submission_days": services.late_submission_days, "leave_period": leave_period, "cancellation_amounts": restoration_totals}


@leave.errorhandler(400)
def invalid_submission(error):
    return render_template("error.html", message=_('Check the form, reload the page and try again.')), 400


@leave.errorhandler(404)
def missing_request(error):
    return render_template("error.html", message=_('The leave request was not found.')), 404


def errors(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except (services.LeaveError, AttendanceError) as error:
            store.rollback()
            # Persist validation-failure audit only after rolling back the rejected
            # approval transaction; never commit its intermediate business writes.
            if getattr(error,"document_failure_ids",None):
                from app.accounts.services import audit
                for key in error.document_failure_ids:
                    audit(current_user,"medical_validation_failed",key,None,
                        {"code":"REQUIRED_DOCUMENT_UNAVAILABLE"},None,"documents")
                store.commit()
            return render_template("error.html", message=error.message), error.status
        except IntegrityError:
            store.rollback()
            return render_template("error.html", message=_('The data changed or overlaps an existing record. Reload the page.')), 409
    return wrapped


def load(key, own=False):
    item = store.get_request(key)
    if item is None:
        abort(404)
    if not can_access_record(current_user, item.requester_id) or (own and item.requester_id != current_user.id):
        abort(403)
    return item


def serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="pending-leave-create")


def operation(token):
    try:
        payload = serializer().loads(token, max_age=3600)
        if payload["actor"] != str(current_user.id):
            raise ValueError
        return uuid.UUID(payload["operation"])
    except (BadSignature, ValueError, KeyError, TypeError):
        raise services.LeaveError(_('The form has expired. Open a new request.'), 400) from None


def revision(value):
    try:
        result = int(value)
        if result < 1:
            raise ValueError
        return result
    except (ValueError, TypeError):
        raise services.LeaveError(_('The request has changed. Reload the page.'), 400) from None


def fields(form):
    return {"kind": form.kind.data, "leave_type_id": form.leave_type_id.data,
        "starts_on": form.starts_on.data.isoformat(),
        "ends_on": form.ends_on.data.isoformat() if form.ends_on.data else "",
        "start_time": form.start_time.data, "end_time": form.end_time.data, "reason": form.reason.data}


@leave.get("/")
@roles_required("employee", "team_leader", "director")
def index():
    try:
        page = int(request.args.get("page", "1"))
        if not 1 <= page <= 1000000:
            raise ValueError
    except ValueError:
        abort(400)
    items, total = store.listing(current_user.id if current_user.role == "employee" else None, page, reviewer=current_user)
    from . import cancellation_store
    return render_template("leave/index.html", items=items, page=page, pages=max(1, (total+19)//20),
                           pending_cancellations=cancellation_store.pending_for_requests(items, current_user))


@leave.get("/<uuid:key>")
@roles_required("employee", "team_leader", "director")
def detail(key):
    item = load(key)
    from . import cancellation_store
    from app.documents import store as document_store, services as document_services
    now = now_utc()
    document_rows = [{"id":document.id,"uploaded_at":document.uploaded_at,"delete_after":document.delete_after,
        "valid":document_services.available(document,item,now),"deleted":document.deleted_at is not None,
        "expired":document.delete_after <= now,"invalid":document.scan_status in ("failed","rejected")}
        for document in document_store.for_request(item.id)]
    current_ids = item.policy_snapshot.get("current_segment_ids")
    return render_template("leave/detail.html", item=item,
        cancellations=cancellation_store.requests(item.id),
        document_rows=document_rows,
        balances=decisions.balance_rows(item),
        segments=sorted((s for s in item.segments if (current_ids is None or str(s.id) in current_ids) and
            (s.status == item.status or (item.status in ("approved", "partially_cancelled") and s.status in store.ACTIVE))),
            key=lambda s: s.work_date))


@leave.route("/new", methods=["GET", "POST"])
@roles_required("employee", "team_leader")
@errors
def create():
    form = RequestForm()
    form.leave_type_id.choices = [SelectChoice(str(t.id), str(leave_type_label(t))) for t in store.types()]
    if request.method == "GET":
        form.operation_token.data = serializer().dumps({"actor": str(current_user.id), "operation": str(uuid.uuid4())})
    if validate(form):
        item = services.submit(current_user.id, session["session_version"], fields(form), operation(form.operation_token.data), now_utc())
        if services.late_submission_days(item) is not None:
            flash(_('Submitted late. The director will decide.') if current_user.role == "team_leader" else
                  _('Submitted late. Your team leader will decide.'), "success")
        else:
            flash(_('Your request was sent for approval. No balance has been deducted.'), "success")
        return redirect(url_for("leave.detail", key=item.id))
    return render_template("leave/form.html", form=form, title=_('New leave request'), editing=False), 422 if request.method == "POST" else 200


@leave.route("/<uuid:key>/edit", methods=["GET", "POST"])
@roles_required("employee", "team_leader")
@errors
def edit(key):
    item = load(key, own=True)
    if item.status != "pending":
        raise services.LeaveError(_('Only requests awaiting a decision can be edited.'), 409)
    form = RequestForm()
    form.leave_type_id.choices = [SelectChoice(str(t.id), str(leave_type_label(t))) for t in store.types()]
    if request.method == "GET":
        segments = sorted((s for s in item.segments if s.status == "pending"), key=lambda s: s.work_date)
        if not segments:
            raise services.LeaveError(_('This request needs to be reviewed before it can be edited.'), 409)
        form.revision.data = str(item.revision)
        form.kind.data, form.leave_type_id.data, form.reason.data = item.kind, str(item.leave_type_id), item.reason
        form.starts_on.data, form.ends_on.data = segments[0].work_date, segments[-1].work_date
        if item.kind == "hourly":
            form.start_time.data = segments[0].starts_at.astimezone(CAIRO).strftime("%H:%M")
            form.end_time.data = segments[0].ends_at.astimezone(CAIRO).strftime("%H:%M")
    if validate(form):
        services.edit(current_user.id, session["session_version"], key, revision(form.revision.data),
            fields(form), form.change_reason.data, now_utc())
        flash(_('Your pending request has been updated.'), "success")
        return redirect(url_for("leave.detail", key=key))
    return render_template("leave/form.html", form=form, title=_('Edit pending request'), editing=True), 422 if request.method == "POST" else 200


@leave.route("/<uuid:key>/withdraw", methods=["GET", "POST"])
@roles_required("employee", "team_leader")
@errors
def withdraw(key):
    item = load(key, own=True)
    if item.status != "pending":
        raise services.LeaveError(gettext('Only requests awaiting a decision can be withdrawn.'), 409)
    form = WithdrawForm()
    if request.method == "GET":
        form.revision.data = str(item.revision)
    if validate(form):
        services.withdraw(current_user.id, session["session_version"], key, revision(form.revision.data), form.reason.data, now_utc())
        flash(gettext('The request was withdrawn and its history was kept.'), "success")
        return redirect(url_for("leave.detail", key=key))
    return render_template("leave/withdraw.html", form=form), 422 if request.method == "POST" else 200


@leave.route("/<uuid:key>/decision", methods=["GET", "POST"])
@roles_required("team_leader", "director")
@errors
def decision(key):
    item = load(key)
    if not can_decide_leave_or_balance(current_user, item.requester):
        abort(403)
    if item.status != "pending":
        raise services.LeaveError(_('A decision has already been made on this request.'), 409)
    form = LeaveDecisionForm()
    if request.method == "GET":
        form.revision.data = str(item.revision)
    if validate(form):
        try:
            decisions.decide(current_user.id, session["session_version"], key, revision(form.revision.data),
                form.decision.data, form.reason.data or "", form.allow_negative.data,
                form.negative_reason.data or "", now_utc())
        except services.LeaveError as error:
            # Only input failures are presented inline. State/permission/document
            # failures retain the original outer handler and audit behavior.
            fields_by_message = {
                _('Not enough days. To approve, select the negative-balance option and give a reason.'): 'allow_negative',
                _('Enter a valid reason.'): 'negative_reason' if form.allow_negative.data else 'reason',
                _('A valid reason is required for rejection or a negative balance.'): 'negative_reason' if form.allow_negative.data else 'reason',
                _('When rejecting, clear the negative-balance option and its reason.'): 'allow_negative',
                _('The balance is sufficient. Clear the negative balance approval.'): 'allow_negative',
            }
            field = fields_by_message.get(error.message)
            if field is None:
                raise
            store.rollback()
            form[field].errors = list(form[field].errors) + [error.message]
            return render_template("leave/decision.html", item=item, form=form,
                                   balances=decisions.balance_rows(item)), error.status
        flash(_('The decision and balance changes have been saved.'), "success")
        return redirect(url_for("leave.detail", key=key))
    return render_template("leave/decision.html", item=item, form=form, balances=decisions.balance_rows(item)), 422 if request.method == "POST" else 200


from .cancellation_routes import register_routes
register_routes(leave)
