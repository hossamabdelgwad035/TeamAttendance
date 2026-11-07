"""Arabic finance/year/review UI, explicit signed state and existing CSRF guards."""
from flask_babel import gettext, lazy_gettext as _l
import uuid
from flask import Blueprint, abort, current_app, request, session, render_template, redirect, url_for, flash
from flask_login import current_user
from flask_wtf import FlaskForm
from itsdangerous import URLSafeTimedSerializer, BadSignature
from wtforms import HiddenField, StringField, BooleanField, RadioField
from wtforms.validators import DataRequired, Optional, Length
from wtforms.fields import SelectChoice
from app.accounts import validate
from app.accounts.forms import ArabicSelectField, clean_text
from app.attendance.rules import now_utc, display_time, work_date
from app.i18n import leave_type_label
from app.permissions import roles_required, can_access_record, can_decide_leave_or_balance
from app.auth import store as auth_store
from . import finance, finance_store as records, store, services, errors, STATUS, leave_hours, leave_period
from .forms import ArabicDateField

balances = Blueprint("balances",__name__,url_prefix="/balances")


class ActionForm(FlaskForm):
    token = HiddenField(validators=[DataRequired(message=_l('Reload the form.'))])
    reason = StringField(_l('Reason'),validators=[DataRequired(message=_l('Enter a reason.')),Length(max=1000,message=_l('The reason is too long.')),clean_text])
    confirm = BooleanField(_l('I confirm the details'),validators=[DataRequired(message=_l('Please confirm to continue.'))])


class AdjustmentForm(ActionForm):
    direction = RadioField(_l("Action"), choices=[SelectChoice("add", _l("Add")),
                           SelectChoice("deduct", _l("Deduct"))], validators=[Optional()])
    days = StringField(_l('Days to add or deduct'),validators=[DataRequired(message=_l('Enter the number of days.')),Length(max=20,message=_l('Enter a valid amount.'))])
    reference = StringField(_l('Reason or reference (e.g. 2026 starting balance)'),validators=[DataRequired(message=_l('Enter a reason or reference.')),Length(max=1000),clean_text])
    negative = BooleanField(_l('Allow the balance to go negative'))
    closed = BooleanField(_l('Edit a closed year while keeping its original summary'))


class DecisionForm(ActionForm):
    decision = ArabicSelectField(_l('Decision'),choices=[SelectChoice("approved",_l('Approve')),SelectChoice("rejected",_l('Reject'))])
    negative = BooleanField(_l('Allow the balance to go negative'))
    closed = BooleanField(_l('I approve editing the closed year'))


class YearForm(ActionForm):
    code = StringField(_l('Leave year name'),validators=[DataRequired(message=_l('Enter the leave year name.')),Length(max=40),clean_text])
    starts_on = ArabicDateField(_l('Start date'),validators=[DataRequired(message=_l('Enter the date.'))])
    ends_on = ArabicDateField(_l('End date'),validators=[DataRequired(message=_l('Enter the date.'))])


class ImpactForm(ActionForm):
    choice = ArabicSelectField(_l('Decision'),choices=[SelectChoice("keep",_l('Keep balance as is')),SelectChoice("adjust",_l('Adjust balance'))])
    days = StringField(_l('Days to add or deduct if adjusting (signed amount)'),validators=[Optional(),Length(max=20)])
    reference = StringField(_l('Reason or reference for the change'),validators=[Optional(),Length(max=1000),clean_text])
    negative = BooleanField(_l('Allow the balance to go negative'))
    closed = BooleanField(_l('I approve editing the closed-year balance'))


def signer(): return URLSafeTimedSerializer(current_app.secret_key,salt="leave-finance-v1")


def issue(form,purpose,key,state):
    form.token.data = signer().dumps({"actor":str(current_user.id),"version":session["session_version"],
        "purpose":purpose,"key":str(key),"expected":state,"operation":str(uuid.uuid4())})


def read_token(form,purpose,key):
    try:
        data = signer().loads(form.token.data,max_age=3600)
        if (data["actor"] != str(current_user.id) or data["version"] != session["session_version"]
                or data["purpose"] != purpose or data["key"] != str(key)): raise ValueError
        return data["expected"],uuid.UUID(data["operation"])
    except (BadSignature,ValueError,TypeError,KeyError):
        raise services.LeaveError(gettext('This form expired or does not match the action. Reload it.'),400) from None


@balances.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@balances.context_processor
def labels():
    return {"finance_status":{"planned":_l('Planned'),"open":_l('Open'),"closed":_l('Closed'),"pending":_l('Pending'),
        "approved":_l('Approved'),"rejected":_l('Rejected'),"accepted":_l('Balance adjusted'),"withdrawn":_l('Withdrawn')},
        "impact_status":{"pending":_l("Awaiting decision"),
                         "accepted":_l("Balance adjusted"),
                         "rejected":_l("Kept as is")},
        "can_decide_balance":can_decide_leave_or_balance,"finance_time":display_time}


def load_account(key):
    account = records.account(key)
    if not account: abort(404)
    if not can_access_record(current_user,account.user_id): abort(403)
    return account


