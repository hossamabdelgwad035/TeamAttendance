"""Atomic approval/rejection using existing immutable ledger and role guards."""
from flask_babel import gettext, lazy_gettext as _l
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import uuid

from app.accounts.services import audit
from app.attendance.rules import CAIRO
from app.models import LeaveAccount, LeaveLedgerEntry
from app.permissions import can_decide_leave_or_balance
from . import services, store


def text_reason(value, required=False):
    if not isinstance(value, str):
        raise services.LeaveError(gettext('Enter a valid reason.'))
    value = value.strip()
    if (required and not value) or len(value) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise services.LeaveError(gettext('A valid reason is required for rejection or a negative balance.'))
    return value


def snapshot(item):
    return {**services.snapshot(item), "reviewed_by": str(item.reviewed_by_id) if item.reviewed_by_id else None,
        "reviewed_at": item.reviewed_at.isoformat() if item.reviewed_at else None,
        "decision_reason": item.decision_reason, "deducts_balance": item.policy_snapshot.get("deducts_balance"),
        "negative_approved_by": str(item.negative_balance_approved_by_id) if item.negative_balance_approved_by_id else None,
        "negative_reason": item.negative_balance_reason}


def current_segments(item):
    segments = sorted((s for s in item.segments if s.status == "pending"), key=lambda s: s.work_date)
    ids = item.policy_snapshot.get("current_segment_ids")
    if not segments or (ids is not None and set(ids) != {str(s.id) for s in segments}):
        raise services.LeaveError(gettext('The request periods need review.'), 409)
    if any(s.status not in ("pending", "withdrawn") for s in item.segments):
        raise services.LeaveError(gettext('Some request periods are already final and cannot be changed.'), 409)
    if any(s.user_id != item.requester_id or s.kind != item.kind for s in segments):
        raise services.LeaveError(gettext('The request period details do not match.'), 409)
    return segments


def revalidate(item, segments):
    """Approval checks timeliness at submission, not the later decision timestamp."""
    first, last = segments[0], segments[-1]
    payload = {"leave_type_id": str(item.leave_type_id), "kind": item.kind,
        "starts_on": first.work_date.isoformat(), "ends_on": last.work_date.isoformat(), "reason": item.reason or "",
        "start_time": first.starts_at.astimezone(CAIRO).strftime("%H:%M") if item.kind == "hourly" else "",
        "end_time": first.ends_at.astimezone(CAIRO).strftime("%H:%M") if item.kind == "hourly" else ""}
    leave_type, kind, _, proposed = services.prepare(payload, item.submitted_at)
    keys = ("workday_id", "work_date", "leave_year_id", "starts_at", "ends_at", "duration_minutes", "day_quantity", "schedule_snapshot")
    def comparison_value(key, value):
        if key != "schedule_snapshot" or not isinstance(value, dict):
            return value
        result = value.copy()
        for name in ("start", "end"):
            raw = result.get(name)
            if not isinstance(raw, str):
                continue
            try:
                instant = datetime.fromisoformat(raw)
            except ValueError:
                continue
            # Never infer a timezone for naive values or rewrite historical JSON.
            if instant.tzinfo is not None:
                result[name] = instant.astimezone(timezone.utc).isoformat()
        return result
    if len(proposed) != len(segments) or any(any(comparison_value(key, getattr(s, key)) != comparison_value(key, p[key])
            for key in keys) for s, p in zip(segments, proposed)):
        raise services.LeaveError(gettext('The calendar, schedule or leave year changed. Update and review the request first.'), 409)
    if store.pending_impacts(item.id):
        raise services.LeaveError(gettext('A settings change needs review before this request can be approved.'), 409)
    for segment in segments:
        years = store.years(segment.work_date)
        if len(years) != 1 or years[0].id != segment.leave_year_id or years[0].status != "open":
            raise services.LeaveError(gettext('An open leave year must cover each day before approval.'), 409)
    services.overlaps(item.requester_id, kind, proposed, item.id)
    return leave_type


def balance_rows(item):
    """Read-only per-year balances scoped by the authorized request route."""
    ids = item.policy_snapshot.get("current_segment_ids")
    segments = [s for s in item.segments if (str(s.id) in ids if ids is not None else s.status != "withdrawn")]
    rows = []
    for year in sorted({s.leave_year_id for s in segments}, key=str):
        matching = [s for s in segments if s.leave_year_id == year]
        days = store.balance(store.account(item.requester_id, item.leave_type_id, year))
        requested = len(matching) if item.kind == "full_day" and item.leave_type.deducts_balance else 0
        rows.append({"year_id": str(year), "days": days, "start": min(s.work_date for s in matching),
            "end": max(s.work_date for s in matching), "requested_days": requested,
            "projected_days": days - Decimal(requested) if item.status == "pending" else None})
    return rows


