"""Approved-leave cancellation and bounded, append-only balance compensation."""
from flask_babel import gettext, lazy_gettext
from decimal import Decimal, InvalidOperation
import uuid

from app.accounts.services import audit
from app.attendance import store as attendance
from app.attendance.rules import local_input
from app.models import LeaveCancellationRequest, LeaveCancellationSegment, LeaveLedgerEntry
from app.permissions import can_decide_leave_or_balance
from . import services, store, cancellation_store as records
from .decisions import text_reason


def amount(value):
    try:
        if isinstance(value,(bool,float)): raise ValueError
        result = Decimal(value)
        if not result.is_finite() or not 0 <= result <= 1 or result.as_tuple().exponent < -4: raise ValueError
        return result
    except (ValueError,TypeError,InvalidOperation):
        raise services.LeaveError(gettext('Enter between zero and one day, with up to four decimal places.')) from None


def active_segments(item):
    ids = item.policy_snapshot.get("current_segment_ids")
    return sorted((s for s in item.segments if s.status in ("approved","partially_cancelled")
        and (ids is None or str(s.id) in ids)),key=lambda s:s.work_date)


def remaining(segment,lock=False):
    original = records.deduction(segment.id,lock)
    if original is None: return None,Decimal(0),Decimal(0)
    deducted,restored = -Decimal(original.days_delta),Decimal(records.compensated(original.id))
    if original.entry_type != "deduction" or not 0 < deducted <= 1 or restored < 0 or restored > deducted:
        raise services.LeaveError(gettext('The balance history does not match. Review it before deciding.'),409)
    return original,deducted,restored


def snapshot(item):
    return {"status":item.status,"revision":item.revision,"attendance_review_required":item.attendance_review_required,
        "segments":[{"id":str(s.id),"status":s.status} for s in item.segments]}


def disjoint(segment,start,end):
    if start < segment.starts_at or end > segment.ends_at or end <= start or start.second or start.microsecond or end.second or end.microsecond:
        raise services.LeaveError(gettext('Cancellation must be within the original leave period, to the nearest minute.'))
    for old in records.approved_intervals(segment.id):
        if start < old.ends_at and old.starts_at < end:
            raise services.LeaveError(gettext('This period overlaps an approved cancellation. Choose only the remaining time.'),409)


def request(actor_id,version,key,revision,selection,start_text,end_text,requested,evidence,reason,now):
    actor = services.authorize(actor_id,version)
    item = store.get_request(key,lock=True)
    if item is None: raise services.LeaveError(gettext('The request was not found.'),404)
    if item.requester_id != actor.id: raise services.LeaveError(gettext('You can only request cancellation of your own leave.'),403)
    if item.status not in ("approved","partially_cancelled") or item.revision != revision:
        raise services.LeaveError(gettext('The leave request changed. Reload the page.'),409)
    if any(c.status == "pending" for c in records.requests(item.id)):
        raise services.LeaveError(gettext('A cancellation request is already awaiting a decision.'),409)
    reason = text_reason(reason,True)
    evidence = text_reason(evidence)
    available = active_segments(item)
    selected = available if selection == "all" else [s for s in available if str(s.id) == selection]
    if not selected: raise services.LeaveError(gettext('Choose an approved leave period that can be cancelled.'))
    if selection == "all" and (start_text or end_text): raise services.LeaveError(gettext('Choose one day before entering partial cancellation times.'))
    if bool(start_text) != bool(end_text): raise services.LeaveError(gettext('Enter both start and end times for the cancellation.'))
    cancel = LeaveCancellationRequest(id=uuid.uuid4(),leave_request_id=item.id,beneficiary_id=actor.id,
        requested_by_id=actor.id,reason=reason,status="pending",operation_id=uuid.uuid4(),created_at=now)
    rows = []
    for segment in selected:
        start = local_input(start_text) if start_text else segment.starts_at
        end = local_input(end_text) if end_text else segment.ends_at
        disjoint(segment,start,end)
        original,deducted,restored = remaining(segment)
        maximum = deducted-restored
        days = maximum if requested in (None,"") else amount(requested)
        if days > maximum or (item.kind == "hourly" and days != 0):
            raise services.LeaveError(gettext('The days requested exceed the remaining deduction. Hourly leave cannot return days.'))
        if start <= now and days > 0 and not evidence:
            raise services.LeaveError(gettext('Describe or reference proof of work for the past period. Work is not assumed automatically.'))
        rows.append(LeaveCancellationSegment(id=uuid.uuid4(),cancellation_id=cancel.id,leave_segment_id=segment.id,
            starts_at=start,ends_at=end,requested_restore_days=days,evidence_notes=evidence or None,created_at=now))
    old = snapshot(item)
    item.revision += 1
    item.updated_at = now
    records.add(cancel)
    # Explicit ordering for the cancellation FK, independent of ORM relationships.
    records.flush()
    for row in rows: records.add(row)
    audit(actor,"leave_cancellation_requested",cancel.id,old,{"leave_request_id":str(item.id),"revision":item.revision,
        "periods":[{"segment_id":str(r.leave_segment_id),"start":r.starts_at.isoformat(),"end":r.ends_at.isoformat(),
            "requested_days":str(r.requested_restore_days)} for r in rows]},reason,"leave_cancellation_requests")
    from app.notifications.services import cancellation_requested
    cancellation_requested(item,actor,cancel,now)
    records.commit()
    return cancel


