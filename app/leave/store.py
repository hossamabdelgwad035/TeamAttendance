"""Leave queries; mutations acquire the shared leader lock before these queries."""
from datetime import timedelta
from sqlalchemy import select, func, text, cast, Text, and_, or_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.accounts.store import add, commit, flush, rollback, lock_leader
from app.auth.store import lock_user
from app.models import (AppSettings, LeaveAccount, LeaveImpactReview, LeaveLedgerEntry,
                        LeaveRequest, LeaveSegment, LeaveType, LeaveYear, LeaveCancellationRequest, User)

ACTIVE = ("pending", "approved", "partially_cancelled")


def types():
    return db.session.scalars(select(LeaveType).where(LeaveType.is_active.is_(True)).order_by(LeaveType.name)).all()


def leave_type(key):
    return db.session.scalar(select(LeaveType).where(LeaveType.id == key).with_for_update()
        .execution_options(populate_existing=True))


def years(day):
    return db.session.scalars(select(LeaveYear).where(LeaveYear.starts_on <= day,
        LeaveYear.ends_on >= day, LeaveYear.status != "closed").with_for_update()
        .execution_options(populate_existing=True)).all()


def get_request(key, lock=False):
    query = select(LeaveRequest).where(LeaveRequest.id == key)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query.options(selectinload(LeaveRequest.segments),
        selectinload(LeaveRequest.requester), selectinload(LeaveRequest.leave_type)))


def operation(key):
    return db.session.scalar(select(LeaveRequest).where(LeaveRequest.operation_id == key))


def active_segments(user_id):
    return db.session.scalars(select(LeaveSegment).join(LeaveRequest).where(
        LeaveSegment.user_id == user_id, LeaveSegment.status.in_(ACTIVE),
        LeaveRequest.status.in_(ACTIVE)).with_for_update(of=LeaveSegment)
        .execution_options(populate_existing=True)).all()


def listing(owner_id, page, reviewer=None):
    query = select(LeaveRequest)
    if owner_id is not None:
        query = query.where(LeaveRequest.requester_id == owner_id)
    count = db.session.scalar(select(func.count()).select_from(query.subquery()))
    ordering = []
    role = {"team_leader": "employee", "director": "team_leader"}.get(getattr(reviewer, "role", None))
    if role:
        pending = select(LeaveCancellationRequest.id).where(
            LeaveCancellationRequest.leave_request_id == LeaveRequest.id,
            LeaveCancellationRequest.status == "pending", LeaveRequest.requester_id != reviewer.id,
            LeaveRequest.requester_id.in_(select(User.id).where(User.role == role))).exists()
        ordering.append(pending.desc())
    rows = db.session.scalars(query.options(selectinload(LeaveRequest.requester),
        selectinload(LeaveRequest.leave_type), selectinload(LeaveRequest.segments)).order_by(*ordering, LeaveRequest.submitted_at.desc(), LeaveRequest.id)
        .offset((page - 1) * 20).limit(20)).all()
    return rows, count


def recent_leaves(owner_id, today):
    """Read the latest 15 original request periods, excluding superseded drafts."""
    snapshot = cast(LeaveRequest.policy_snapshot, JSONB)
    has_ids = snapshot.has_key("current_segment_ids")
    current = or_(
        and_(has_ids, snapshot["current_segment_ids"].has_key(cast(LeaveSegment.id, Text))),
        and_(~has_ids, or_(LeaveSegment.status != "withdrawn", LeaveRequest.status == "withdrawn")))
    periods = (select(LeaveRequest.id.label("request_id"),
        func.min(LeaveSegment.work_date).label("first_day"))
        .join(LeaveSegment, LeaveSegment.request_id == LeaveRequest.id)
        .where(current).group_by(LeaveRequest.id).subquery())
    query = (select(LeaveRequest).join(periods, periods.c.request_id == LeaveRequest.id)
        .where(periods.c.first_day >= today - timedelta(days=60)))
    if owner_id is not None:
        query = query.where(LeaveRequest.requester_id == owner_id)
    return db.session.scalars(query.options(selectinload(LeaveRequest.requester),
        selectinload(LeaveRequest.leave_type), selectinload(LeaveRequest.segments))
        .order_by(periods.c.first_day.desc(), LeaveRequest.id.desc()).limit(15)
        .execution_options(autoflush=False)).all()


def retention_months():
    settings = db.session.scalar(select(AppSettings).where(AppSettings.singleton.is_(True)))
    return settings.leave_retention_months if settings else 6


def defer_identity():
    # Only the reviewed 0002 constraint is deferred, never unrelated constraints.
    db.session.execute(text('SET CONSTRAINTS "team_attendance"."fk_leave_segments_request_identity" DEFERRED'))


def check_identity():
    db.session.execute(text('SET CONSTRAINTS "team_attendance"."fk_leave_segments_request_identity" IMMEDIATE'))


def pending_impacts(request_id):
    return db.session.scalar(select(LeaveImpactReview.id).where(LeaveImpactReview.request_id == request_id,
        LeaveImpactReview.status == "pending").limit(1)) is not None


def account(user_id, type_id, year_id, lock=False):
    query = select(LeaveAccount).where(LeaveAccount.user_id == user_id,
        LeaveAccount.leave_type_id == type_id, LeaveAccount.leave_year_id == year_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.session.scalar(query)


def balance(account):
    from decimal import Decimal
    if account is None:
        return Decimal(0)
    if account.summarized_at is not None:
        # Keep the original closing summary intact; only explicit later corrections
        # contribute after its watermark, so retained pre-close entries are not doubled.
        correction = db.session.scalar(select(func.coalesce(func.sum(LeaveLedgerEntry.days_delta),0)).where(
            LeaveLedgerEntry.account_id == account.id,LeaveLedgerEntry.effective_at > account.summarized_at))
        return account.final_balance_days + correction
    return db.session.scalar(select(func.coalesce(func.sum(LeaveLedgerEntry.days_delta), 0))
        .where(LeaveLedgerEntry.account_id == account.id))
