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
from app.attendance.rules import now_utc, display_time
from app.permissions import roles_required, can_decide_leave_or_balance
from . import cancellations, cancellation_store as records


class CancellationForm(FlaskForm):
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
    for row in records.segments(cancel.id):
        segment = by_id.get(row.leave_segment_id)
        if segment is None: abort(409)
        original,deducted,restored = cancellations.remaining(segment)
        result.append({"row":row,"segment":segment,"deducted":deducted,"restored":restored,
            "remaining":deducted-restored,"attendance":records.attendance_record(item.requester_id,segment.work_date)})
    return result


def register_routes(blueprint):
    from . import load, revision, errors

    @blueprint.route("/<uuid:key>/cancel",methods=["GET","POST"])
    @roles_required("employee","team_leader")
    @errors
    def request_cancellation(key):
        item = load(key,own=True)
        if item.status not in ("approved","partially_cancelled"): abort(409)
        form = CancellationForm()
        form.selection.choices = [SelectChoice("all",gettext('All remaining periods, excluding previously cancelled parts'))]+[
            SelectChoice(str(s.id),gettext("%(date)s — %(start)s to %(end)s", date=s.work_date,
                                         start=display_time(s.starts_at), end=display_time(s.ends_at)))
            for s in cancellations.active_segments(item)]
        if request.method == "GET": form.revision.data = str(item.revision)
        if validate(form):
            cancel = cancellations.request(current_user.id,session["session_version"],key,revision(form.revision.data),
                form.selection.data,form.starts_at.data or "",form.ends_at.data or "",form.requested_days.data,
                form.evidence.data or "",form.reason.data,now_utc())
            flash(gettext('Cancellation was requested. The authorized reviewer will decide any days to return.'),"success")
            return redirect(url_for("leave.cancellation_detail",key=cancel.id))
        return render_template("leave/cancel.html",form=form,item=item),422 if request.method == "POST" else 200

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
        return render_template("leave/cancellation.html",item=item,cancel=cancel,periods=summary(item,cancel),form=None)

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
            cancellations.decide(current_user.id,session["session_version"],key,revision(form.revision.data),form.decision.data,
                {str(r.id):form["restore_"+r.id.hex].data for r in rows},
                {str(r.id):form["proof_"+r.id.hex].data or "" for r in rows},form.proof_confirmed.data,
                form.reason.data,now_utc())
            flash(gettext('The cancellation decision and balance changes were saved.'),"success")
            return redirect(url_for("leave.cancellation_detail",key=key))
        return render_template("leave/cancellation.html",item=item,cancel=cancel,periods=summary(item,cancel),form=form),422 if request.method == "POST" else 200
