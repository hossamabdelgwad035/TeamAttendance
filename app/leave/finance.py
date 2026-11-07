"""Audited manual adjustments, historical impact reviews and non-destructive years."""
from flask_babel import gettext, lazy_gettext
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from datetime import timedelta
import hashlib
import json
import uuid

from app.accounts.services import audit
from app.attendance.rules import work_date
from app.models import LeaveYear, LeaveAccount, LeaveBalanceAdjustment, LeaveLedgerEntry, LeaveImpactReview
from app.permissions import can_decide_leave_or_balance
from . import store, services, finance_store as records
from .decisions import text_reason


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()


def year_basis(year):
    return {"id":str(year.id),"code":year.code,"starts_on":year.starts_on.isoformat(),
        "ends_on":year.ends_on.isoformat(),"status":year.status,"reason":year.reason}


def year_state(year):
    return digest({"basis":year_basis(year),"operations":[str(key) for key in records.year_audits(year.id)]})


def account_state(account):
    return digest({"account":str(account.id),"year":year_state(records.year(account.leave_year_id)),
        "summary":account.final_balance_days,"summarized_at":account.summarized_at,
        "entries":[(str(e.id),str(e.days_delta)) for e in records.entries(account.id)],
        "adjustments":[(str(a.id),a.status,str(a.days_delta)) for a in records.adjustments(account.id)]})


def adjustment_state(adjustment):
    return digest({"id":str(adjustment.id),"status":adjustment.status,"days":adjustment.days_delta,
        "reason":adjustment.reason,"account":account_state(records.account(adjustment.account_id))})


def impact_state(review,item):
    return digest({"id":str(review.id),"status":review.status,"old":review.old_basis,"new":review.proposed_basis,
        "revision":item.revision,"accounts":[account_state(a) for a in records.accounts(item.requester_id)]})


def close_state(year):
    return digest({"year":year_state(year),"accounts":[account_state(a) for a in records.accounts(year_id=year.id)],
        "blockers":records.blockers(year.id)})


def amount(value):
    try:
        if isinstance(value,(float,bool)): raise ValueError
        result = Decimal(value)
        if not result.is_finite() or result.copy_abs()>Decimal("99999999.9999") or result.as_tuple().exponent < -4:
            raise ValueError
        return result
    except (ValueError,TypeError,InvalidOperation):
        raise services.LeaveError(gettext('Enter a valid number of days with up to four decimal places. Values are not rounded automatically.')) from None


def authorize(actor_id,version,roles=("team_leader","director")):
    if store.lock_leader() is None: raise services.LeaveError(gettext('The team leader could not be found.'),409)
    actor = store.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.role not in roles or actor.session_version != version:
        raise services.LeaveError(gettext('Your permissions changed. Sign in again.'),403)
    return actor


def expect(actual,expected):
    if actual != expected: raise services.LeaveError(gettext('The data changed. Reload the form before continuing.'),409)


def check_year(account,allow_closed=False):
    year = records.year(account.leave_year_id,True)
    if year is None or year.status == "planned": raise services.LeaveError(gettext('Open the leave year before changing balances.'),409)
    if year.status == "closed":
        if not allow_closed or account.summarized_at is None or account.final_balance_days is None:
            raise services.LeaveError(gettext('This year is closed. An authorized closed-year correction is required; balances cannot move to another year.'),409)
    elif account.summarized_at is not None or account.final_balance_days is not None:
        raise services.LeaveError(gettext('The balance account and year summary do not match. Review them first.'),409)
    return year


def write_adjustment(actor,beneficiary,account,row,reason,negative,allow_closed,now,impact_id=None):
    if type(negative) is not bool or type(allow_closed) is not bool: raise services.LeaveError(gettext('The approval details are invalid.'))
    if not can_decide_leave_or_balance(actor,beneficiary): raise services.LeaveError(gettext('You cannot approve changes to your own balance or another unauthorized account.'),403)
    year = check_year(account,allow_closed)
    before = Decimal(store.balance(account))
    after = before+row.days_delta
    if abs(after)>Decimal("99999999.9999"): raise services.LeaveError(gettext('The resulting balance is too large.'))
    if after < 0 and negative is not True: raise services.LeaveError(gettext('A negative balance needs explicit approval and a reason.'),409)
    row.status,row.reviewed_by_id,row.reviewed_at,row.decision_reason = "approved",actor.id,now,reason
    records.flush()
    effective = max(now,account.summarized_at+timedelta(microseconds=1)) if year.status == "closed" else now
    entry = LeaveLedgerEntry(id=uuid.uuid4(),account_id=account.id,entry_type="adjustment",days_delta=row.days_delta,
        adjustment_id=row.id,impact_review_id=impact_id,actor_id=actor.id,reason=row.reason,effective_at=effective,
        created_at=now,operation_id=uuid.uuid5(row.operation_id,"balance-entry"))
    records.add(entry)
    if year.status == "closed":
        deadline = records.retention_deadline(effective)
        year.ledger_retain_until = max(year.ledger_retain_until,deadline)
        account.ledger_retain_until = max(account.ledger_retain_until,deadline)
    audit(actor,"closed_year_balance_corrected" if year.status == "closed" else "leave_balance_adjusted",row.id,
        {"balance_days":str(before)}, {"balance_days":str(after),"days_delta":str(row.days_delta),
            "account_id":str(account.id),"year_id":str(year.id),"entry_id":str(entry.id),"adjustment_id":str(row.id),
            "actor_id":str(actor.id),"at":now.isoformat(),"negative_authorized":bool(negative)},reason,"leave_balance_adjustments")
    return entry