@balances.get("/")
@roles_required("employee","team_leader","director")
def index():
    owner = current_user.id if current_user.role == "employee" else None
    accounts = records.accounts(owner)
    years = records.years()
    year_map = {year.id: year for year in years}
    accounts = sorted(accounts, key=lambda a: (a.user.display_name.casefold(),
        year_map[a.leave_year_id].starts_on, str(leave_type_label(a.leave_type)), str(a.id)))
    today = work_date(now_utc())
    return render_template("finance/index.html",accounts=accounts,years=years,year_map=year_map,
        today=today, amounts={a.id:store.balance(a) for a in accounts},
        recent=store.recent_leaves(owner, today), leave_period=leave_period, leave_status=STATUS)


@balances.get("/accounts/<uuid:key>")
@roles_required("employee","team_leader","director")
def account_detail(key):
    account = load_account(key)
    try:
        taken_page = int(request.args.get("taken_page", "1"))
        if not 1 <= taken_page <= 1000000: raise ValueError
    except ValueError:
        abort(400)
    taken, taken_next = records.leaves_taken(account, taken_page)
    entries = records.entries(key)
    actors = {}
    for actor_id in {e.actor_id for e in entries if e.actor_id is not None}:
        user = auth_store.get_user(str(actor_id))
        actors[actor_id] = user.display_name if user else gettext('Historical account')
    return render_template("finance/account.html",account=account,year=records.year(account.leave_year_id),
        amount=store.balance(account),entries=entries,adjustments=records.adjustments(key),actors=actors,
        taken=taken, taken_page=taken_page, taken_next=taken_next, leave_status=STATUS, leave_hours=leave_hours)


@balances.route("/adjust",methods=["GET","POST"])
@roles_required("team_leader","director")
@errors
def adjust():
    users = [u for u in records.participants() if can_decide_leave_or_balance(current_user,u)
        or (current_user.role == "team_leader" and current_user.id == u.id)]
    types,years = store.types(),records.years()
    if request.method == "GET" and not request.args:
        return render_template("finance/select.html",users=users,types=types,years=years)
    try: user_id,type_id,year_id = (uuid.UUID(request.args[name]) for name in ("user_id","type_id","year_id"))
    except (KeyError,ValueError): abort(400)
    beneficiary = next((u for u in users if u.id == user_id),None)
    if not beneficiary: abort(403)
    year = next((y for y in years if y.id == year_id),None)
    leave_type = next((t for t in types if t.id == type_id),None)
    if not year or not leave_type: abort(404)
    key = f"{user_id}:{type_id}:{year_id}"
    account = store.account(user_id,type_id,year_id)
    form = AdjustmentForm()
    if request.method == "GET":
        form.direction.data = "add"
    if request.method == "GET": issue(form,"adjust",key,finance.account_state(account) if account else
        finance.digest({"year":finance.year_basis(year),"user":str(user_id),"type":str(type_id)}))
    if validate(form):
        expected,operation = read_token(form,"adjust",key)
        signed_days = form.days.data
        if form.direction.data:
            # Presentation conversion only; the existing service receives its signed amount.
            days = finance.amount(form.days.data)
            if days <= 0:
                raise services.LeaveError(gettext("Enter a positive number of days."))
            signed_days = str(days if form.direction.data == "add" else -days)
        try:
            row = finance.propose(current_user.id,session["session_version"],user_id,type_id,year_id,signed_days,
                form.reason.data,form.reference.data,expected,operation,form.negative.data,form.closed.data,now_utc())
        except services.LeaveError as error:
            # Add a next step only to the existing not-open-year errors; preserve their status and rollback.
            if year.status == "planned" and error.message in {
                gettext("Open the leave year before creating a balance account."),
                gettext("Open the leave year before changing balances."),
            }:
                open_url = url_for("balances.year_action", key=year.id, action="open") if current_user.role == "team_leader" else None
                store.rollback()
                return render_template("error.html",
                    message=gettext("This leave year isn't open yet. Open it first, then add days."),
                    action_url=open_url, action_label=gettext("Open this year")), error.status
            raise
        flash(gettext("The team leader balance change is awaiting the director's approval.") if row.status == "pending" else gettext('The balance change has been saved.'),"success")
        return redirect(url_for("balances.account_detail",key=row.account_id))
    return render_template("finance/form.html",form=form,title=gettext('Add or deduct days'),beneficiary=beneficiary,year=year,
        guidance=gettext("Choose Add or Deduct, enter the days and explain why. This changes the balance by that amount."),
        amount=store.balance(account)),422 if request.method == "POST" else 200


