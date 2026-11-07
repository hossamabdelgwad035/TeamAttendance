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