def propose(actor_id,version,user_id,type_id,year_id,delta,reason,reference,expected,operation_id,negative,closed,now):
    actor = authorize(actor_id,version)
    beneficiary = store.lock_user(user_id)
    own_leader = beneficiary and actor.id == beneficiary.id and actor.role == "team_leader"
    if not beneficiary or beneficiary.role not in ("employee","team_leader") or (not own_leader and not can_decide_leave_or_balance(actor,beneficiary)):
        raise services.LeaveError(gettext('You cannot change this balance.'),403)
    year = records.year(year_id,True)
    leave_type = store.leave_type(type_id)
    if not year or not leave_type or not leave_type.is_active: raise services.LeaveError(gettext('The leave year or leave type is unavailable.'),409)
    account = store.account(user_id,type_id,year_id,lock=True)
    expect(account_state(account) if account else digest({"year":year_basis(year),"user":str(user_id),"type":str(type_id)}),expected)
    if records.operation(operation_id): raise services.LeaveError(gettext('This change has already been submitted.'),409)
    if account is None:
        if year.status != "open": raise services.LeaveError(gettext('Open the leave year before creating a balance account.'),409)
        account = LeaveAccount(id=uuid.uuid4(),user_id=user_id,leave_type_id=type_id,leave_year_id=year_id)
        records.add(account); records.flush()
    check_year(account,closed)
    delta = amount(delta)
    if delta == 0: raise services.LeaveError(gettext('Enter a non-zero number of days.'))
    reason,reference = text_reason(reason,True),text_reason(reference,True)
    combined = reason+" — المرجع: "+reference
    row = LeaveBalanceAdjustment(id=uuid.uuid4(),account_id=account.id,beneficiary_id=user_id,days_delta=delta,
        status="pending",requested_by_id=actor.id,reason=combined,operation_id=operation_id,created_at=now)
    records.add(row)
    audit(actor,"leave_balance_adjustment_requested",row.id,None,{"account_id":str(account.id),"days_delta":str(delta),
        "reference":reference,"status":"pending"},reason,"leave_balance_adjustments")
    if not own_leader: write_adjustment(actor,beneficiary,account,row,combined,negative,closed,now)
    records.commit()
    return row


def decide_adjustment(actor_id,version,key,expected,decision,reason,negative,closed,now):
    actor = authorize(actor_id,version)
    initial = records.adjustment(key)
    if initial is None: raise services.LeaveError(gettext('The balance change was not found.'),404)
    account_id,beneficiary_id = initial.account_id,initial.beneficiary_id
    beneficiary = store.lock_user(beneficiary_id)
    initial_account = records.account(account_id)
    if initial_account: records.year(initial_account.leave_year_id,True)
    account = records.account(account_id,True)
    row = records.adjustment(key,True)
    if not beneficiary or not account or not row or row.account_id != account_id or row.beneficiary_id != beneficiary_id or account.user_id != row.beneficiary_id or not can_decide_leave_or_balance(actor,beneficiary):
        raise services.LeaveError(gettext('You cannot decide this balance change.'),403)
    if row.status != "pending": raise services.LeaveError(gettext('A decision has already been made.'),409)
    expect(adjustment_state(row),expected)
    reason = text_reason(reason,True)
    if decision == "approved": write_adjustment(actor,beneficiary,account,row,reason,negative,closed,now)
    elif decision == "rejected":
        row.status,row.reviewed_by_id,row.reviewed_at,row.decision_reason = "rejected",actor.id,now,reason
    else: raise services.LeaveError(gettext('Choose a valid decision.'))
    audit(actor,"leave_balance_adjustment_"+decision,row.id,{"status":"pending"},{"status":row.status},reason,"leave_balance_adjustments")
    records.commit()
    return row