@balances.route("/adjustments/<uuid:key>/decision",methods=["GET","POST"])
@roles_required("team_leader","director")
@errors
def adjustment_decision(key):
    row = records.adjustment(key)
    if not row: abort(404)
    account = load_account(row.account_id)
    beneficiary = auth_store.get_user(str(row.beneficiary_id))
    if not beneficiary or not can_decide_leave_or_balance(current_user,beneficiary): abort(403)
    if row.status != "pending": abort(409)
    form = DecisionForm()
    if request.method == "GET": issue(form,"adjustment-decision",key,finance.adjustment_state(row))
    if validate(form):
        expected,_ = read_token(form,"adjustment-decision",key)
        finance.decide_adjustment(current_user.id,session["session_version"],key,expected,form.decision.data,
            form.reason.data,form.negative.data,form.closed.data,now_utc())
        flash(gettext('The balance change decision has been saved.'),"success")
        return redirect(url_for("balances.account_detail",key=account.id))
    return render_template("finance/form.html",form=form,title=gettext('Decide balance change'),beneficiary=beneficiary,
        year=records.year(account.leave_year_id),amount=store.balance(account),adjustment=row,
        guidance=gettext("Approve or reject this balance change. Earlier entries stay unchanged.")),422 if request.method == "POST" else 200


@balances.route("/years/new",methods=["GET","POST"])
@balances.route("/years/<uuid:key>/edit",methods=["GET","POST"])
@roles_required("team_leader")
@errors
def year_edit(key=None):
    year = records.year(key) if key else None
    if key and not year: abort(404)
    form = YearForm()
    if request.method == "GET":
        issue(form,"year-edit",key or "new",finance.year_state(year) if year else finance.digest([finance.year_basis(y) for y in records.years()]))
        if year: form.code.data,form.starts_on.data,form.ends_on.data = year.code,year.starts_on,year.ends_on
        else: form.reason.data = gettext("Start of leave year")
    if validate(form):
        expected,operation = read_token(form,"year-edit",key or "new")
        finance.configure_year(current_user.id,session["session_version"],key or operation,expected,form.code.data,
            form.starts_on.data,form.ends_on.data,form.reason.data,now_utc())
        if key is None:
            flash(gettext("Year created. Open it to start adding days."), "success")
            return redirect(url_for("balances.year_action", key=operation, action="open"))
        flash(gettext('The leave year was saved. Affected leave requests were flagged for review.'),"success")
        return redirect(url_for("balances.index"))
    return render_template("finance/form.html",form=form,title=gettext('Save changes') if key else gettext('Add year'),year=year,
        submit_label=gettext('Save changes') if key else gettext('Add year'),
        guidance=gettext("Change the dates or name. Affected approved leave will need review.") if key else
            gettext("Choose the year name and dates. Open it next, then add employee balances."),
        simple_confirmation=key is None),422 if request.method == "POST" else 200


@balances.route("/years/<uuid:key>/<action>",methods=["GET","POST"])
@roles_required("team_leader")
@errors
def year_action(key,action):
    if action not in ("open","close"): abort(404)
    year = records.year(key)
    if not year: abort(404)
    form = ActionForm()
    if request.method == "GET":
        issue(form,"year-"+action,key,finance.close_state(year) if action == "close" else finance.year_state(year))
        if action == "open": form.reason.data = gettext("Opening the leave year")
    if validate(form):
        expected,_ = read_token(form,"year-"+action,key)
        function = finance.close_year if action == "close" else finance.open_year
        function(current_user.id,session["session_version"],key,expected,form.reason.data,now_utc())
        flash(gettext('The year was closed. History was kept and no balance was carried over.') if action == "close" else gettext('The year is open. No days were granted or carried over automatically.'),"success")
        return redirect(url_for("balances.index"))
    return render_template("finance/form.html",form=form,title=gettext('Close year') if action == "close" else gettext('Open year'),year=year,
                           simple_confirmation=action == "open",
                           guidance=gettext("Opening lets you add balances; it does not grant days automatically.") if action == "open" else
                               gettext("Closing keeps the final balances and history. Nothing carries over to another year."),
                           submit_label=gettext("Open year") if action == "open" else gettext("Close year")),422 if request.method == "POST" else 200


@balances.get("/impacts")
@roles_required("employee","team_leader","director")
def impact_list():
    items = []
    for review in records.impacts():
        item = store.get_request(review.request_id)
        if item and can_access_record(current_user,item.requester_id): items.append((review,item))
    return render_template("finance/impacts.html",items=items)


@balances.route("/impacts/<uuid:key>",methods=["GET","POST"])
@roles_required("employee","team_leader","director")
@errors
def impact_detail(key):
    review = records.impact(key)
    if not review: abort(404)
    item = store.get_request(review.request_id)
    if not item or not can_access_record(current_user,item.requester_id): abort(403)
    can_decide = review.status == "pending" and can_decide_leave_or_balance(current_user,item.requester)
    if request.method == "POST" and not can_decide: abort(403)
    form = ImpactForm() if can_decide else None
    if form and request.method == "GET": issue(form,"impact",key,finance.impact_state(review,item))
    if form and validate(form):
        expected,_ = read_token(form,"impact",key)
        finance.review_impact(current_user.id,session["session_version"],key,expected,form.choice.data,form.days.data,
            form.reason.data,form.reference.data,form.negative.data,form.closed.data,now_utc())
        flash(gettext('The review was saved and the original records were kept.'),"success")
        return redirect(url_for("balances.impact_detail",key=key))
    return render_template("finance/impact.html",review=review,item=item,form=form),422 if request.method == "POST" else 200
