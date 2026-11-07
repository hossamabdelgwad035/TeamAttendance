"""Mobile self-service, authorized review and explicitly invoked maintenance."""
from flask_babel import gettext, lazy_gettext
from flask_babel import gettext as _, lazy_gettext as _l
from datetime import date, timedelta
from functools import wraps
import secrets
import time
import uuid

import click
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for, send_file
from flask_login import current_user
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from wtforms.fields import SelectChoice

from app.accounts import validate
from app.permissions import require_record_access, roles_required
from . import rules, services, store
from .forms import CorrectionForm, ScheduleForm
from . import dashboard as dashboard_view

attendance = Blueprint("attendance", __name__, url_prefix="/attendance")
STATUS_LABELS = {"open": _l('Checked in'), "completed": _l('Completed'), "needs_review": _l('Needs review'),
                 "confirmed_absent": _l('Confirmed absence'), "excused": _l('Excused'), "voided": _l('Cancelled')}
SOURCE_LABELS = {"self_service": _l('Phone with location'), "manual": _l('Manual entry or correction'),
                 "system_auto_checkout": _l('Automatic checkout')}


@attendance.after_request
def private_response(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@attendance.context_processor
def helpers():
    return {"attendance_status": STATUS_LABELS, "attendance_source": SOURCE_LABELS,
            "cairo_time": rules.display_time, "attendance_metrics": rules.metrics}


@attendance.errorhandler(400)
def invalid_request(error):
    message = _('This request is invalid or has expired. Reload the page.')
    if request.endpoint == "attendance.register":
        return jsonify(error=message), 400
    return render_template("error.html", message=message), 400


@attendance.errorhandler(404)
def missing_record(error):
    return render_template("error.html", message=_('The attendance record was not found.')), 404


def errors(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except rules.AttendanceError as error:
            store.rollback()
            if request.endpoint == "attendance.register":
                return jsonify(error=error.message), error.status
            return render_template("error.html", message=error.message), error.status
        except IntegrityError:
            store.rollback()
            message = _('This action was already recorded or the data changed. Reload the page.')
            if request.endpoint == "attendance.register":
                return jsonify(error=message), 409
            return render_template("error.html", message=message), 409
    return wrapped


@attendance.get("/")
@roles_required("employee", "team_leader")
def mobile():
    today = rules.work_date(rules.now_utc())
    records = store.list_records(today - timedelta(days=30), today, current_user.id)
    opened = store.find_open(current_user.id)
    session["attendance_nonce"] = secrets.token_urlsafe(32)
    session["attendance_nonce_at"] = time.time()
    return render_template("attendance/mobile.html", opened=opened, records=records,
        today=today, phone=rules.mobile_phone(request.user_agent.string), nonce=session["attendance_nonce"])


@attendance.post("/register")
@roles_required("employee", "team_leader")
@errors
def register():
    fields = {"csrf_token", "action", "latitude", "longitude", "reported_accuracy_m",
              "location_captured_at", "gps_success", "nonce"}
    if (set(request.form) != fields or any(len(request.form.getlist(key)) != 1 for key in fields)
            or request.form.get("gps_success") != "1"):
        raise rules.AttendanceError(_('Allow location access on the phone before submitting.'), 422)
    nonce = session.get("attendance_nonce")
    issued = session.get("attendance_nonce_at", 0)
    if (not isinstance(nonce, str) or not request.form["nonce"].isascii()
            or not secrets.compare_digest(nonce, request.form["nonce"])
            or type(issued) not in (int, float) or not 0 <= time.time() - issued <= 300):
        raise rules.AttendanceError(_('The check-in page has expired. Reload it.'), 409)
    services.register(current_user.id, session["session_version"], request.form["action"], request.form,
                      request.user_agent.string, rules.mobile_phone(request.user_agent.string), rules.now_utc())
    session.pop("attendance_nonce", None)
    session.pop("attendance_nonce_at", None)
    return jsonify(ok=True, redirect=url_for("attendance.mobile"))


@attendance.get("/records")
@roles_required("employee", "team_leader", "director")
@errors
def records():
    today = rules.work_date(rules.now_utc())
    try:
        start = date.fromisoformat(request.args.get("start", today.isoformat()))
        end = date.fromisoformat(request.args.get("end", today.isoformat()))
    except ValueError:
        raise rules.AttendanceError(_('Enter a valid date.')) from None
    if not 0 <= (end - start).days <= 30:
        raise rules.AttendanceError(_('Choose a date range of no more than 31 days.'))
    owner = current_user.id if current_user.role == "employee" else None
    rows = store.list_records(start, end, owner)
    return render_template("attendance/records.html", records=rows, start=start, end=end)


def dashboard_context():
    now = rules.now_utc()
    today = rules.work_date(now)
    start, end, preset = dashboard_view.select_range(request.args, today)
    result = dashboard_view.aggregate(start, end, now, **store.dashboard_data(start, end))
    return {"report": result, "start": start, "end": end, "preset": preset,
            "today_view": start == end == today, "dashboard_status": dashboard_view.STATUS,
            "dashboard_meanings": dashboard_view.MEANINGS,
            "updated_at": now.astimezone(rules.CAIRO).strftime("%H:%M"), "generated_at": now}


@attendance.get("/dashboard", endpoint="dashboard")
@roles_required("team_leader", "director")
@errors
def dashboard_page():
    return render_template("attendance/dashboard.html", **dashboard_context())


@attendance.get("/dashboard/live")
@roles_required("team_leader", "director")
@errors
def dashboard_live():
    context = dashboard_context()
    return jsonify(html=render_template("attendance/dashboard_content.html", **context))


@attendance.get("/dashboard/export.xlsx")
@roles_required("team_leader", "director")
@errors
def dashboard_export():
    from app.i18n import locale_code
    from .export import attendance_workbook

    context = dashboard_context()
    output = attendance_workbook(context["report"], context["start"], context["end"],
        context["generated_at"], current_user.display_name, locale_code())
    filename = f"attendance_{context['start'].isoformat()}_to_{context['end'].isoformat()}.xlsx"
    return send_file(output, as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        conditional=False, etag=False, max_age=0)


@attendance.get("/records/<uuid:record_id>")
@roles_required("employee", "team_leader", "director")
def detail(record_id):
    record = store.get_record(record_id)
    if record is None:
        abort(404)
    require_record_access(record.user_id)
    return render_template("attendance/detail.html", record=record)


@attendance.route("/manual", methods=["GET", "POST"])
@attendance.route("/correct/<uuid:record_id>", methods=["GET", "POST"])
@roles_required("team_leader")
@errors
def correct(record_id=None):
    record = store.get_record(record_id) if record_id else None
    if record_id and record is None:
        abort(404)
    form = CorrectionForm()
    if request.method == "GET" and record_id is None and request.args.get("action") in {"correct", "absent"}:
        form.action.data = request.args["action"]
    users = [record.user] if record else store.review_users()
    form.user_id.choices = [SelectChoice(str(user.id), user.display_name) for user in users]
    if request.method == "GET":
        form.work_date.data = record.work_date if record else rules.work_date(rules.now_utc())
        if record:
            form.user_id.data = str(record.user_id)
            form.check_in.data = rules.display_time(record.check_in_at).replace(" ", "T") if record.check_in_at else ""
            form.check_out.data = rules.display_time(record.check_out_at).replace(" ", "T") if record.check_out_at else ""
    if validate(form):
        if record and (form.work_date.data != record.work_date or form.user_id.data != str(record.user_id)):
            raise rules.AttendanceError(gettext('You cannot change the employee or date of this record.'))
        # An unchanged minute-level field must not truncate original seconds/microseconds.
        entered = {}
        for field_name, attribute in (("check_in", "check_in_at"), ("check_out", "check_out_at")):
            original = getattr(record, attribute) if record else None
            raw = getattr(form, field_name).data
            entered[field_name] = (original if original and raw == rules.display_time(original).replace(" ", "T")
                                   else rules.local_input(raw))
        services.correct(current_user.id, session["session_version"], uuid.UUID(form.user_id.data),
            form.work_date.data, entered["check_in"], entered["check_out"],
            form.action.data == "absent", form.reason.data.strip(), rules.now_utc())
        flash(gettext('The attendance update was saved. Original recordings were kept.'), "success")
        return redirect(url_for("attendance.records", start=form.work_date.data.isoformat(), end=form.work_date.data.isoformat()))
    return render_template("attendance/form.html", form=form, title=gettext('Manual entry or attendance correction')), (422 if request.method == "POST" else 200)


@attendance.route("/schedule", methods=["GET", "POST"])
@roles_required("team_leader")
@errors
def schedule():
    form = ScheduleForm()
    if request.method == "GET":
        form.work_date.data = rules.work_date(rules.now_utc())
    if validate(form):
        services.change_schedule(current_user.id, session["session_version"], form.work_date.data,
            int(form.end_hour.data), form.operation.data == "exceptional", form.operation.data == "cancel",
            form.reason.data.strip(), rules.now_utc())
        flash(gettext('The work schedule was saved. Affected leave was flagged for review; balances were not changed automatically.'), "success")
        return redirect(url_for("attendance.records", start=form.work_date.data.isoformat(), end=form.work_date.data.isoformat()))
    return render_template("attendance/form.html", form=form, title=gettext('Work schedule'), schedule=True), (422 if request.method == "POST" else 200)


def register_commands(app):
    @app.cli.command("attendance-maintenance")
    @click.option("--date", "day", type=click.DateTime(formats=["%Y-%m-%d"]), default=None)
    def attendance_maintenance(day):
        """Require the explicit isolated-local factory; never use the default database."""
        from app.local_maintenance import LocalMaintenanceError, run_local_maintenance
        try:
            counts = run_local_maintenance(day.date() if day else None)
        except LocalMaintenanceError as error:
            raise click.ClickException(str(error)) from None
        click.echo(f"automatic_checkouts={counts['automatic_checkouts']}; needs_review={counts['needs_review']}")