def configure_year(actor_id,version,key,expected,code,start,end,reason,now):
    actor = authorize(actor_id,version,("team_leader",))
    existing = records.year(key,True)
    expect(year_state(existing) if existing else digest([year_basis(y) for y in records.years()]),expected)
    reason = text_reason(reason,True)
    code = text_reason(code,True)
    if len(code)>40 or end<start: raise services.LeaveError(gettext('Check the leave year name and dates.'))
    if existing and existing.status == "closed": raise services.LeaveError(gettext('A closed leave year cannot be changed here.'),409)
    if any(y.id != key and not (end<y.starts_on or start>y.ends_on) for y in records.years()):
        raise services.LeaveError(gettext('These dates overlap another leave year, including a closed year.'),409)
    if not existing:
        year = LeaveYear(id=key,code=code,starts_on=start,ends_on=end,status="planned",reason=reason,created_by_id=actor.id,created_at=now)
        records.add(year)
        audit(actor,"leave_year_created",year.id,None,year_basis(year),reason,"leave_years")
    else:
        old = year_basis(existing)
        if (code,start,end) == (existing.code,existing.starts_on,existing.ends_on): raise services.LeaveError(gettext('The leave year settings have not changed.'),409)
        existing.code,existing.starts_on,existing.ends_on,existing.reason = code,start,end,reason
        new = year_basis(existing)
        for item in records.affected_requests(existing.id):
            # Persist original basis beyond the shorter audit-log retention window.
            item = store.get_request(item.id,lock=True)
            history = list(item.policy_snapshot.get("year_config_history",[]))
            history.append({"old":old,"new":new,"actor_id":str(actor.id),"at":now.isoformat(),"reason":reason})
            item.policy_snapshot = {**item.policy_snapshot,"year_config_history":history}
            selected = [s for s in item.segments if s.leave_year_id == existing.id and s.status != "withdrawn"]
            review = LeaveImpactReview(id=uuid.uuid4(),request_id=item.id,trigger_kind="leave_year_change",status="pending",
                old_basis={"year":old,"request_revision":item.revision},proposed_basis={"year":new},
                old_days=sum((s.day_quantity for s in selected),Decimal(0)),
                proposed_days=sum((s.day_quantity for s in selected if start<=s.work_date<=end),Decimal(0)),
                reason=reason,operation_id=uuid.uuid4(),created_at=now)
            records.add(review)
            item.attendance_review_required = True
            item.revision += 1
            item.updated_at = now
        audit(actor,"leave_year_configured",existing.id,old,new,reason,"leave_years")
    records.commit()
    return existing or year


def open_year(actor_id,version,key,expected,reason,now):
    actor = authorize(actor_id,version,("team_leader",))
    year = records.year(key,True)
    if not year or year.status != "planned": raise services.LeaveError(gettext('Only a planned leave year can be opened.'),409)
    expect(year_state(year),expected)
    reason = text_reason(reason,True)
    old = year_basis(year)
    year.status = "open"
    audit(actor,"leave_year_opened",year.id,old,{**year_basis(year),"automatic_grants":False,"carryover":False},reason,"leave_years")
    records.commit()


def close_year(actor_id,version,key,expected,reason,now):
    actor = authorize(actor_id,version,("team_leader",))
    for user_id in sorted({a.user_id for a in records.accounts(year_id=key)},key=str): store.lock_user(user_id)
    year = records.year(key,True)
    if not year or year.status != "open" or year.ends_on>=work_date(now):
        from app.i18n import date_text
        raise services.LeaveError(gettext("You can close a year only after its end date, %(date)s.", date=date_text(year.ends_on))
            if year else gettext('Only an open leave year whose end date has passed can be closed.'),409)
    expect(close_state(year),expected)
    if records.blockers(year.id): raise services.LeaveError(gettext('Finish pending requests, balance changes and reviews before closing the year.'),409)
    reason = text_reason(reason,True)
    deadline = records.retention_deadline(now)
    summaries = []
    for account in records.accounts(year_id=key,lock=True):
        if account.summarized_at is not None: raise services.LeaveError(gettext('This balance already has a year summary that needs review.'),409)
        if any(e.effective_at>now for e in records.entries(account.id)): raise services.LeaveError(gettext('A future-dated balance entry needs review before closing the year.'),409)
        balance = Decimal(store.balance(account))
        account.final_balance_days,account.summarized_at,account.ledger_retain_until = balance,now,deadline
        summaries.append({"account_id":str(account.id),"final_days":str(balance)})
    old = year_basis(year)
    year.status,year.closed_at,year.ledger_retain_until = "closed",now,deadline
    audit(actor,"leave_year_closed",year.id,old,{**year_basis(year),"summaries":summaries,"carryover":False,
        "ledger_retain_until":deadline.isoformat()},reason,"leave_years")
    records.commit()


