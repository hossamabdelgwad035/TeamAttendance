"""Cancellation queries reuse existing schema, account locks and immutable ledger."""
from sqlalchemy import select, func
from app.extensions import db
from app.models import AttendanceRecord, LeaveCancellationRequest, LeaveCancellationSegment, LeaveLedgerEntry
from .store import add, flush, commit, rollback


def requests(key):
    return db.session.scalars(select(LeaveCancellationRequest).where(LeaveCancellationRequest.leave_request_id == key)
        .order_by(LeaveCancellationRequest.created_at.desc(),LeaveCancellationRequest.id)).all()


def get(key,lock=False):
    query = select(LeaveCancellationRequest).where(LeaveCancellationRequest.id == key)
    if lock: query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query)


def segments(key):
    return db.session.scalars(select(LeaveCancellationSegment).where(LeaveCancellationSegment.cancellation_id == key)
        .order_by(LeaveCancellationSegment.leave_segment_id)).all()


def approved_intervals(segment_id):
    return db.session.scalars(select(LeaveCancellationSegment).join(LeaveCancellationRequest).where(
        LeaveCancellationSegment.leave_segment_id == segment_id,LeaveCancellationRequest.status == "approved")
        .order_by(LeaveCancellationSegment.starts_at,LeaveCancellationSegment.ends_at)).all()


def deduction(segment_id,lock=False):
    query = select(LeaveLedgerEntry).where(LeaveLedgerEntry.leave_segment_id == segment_id,LeaveLedgerEntry.entry_type == "deduction")
    if lock: query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query)


def compensated(entry_id):
    # Every compensation counts, including other approved reversal/restoration sources.
    return db.session.scalar(select(func.coalesce(func.sum(func.abs(LeaveLedgerEntry.days_delta)),0))
        .where(LeaveLedgerEntry.reverses_entry_id == entry_id))


def attendance_record(user_id,day):
    return db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.user_id == user_id,
        AttendanceRecord.work_date == day))


def pending_for_requests(items, reviewer):
    """One bounded, unlocked read; caller supplies the current visible page."""
    from app.permissions import can_decide_leave_or_balance
    ids = [item.id for item in items if can_decide_leave_or_balance(reviewer, item.requester)]
    if not ids:
        return {}
    rows = db.session.scalars(select(LeaveCancellationRequest).where(
        LeaveCancellationRequest.leave_request_id.in_(ids), LeaveCancellationRequest.status == "pending")).all()
    return {row.leave_request_id: row.id for row in rows}


def restoration_totals(cancellations):
    """One unlocked aggregate for the already visible cancellation history."""
    ids = [row.id for row in cancellations]
    if not ids:
        return {}
    rows = db.session.execute(select(LeaveCancellationSegment.cancellation_id,
        func.sum(LeaveCancellationSegment.requested_restore_days),
        func.sum(LeaveCancellationSegment.approved_restore_days)).where(
        LeaveCancellationSegment.cancellation_id.in_(ids)).group_by(LeaveCancellationSegment.cancellation_id)).all()
    return {key: {"requested": requested, "approved": approved} for key, requested, approved in rows}
