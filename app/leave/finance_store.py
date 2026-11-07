"""Explicit balance/year/review queries using the existing application schema."""
from sqlalchemy import select, func, literal, text, DateTime, exists
from sqlalchemy.orm import selectinload
from app.extensions import db
from app.models import (User, AuditLog, LeaveYear, LeaveAccount, LeaveBalanceAdjustment, LeaveLedgerEntry,
    LeaveImpactReview, LeaveRequest, LeaveSegment, LeaveCancellationRequest)
from .store import add, flush, commit, rollback


def years():
    return db.session.scalars(select(LeaveYear).order_by(LeaveYear.starts_on.desc(),LeaveYear.id)).all()


def year(key,lock=False):
    query = select(LeaveYear).where(LeaveYear.id == key)
    if lock: query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query)


def year_audits(key):
    # Tokens expire in one hour, well within the existing audit retention window.
    # Including immutable operation IDs also detects a configuration changed back to its old values.
    return db.session.scalars(select(AuditLog.operation_id).where(AuditLog.entity_type == "leave_years",
        AuditLog.entity_id == key).order_by(AuditLog.operation_id)).all()


def participants():
    return db.session.scalars(select(User).where(User.role.in_(("employee","team_leader")),
        User.status.in_(("active","disabled"))).order_by(User.display_name,User.id)).all()


def accounts(owner=None,year_id=None,lock=False):
    query = select(LeaveAccount)
    if owner is not None: query = query.where(LeaveAccount.user_id == owner)
    if year_id is not None: query = query.where(LeaveAccount.leave_year_id == year_id)
    if lock: query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalars(query.options(selectinload(LeaveAccount.user),selectinload(LeaveAccount.leave_type))
        .order_by(LeaveAccount.id)).all()


def account(key,lock=False):
    query = select(LeaveAccount).where(LeaveAccount.id == key)
    if lock: query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query.options(selectinload(LeaveAccount.user),selectinload(LeaveAccount.leave_type)))


def entries(key):
    return db.session.scalars(select(LeaveLedgerEntry).where(LeaveLedgerEntry.account_id == key)
        .order_by(LeaveLedgerEntry.effective_at,LeaveLedgerEntry.id)).all()


def leaves_taken(account, page=1):
    """One bounded, lock-free projection of this account's previously approved leave."""
    query = select(LeaveRequest.id, LeaveRequest.kind, LeaveRequest.status,
        func.min(LeaveSegment.work_date).label("starts_on"), func.max(LeaveSegment.work_date).label("ends_on"),
        func.min(LeaveSegment.starts_at).label("starts_at"), func.max(LeaveSegment.ends_at).label("ends_at"),
        func.sum(LeaveSegment.day_quantity).label("days"))\
        .join(LeaveSegment, LeaveSegment.request_id == LeaveRequest.id).where(
            LeaveRequest.requester_id == account.user_id, LeaveRequest.leave_type_id == account.leave_type_id,
            LeaveSegment.user_id == account.user_id, LeaveSegment.leave_year_id == account.leave_year_id,
            LeaveRequest.status.in_(("approved", "partially_cancelled", "cancelled")),
            LeaveSegment.status.in_(("approved", "partially_cancelled", "cancelled")))\
        .group_by(LeaveRequest.id, LeaveRequest.kind, LeaveRequest.status)\
        .order_by(func.min(LeaveSegment.work_date).desc(), LeaveRequest.id).offset((page - 1) * 20).limit(21)
    rows = db.session.execute(query.execution_options(autoflush=False)).mappings().all()
    return rows[:20], len(rows) > 20


def adjustments(account_id=None):
    query = select(LeaveBalanceAdjustment)
    if account_id is not None: query = query.where(LeaveBalanceAdjustment.account_id == account_id)
    return db.session.scalars(query.order_by(LeaveBalanceAdjustment.created_at.desc(),LeaveBalanceAdjustment.id)).all()


def adjustment(key,lock=False):
    query = select(LeaveBalanceAdjustment).where(LeaveBalanceAdjustment.id == key)
    if lock: query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query)


def operation(key):
    return db.session.scalar(select(LeaveBalanceAdjustment).where(LeaveBalanceAdjustment.operation_id == key))


def impacts():
    return db.session.scalars(select(LeaveImpactReview).order_by(LeaveImpactReview.created_at.desc(),LeaveImpactReview.id)).all()


def impact(key,lock=False):
    query = select(LeaveImpactReview).where(LeaveImpactReview.id == key)
    if lock: query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query)


def affected_requests(year_id):
    return db.session.scalars(select(LeaveRequest).join(LeaveSegment,LeaveSegment.request_id == LeaveRequest.id)
        .where(LeaveSegment.leave_year_id == year_id,LeaveRequest.status.in_(("approved","partially_cancelled","cancelled")))
        .options(selectinload(LeaveRequest.segments)).distinct().order_by(LeaveRequest.id)).all()


def blockers(year_id):
    request_ids = select(LeaveSegment.request_id).where(LeaveSegment.leave_year_id == year_id)
    account_ids = select(LeaveAccount.id).where(LeaveAccount.leave_year_id == year_id)
    return any(db.session.scalar(select(exists(query))) for query in (
        select(LeaveBalanceAdjustment.id).where(LeaveBalanceAdjustment.account_id.in_(account_ids),LeaveBalanceAdjustment.status == "pending"),
        select(LeaveImpactReview.id).where(LeaveImpactReview.request_id.in_(request_ids),LeaveImpactReview.status == "pending"),
        select(LeaveRequest.id).where(LeaveRequest.id.in_(request_ids),LeaveRequest.status == "pending"),
        select(LeaveCancellationRequest.id).where(LeaveCancellationRequest.leave_request_id.in_(request_ids),LeaveCancellationRequest.status == "pending")))


def retention_deadline(now):
    # Use the same server/session interval semantics as the existing check constraints.
    return db.session.scalar(select(literal(now,type_=DateTime(timezone=True))+text("interval '6 months'")))