def review_impact(actor_id,version,key,expected,choice,delta,reason,reference,negative,closed,now):
    actor = authorize(actor_id,version)
    initial = records.impact(key)
    if initial is None: raise services.LeaveError(gettext('The review was not found.'),404)
    request_id = initial.request_id
    original_request = store.get_request(request_id)
    if not original_request: raise services.LeaveError(gettext('The leave request was not found.'),404)
    beneficiary_id = original_request.requester_id
    beneficiary = store.lock_user(beneficiary_id)
    item = store.get_request(request_id,True)
    review = records.impact(key,True)
    if (not beneficiary or not item or item.requester_id != beneficiary_id or not review
            or review.request_id != request_id or not can_decide_leave_or_balance(actor,beneficiary)):
        raise services.LeaveError(gettext('You cannot review your own leave or another unauthorized request.'),403)
    if not review or review.status != "pending": raise services.LeaveError(gettext('This review has already been completed.'),409)
    expect(impact_state(review,item),expected)
    reason = text_reason(reason,True)
    if choice not in ("keep","adjust"): raise services.LeaveError(gettext('Choose whether to keep or adjust the balance.'))
    if choice == "adjust":
        delta = amount(delta)
        if not delta: raise services.LeaveError(gettext('Enter the number of days to add or deduct; it cannot be zero.'))
        year_info = review.old_basis.get("year")
        if not year_info: raise services.LeaveError(gettext('This review cannot adjust a specific year. Keep the balance as is, or use the separate balance adjustment page.'),409)
        year_id = uuid.UUID(year_info["id"])
        records.year(year_id,True)
        account = store.account(beneficiary.id,item.leave_type_id,year_id,True)
        if not account: raise services.LeaveError(gettext('The original balance account is missing. No replacement or transfer is allowed.'),409)
        reference = text_reason(reference,True)
        operation_id = uuid.uuid5(review.operation_id,"impact-adjustment")
        if records.operation(operation_id): raise services.LeaveError(gettext('A balance change already exists for this review.'),409)
        adjustment = LeaveBalanceAdjustment(id=uuid.uuid4(),account_id=account.id,beneficiary_id=beneficiary.id,days_delta=delta,
            status="pending",requested_by_id=actor.id,reason=reason+" — المرجع: "+reference,operation_id=operation_id,created_at=now)
        records.add(adjustment)
        write_adjustment(actor,beneficiary,account,adjustment,adjustment.reason,negative,closed,now,review.id)
    elif delta not in (None,"") and amount(delta) != 0: raise services.LeaveError(gettext('Keeping the balance as is does not add or deduct days.'))
    review.status = "rejected" if choice == "keep" else "accepted"
    review.reviewed_by_id,review.reviewed_at,review.reason = actor.id,now,reason
    decisions = list(item.policy_snapshot.get("year_basis_decisions",[]))
    decisions.append({"review_id":str(review.id),"old_basis":deepcopy(review.old_basis),"proposed_basis":deepcopy(review.proposed_basis),
        "choice":choice,"actor_id":str(actor.id),"at":now.isoformat(),"reason":reason})
    item.policy_snapshot = {**item.policy_snapshot,"year_basis_decisions":decisions}
    item.revision += 1
    item.updated_at = now
    # Do not clear attendance-review flags created by other phases.
    audit(actor,"leave_impact_reviewed",review.id,{"status":"pending"},{"status":review.status,"choice":choice,
        "request_revision":item.revision,"historical_periods_preserved":True},reason,"leave_impact_reviews")
    records.commit()


def historical_year_allowed(item,segment,year):
    if year is None or year.id != segment.leave_year_id or year.status != "open": return False
    if store.pending_impacts(item.id): return False
    if year.starts_on<=segment.work_date<=year.ends_on:
        matching = store.years(segment.work_date)
        return len(matching) == 1 and matching[0].id == year.id and matching[0].status == "open"
    for decision in item.policy_snapshot.get("year_basis_decisions",[]):
        basis = decision.get("old_basis",{}).get("year",{})
        if basis.get("id") == str(year.id) and basis.get("starts_on", "z")<=segment.work_date.isoformat()<=basis.get("ends_on", ""):
            return True
    return False
