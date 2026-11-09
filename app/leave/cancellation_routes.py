"""Arabic cancellation UI; form fields are generated only from authorized records."""
from flask_babel import gettext, lazy_gettext as _l
from flask import abort, request, render_template, redirect, url_for, session, flash
from flask_login import current_user
from flask_wtf import FlaskForm
from wtforms import HiddenField, StringField, BooleanField
from wtforms.validators import DataRequired, Optional, Length
from wtforms.fields import SelectChoice
from app.accounts.forms import ArabicSelectField, clean_text
from app.accounts import validate
from app.attendance.rules import now_utc, display_time, AttendanceError
from app.permissions import roles_required, can_decide_leave_or_balance
from . import cancellations, cancellation_store as records
from .decisions import balance_rows


class CancellationForm(FlaskForm):
    mode = StringField(default="advanced", validators=[Optional()])
    revision = HiddenField(validators=[DataRequired(message=_l('Reload the page.'))])
    selection = ArabicSelectField(_l('Leave period to cancel'),choices=[])
    starts_at = StringField(_l('Partial cancellation start (Cairo)'),validators=[Optional(),Length(max=16,message=_l('Enter the time to the nearest minute.'))])
    ends_at = StringField(_l('Partial cancellation end (Cairo)'),validators=[Optional(),Length(max=16,message=_l('Enter the time to the nearest minute.'))])
    requested_days = StringField(_l('Days to return per selected day (optional; defaults to the remaining deduction)'),validators=[Optional(),Length(max=12,message=_l('Enter a valid amount.'))])
    evidence = StringField(_l('Description or reference proving work in the past period'),validators=[Optional(),Length(max=1000,message=_l('The description is too long.')),clean_text])
    reason = StringField(_l('Cancellation reason'),validators=[DataRequired(message=_l('Enter a reason.')),Length(max=1000,message=_l('The reason is too long.')),clean_text])
    confirm = BooleanField(_l('I confirm sending this cancellation for review; no days return automatically'),validators=[DataRequired(message=_l('Please confirm to continue.'))])


class CancellationDecisionForm(FlaskForm):
    revision = HiddenField(validators=[DataRequired(message=_l('Reload the page.'))])
    decision = ArabicSelectField(_l('Decision'),choices=[SelectChoice("approved",_l('Approve')),SelectChoice("rejected",_l('Reject'))])
    reason = StringField(_l('Reason for the decision and days returned'),validators=[DataRequired(message=_l('Enter a reason.')),Length(max=1000,message=_l('The reason is too long.')),clean_text])
    proof_confirmed = BooleanField(_l('I checked the proof of actual work'))
    confirm = BooleanField(_l('I confirm the decision and amounts'),validators=[DataRequired(message=_l('Please confirm to continue.'))])


def review_form(rows):
    fields = {}
    for row in rows:
        fields["restore_"+row.id.hex] = StringField(gettext('Days approved to return'),validators=[Optional(),Length(max=12,message=gettext('Enter a valid amount.'))])
        fields["proof_"+row.id.hex] = StringField(gettext('Reference for the proof checked'),validators=[Optional(),Length(max=1000,message=gettext('The description is too long.')),clean_text])
    return type("PeriodDecisionForm",(CancellationDecisionForm,),fields)()


def summary(item,cancel):
    by_id = {s.id:s for s in item.segments}
    result = []
    now = now_utc()
    for row in records.segments(cancel.id):
        segment = by_id.get(row.leave_segment_id)
        if segment is None: abort(409)
        original,deducted,restored = cancellations.remaining(segment)
        result.append({"row":row,"segment":segment,"deducted":deducted,"restored":restored,
            "started":row.starts_at <= now,"needs_proof":row.starts_at <= now and row.requested_restore_days > 0,"remaining":deducted-restored,"attendance":records.attendance_record(item.requester_id,segment.work_date)})
    return result