def coverage(segment,periods):
    cursor = segment.starts_at
    for start,end in sorted(periods):
        if start > cursor: return "partially_cancelled"
        cursor = max(cursor,end)
    return "cancelled" if cursor >= segment.ends_at else "partially_cancelled"


def decide(actor_id,version,key,revision,decision,values,proofs,proof_confirmed,reason,now):
    if store.lock_leader() is None: raise services.LeaveError(gettext('The team leader could not be found.'),409)
    actor = store.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.session_version != version or actor.role not in ("team_leader","director"):
        raise services.LeaveError(gettext('Your permissions changed. Sign in again before deciding.'),403)
    initial = records.get(key)
    if initial is None: raise services.LeaveError(gettext('The cancellation request was not found.'),404)
    beneficiary_id,request_id = initial.beneficiary_id,initial.leave_request_id
    beneficiary = store.lock_user(beneficiary_id)
    item = store.get_request(request_id,lock=True)
    cancel = records.get(key,lock=True)
    if not item or not cancel or cancel.beneficiary_id != beneficiary_id or cancel.requested_by_id != beneficiary_id or cancel.leave_request_id != request_id or item.requester_id != beneficiary_id:
        raise services.LeaveError(gettext('The cancellation details do not match the original request.'),409)
    if not beneficiary or not can_decide_leave_or_balance(actor,beneficiary):
        raise services.LeaveError(gettext("You cannot decide this employee's request or your own request."),403)
    if cancel.status != "pending" or item.status not in ("approved","partially_cancelled") or item.revision != revision:
        raise services.LeaveError(gettext('A decision was made or the request changed. Reload the page.'),409)
    if decision not in ("approved","rejected") or type(proof_confirmed) is not bool: raise services.LeaveError(gettext('Choose a valid decision.'))
    reason = text_reason(reason,True)
    rows = records.segments(cancel.id)
    if not rows or len({r.leave_segment_id for r in rows}) != len(rows):
        raise services.LeaveError(gettext('The cancellation periods need review.'),409)
    by_id = {s.id:s for s in active_segments(item)}
    old,entries,effects,planned_balances = snapshot(item),[],[],{}
    if decision == "approved":
        if set(values) != {str(r.id) for r in rows} or set(proofs) != set(values):
            raise services.LeaveError(gettext('The reviewed periods do not match the request.'))
        for row in sorted(rows,key=lambda r:str(r.leave_segment_id)):
            segment = by_id.get(row.leave_segment_id)
            if not segment: raise services.LeaveError(gettext('This leave period can no longer be cancelled.'),409)
            disjoint(segment,row.starts_at,row.ends_at)
            original,deducted,restored = remaining(segment)
            account = None
            if original is not None:
                account = store.account(beneficiary_id,item.leave_type_id,segment.leave_year_id,lock=True)
                if not account or account.id != original.account_id: raise services.LeaveError(gettext('The original deduction account does not match.'),409)
                original,deducted,restored = remaining(segment,True)
            days = amount(values[str(row.id)])
            evidence = text_reason(proofs[str(row.id)])
            if days > row.requested_restore_days or days > deducted-restored or (item.kind == "hourly" and days != 0):
                raise services.LeaveError(gettext('The days to return exceed the request or remaining deduction. Hourly leave cannot return days.'),409)
            if days and row.starts_at <= now and (not evidence or proof_confirmed is not True):
                raise services.LeaveError(gettext('Proof of actual work is required. The reviewer must confirm they checked it.'))
            if days:
                from .finance import historical_year_allowed
                from .finance_store import year as get_year
                year = get_year(segment.leave_year_id,True)
                if not historical_year_allowed(item,segment,year) or account.summarized_at is not None or account.final_balance_days is not None:
                    raise services.LeaveError(gettext('Returning days requires the original account and an open year with no final summary. Do not move days to another year.'),409)
                before = planned_balances.get(account.id,Decimal(store.balance(account)))
                planned_balances[account.id] = before+days
                effects.append({"segment_id":str(segment.id),"original_deduction_id":str(original.id),"deducted_days":str(deducted),
                    "restored_now":str(days),"restored_total":str(restored+days),"remaining_days":str(deducted-restored-days),
                    "balance_before":str(before),"balance_after":str(before+days),"actor_id":str(actor.id),"at":now.isoformat(),"reason":reason})
                entries.append(LeaveLedgerEntry(id=uuid.uuid4(),account_id=account.id,entry_type="restoration",days_delta=days,
                    leave_segment_id=segment.id,cancellation_segment_id=row.id,reverses_entry_id=original.id,
                    actor_id=actor.id,reason=reason,effective_at=now,operation_id=uuid.uuid5(cancel.operation_id,"restoration:"+str(row.id))))
            else:
                effects.append({"segment_id":str(segment.id),"original_deduction_id":str(original.id) if original else None,
                    "deducted_days":str(deducted),"restored_now":"0","restored_total":str(restored),"remaining_days":str(deducted-restored),
                    "actor_id":str(actor.id),"at":now.isoformat(),"reason":reason})
            row.approved_restore_days,row.decision_reason = days,reason
            if evidence:
                row.evidence_notes = (row.evidence_notes or "")+"\nمراجعة الدليل: "+evidence+"\nتحقق المراجع من العمل الفعلي: "+("نعم" if proof_confirmed else "لا")
            effects[-1]["proof_verified"] = bool(proof_confirmed and evidence)
            periods = [(p.starts_at,p.ends_at) for p in records.approved_intervals(segment.id)]
            segment.status = coverage(segment,periods+[(row.starts_at,row.ends_at)])
            # Never rewrite check-in/check-out, GPS, schedule or attendance status.
            attendance_record = attendance.record(beneficiary_id,segment.work_date)
            if attendance_record is not None:
                old_review = {"review_status":attendance_record.review_status,"revision":attendance_record.revision}
                attendance_record.review_status = "pending"
                attendance_record.revision += 1
                attendance_record.updated_at = now
                audit(actor,"attendance_leave_cancellation_review",attendance_record.id,old_review,
                    {"review_status":"pending","revision":attendance_record.revision},reason,"attendance_records")
                item.attendance_review_required = True
            if row.starts_at <= now: item.attendance_review_required = True
        current = [s for s in item.segments if s.status != "withdrawn"]
        item.status = "cancelled" if all(s.status == "cancelled" for s in current) else "partially_cancelled"
    cancel.status,cancel.reviewed_by_id,cancel.reviewed_at,cancel.decision_reason = decision,actor.id,now,reason
    item.revision += 1
    item.updated_at = now
    # The existing restoration trigger requires approved cancellation metadata first.
    records.flush()
    for entry in entries: records.add(entry)
    records.flush()
    audit(actor,"leave_cancellation_"+decision,cancel.id,{"cancellation_status":"pending",**old},
        {"cancellation_status":decision,**snapshot(item),"restorations":effects},reason,"leave_cancellation_requests")
    for effect in effects:
        if Decimal(effect["restored_now"]) > 0:
            audit(actor,"leave_partial_restoration" if Decimal(effect["remaining_days"]) > 0 else "leave_balance_restored",
                cancel.id,None,effect,reason,"leave_cancellation_requests")
    from app.notifications.services import emit
    emit(beneficiary,item,"leave_cancellation_"+decision,now,event_key=cancel.id)
    records.commit()
    return cancel