def decide(actor_id, version, key, revision, decision, reason, allow_negative, negative_reason, now):
    # Same global lock order as account, schedule, attendance and pending-leave writes.
    if store.lock_leader() is None:
        raise services.LeaveError(gettext('The active team leader could not be found. Contact your team leader.'), 409)
    actor = store.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.session_version != version or actor.role not in ("team_leader", "director"):
        raise services.LeaveError(gettext('Your permissions changed. Please sign in again.'), 403)
    # Read identity first, then lock beneficiary before the request, matching user-before-record ordering.
    initial = store.get_request(key)
    if initial is None:
        raise services.LeaveError(gettext('The request was not found.'), 404)
    requester_id = initial.requester_id
    beneficiary = store.lock_user(requester_id)
    item = store.get_request(key, lock=True)
    if not item or item.requester_id != requester_id or not beneficiary or not can_decide_leave_or_balance(actor, beneficiary):
        raise services.LeaveError(gettext('You cannot decide this request or approve your own leave.'), 403)
    if beneficiary.status != "active":
        raise services.LeaveError(gettext('The account is inactive. Review it before making a decision.'), 409)
    if item.status != "pending" or item.revision != revision:
        raise services.LeaveError(gettext('A decision was made or the request changed. Reload the page.'), 409)
    if decision not in ("approved", "rejected") or type(allow_negative) is not bool:
        raise services.LeaveError(gettext('Choose a valid decision.'))
    reason = text_reason(reason, required=decision == "rejected")
    negative_reason = text_reason(negative_reason, required=allow_negative)
    if decision == "rejected" and (allow_negative or negative_reason):
        raise services.LeaveError(gettext('Do not authorize a negative balance when rejecting a request.'))
    segments = current_segments(item)
    old, entries, effects = snapshot(item), [], []
    if decision == "approved":
        leave_type = revalidate(item, segments)
        if leave_type.requires_medical_document:
            from app.documents.services import require_valid
            require_valid(item,now)
        grouped = defaultdict(list)
        if item.kind == "full_day" and leave_type.deducts_balance:
            for segment in segments:
                grouped[segment.leave_year_id].append(segment)
        for year_id in sorted(grouped, key=str):
            account = store.account(beneficiary.id, leave_type.id, year_id, lock=True)
            if account is None:
                # An empty ledger has zero balance; this is not a grant or accrual.
                account = LeaveAccount(id=uuid.uuid4(), user_id=beneficiary.id, leave_type_id=leave_type.id, leave_year_id=year_id)
                store.add(account)
                store.flush()
            if account.summarized_at is not None or account.final_balance_days is not None:
                raise services.LeaveError(gettext('This leave account is closed or finalized. No deduction is allowed.'), 409)
            before = Decimal(store.balance(account))
            after = before - Decimal(len(grouped[year_id]))
            if after < 0 and not allow_negative:
                raise services.LeaveError(gettext('The balance is insufficient. An authorized reviewer must approve a negative balance and give a reason.'), 409)
            effects.append({"account_id": str(account.id), "year_id": str(year_id),
                "before_days": str(before), "deducted_days": len(grouped[year_id]), "after_days": str(after)})
            for segment in grouped[year_id]:
                entries.append(LeaveLedgerEntry(id=uuid.uuid4(), account_id=account.id, entry_type="deduction",
                    days_delta=Decimal(-1), leave_segment_id=segment.id, actor_id=actor.id,
                    reason=reason or "الموافقة على طلب الإجازة", effective_at=now,
                    operation_id=uuid.uuid5(item.operation_id, "deduction:" + str(segment.id))))
        if allow_negative and not any(Decimal(e["after_days"]) < 0 for e in effects):
            raise services.LeaveError(gettext('The balance is sufficient. Clear the negative balance approval.'))
        item.policy_snapshot = {**item.policy_snapshot, **services.policy(leave_type), "approval_balances": effects}
        item.attendance_review_required = item.attendance_review_required or services.attendance_review(
            beneficiary.id, item.kind, [{"work_date":segments[0].work_date,"starts_at":segments[0].starts_at}], now)
        if allow_negative:
            item.negative_balance_approved_by_id, item.negative_balance_approved_at = actor.id, now
            item.negative_balance_reason = negative_reason
    elif item.kind == "hourly" and any(s.ends_at <= now for s in segments):
        # Preserve a review case without inventing or rewriting an attendance session.
        item.attendance_review_required = True
    item.status, item.reviewed_by_id, item.reviewed_at = decision, actor.id, now
    item.decision_reason = reason or "الموافقة على طلب الإجازة"
    item.updated_at, item.revision = now, item.revision + 1
    for segment in segments:
        segment.status = decision
    # The ledger-source trigger must see the approved parent and segments first.
    store.flush()
    for entry in entries:
        store.add(entry)
    store.flush()
    new = {**snapshot(item), "balances": effects}
    audit(actor, "leave_request_" + decision, item.id, old, new, item.decision_reason, "leave_requests")
    if allow_negative:
        audit(actor, "leave_negative_balance_authorized", item.id, old, new, negative_reason, "leave_requests")
    from app.notifications.services import decision as notify_decision
    notify_decision(item,beneficiary,now)
    store.commit()
    return item