def register_routes(blueprint):
    from . import load, revision, errors

    @blueprint.route("/<uuid:key>/cancel",methods=["GET","POST"])
    @roles_required("employee","team_leader")
    @errors
    def request_cancellation(key):
        item = load(key,own=True)
        if item.status not in ("approved","partially_cancelled"): abort(409)
        now = now_utc()
        segments = cancellations.active_segments(item)
        future = bool(segments) and all(s.starts_at > now for s in segments)
        form = CancellationForm()
        form.selection.choices = [SelectChoice("all",gettext('All remaining periods, excluding previously cancelled parts'))]+[
            SelectChoice(str(s.id),gettext("%(date)s — %(start)s to %(end)s", date=s.work_date,
                                         start=display_time(s.starts_at), end=display_time(s.ends_at))) for s in segments]
        status = 422 if request.method == "POST" else 200
        if request.method == "GET":
            form.revision.data = str(item.revision)
            form.mode.data = "whole" if future else "advanced"
        mode = form.mode.data or "advanced"  # Preserve existing submissions without the new field.
        if mode == "whole" and future:
            form.selection.data = "all"
            for field in (form.starts_at, form.ends_at, form.requested_days, form.evidence):
                field.data = ""
        valid = validate(form)
        if mode not in ("whole", "advanced") or (mode == "whole" and not future):
            form.mode.errors = [gettext('This leave has started. Use the detailed form and provide proof for days worked.')]
            valid = False
        if valid:
            try:
                cancel = cancellations.request(current_user.id,session["session_version"],key,revision(form.revision.data),
                    form.selection.data,form.starts_at.data or "",form.ends_at.data or "",form.requested_days.data,
                    form.evidence.data or "",form.reason.data,now)
            except (cancellations.services.LeaveError, AttendanceError) as error:
                if error.status not in (400,409,422): raise
                records.rollback()
                status = error.status
                field = "reason"
                if form.selection.data == "all" and (form.starts_at.data or form.ends_at.data):
                    message = gettext('Select a single day for partial times, or clear both times to cancel all periods.')
                    for name in ("selection","starts_at","ends_at"):
                        form[name].errors = list(form[name].errors) + [message]
                else:
                    message = error.message
                    mapped = {
                        gettext('Enter both start and end times for the cancellation.'): 'starts_at',
                        gettext('Cancellation must be within the original leave period, to the nearest minute.'): 'starts_at',
                        gettext('The days requested exceed the remaining deduction. Hourly leave cannot return days.'): 'requested_days',
                        gettext('Enter between zero and one day, with up to four decimal places.'): 'requested_days',
                        gettext('Describe or reference proof of work for the past period. Work is not assumed automatically.'): 'evidence',
                    }
                    field = "starts_at" if isinstance(error, AttendanceError) else mapped.get(message, field)
                    # Keep every service error visible even when its field cannot be inferred.
                    form[field].errors = list(form[field].errors) + [message]
            else:
                flash(gettext('Cancellation sent for review. Days return only after approval.'),"success")
                return redirect(url_for("leave.cancellation_detail",key=cancel.id))
        return render_template("leave/cancel.html",form=form,item=item,balances=balance_rows(item),future=future,
                               segments=segments,cancellations=records.requests(item.id)),status

    def load_cancellation(key):
        cancel = records.get(key)
        if cancel is None: abort(404)
        item = load(cancel.leave_request_id)
        if cancel.beneficiary_id != item.requester_id: abort(409)
        return item,cancel

    @blueprint.get("/cancellations/<uuid:key>")
    @roles_required("employee","team_leader","director")
    @errors
    def cancellation_detail(key):
        item,cancel = load_cancellation(key)
        form = None
        if cancel.status == "pending" and can_decide_leave_or_balance(current_user, item.requester):
            rows = records.segments(cancel.id)
            form = review_form(rows)
            form.revision.data = str(item.revision)
            for row in rows:
                form["restore_"+row.id.hex].data = str(row.requested_restore_days)
                form["proof_"+row.id.hex].data = row.evidence_notes or ""
        return render_template("leave/cancellation.html",item=item,cancel=cancel,periods=summary(item,cancel),
                               form=form,balances=balance_rows(item),cancellations=records.requests(item.id))

    @blueprint.route("/cancellations/<uuid:key>/decision",methods=["GET","POST"])
    @roles_required("team_leader","director")
    @errors
    def cancellation_decision(key):
        item,cancel = load_cancellation(key)
        if not can_decide_leave_or_balance(current_user,item.requester): abort(403)
        if cancel.status != "pending": abort(409)
        rows = records.segments(cancel.id)
        form = review_form(rows)
        if request.method == "GET":
            form.revision.data = str(item.revision)
            for row in rows:
                form["restore_"+row.id.hex].data = str(row.requested_restore_days)
                form["proof_"+row.id.hex].data = row.evidence_notes or ""
        if validate(form):
            try:
                cancellations.decide(current_user.id,session["session_version"],key,revision(form.revision.data),form.decision.data,
                    {str(r.id):form["restore_"+r.id.hex].data for r in rows},
                    {str(r.id):form["proof_"+r.id.hex].data or "" for r in rows},form.proof_confirmed.data,
                    form.reason.data,now_utc())
            except (cancellations.services.LeaveError, AttendanceError) as error:
                if error.status not in (400,409,422): raise
                records.rollback()
                fields = [form.reason]
                if error.message == gettext('Proof of actual work is required. The reviewer must confirm they checked it.'):
                    fields = [form.proof_confirmed] + [form["proof_"+r.id.hex] for r in rows if r.starts_at <= now_utc()]
                elif error.message in (gettext('The days to return exceed the request or remaining deduction. Hourly leave cannot return days.'), gettext('Enter between zero and one day, with up to four decimal places.')):
                    fields = [form["restore_"+r.id.hex] for r in rows]
                for field in fields:
                    field.errors = list(field.errors) + [error.message]
                return render_template("leave/cancellation.html",item=item,cancel=cancel,periods=summary(item,cancel),
                    form=form,balances=balance_rows(item),cancellations=records.requests(item.id)),error.status
            flash(gettext('The cancellation decision and balance changes were saved.'),"success")
            return redirect(url_for("leave.cancellation_detail",key=key))
        return render_template("leave/cancellation.html",item=item,cancel=cancel,periods=summary(item,cancel),
                               form=form,balances=balance_rows(item),cancellations=records.requests(item.id)),422 if request.method == "POST" else 200
