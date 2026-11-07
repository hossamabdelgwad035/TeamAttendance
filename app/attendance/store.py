"""Queries use existing schema; mutation lock ordering follows account management."""
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.auth.store import lock_user
from app.accounts.store import lock_leader, add, commit, flush, rollback
from app.extensions import db
from app.models import (AppSettings, AttendanceEvent, AttendanceRecord, Holiday, LeaveRequest,
                        LeaveSegment, ScheduleRule, User, Workday, LeaveCancellationRequest, LeaveCancellationSegment)


def day(day_date):
    return db.session.scalar(select(Workday).where(Workday.work_date == day_date))


def rule(day_date):
    return db.session.scalar(select(ScheduleRule).where(ScheduleRule.effective_from <= day_date)
                             .order_by(ScheduleRule.effective_from.desc()).limit(1))


def holiday(day_date):
    return db.session.scalar(select(Holiday).where(Holiday.holiday_date == day_date, Holiday.is_active.is_(True)))


def record(user_id, day_date):
    return db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.user_id == user_id,
                             AttendanceRecord.work_date == day_date).with_for_update()
                             .execution_options(populate_existing=True))


def open_record(user_id):
    return db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.user_id == user_id,
                             AttendanceRecord.status == "open").with_for_update()
                             .execution_options(populate_existing=True))


def event(record_id, event_type):
    return db.session.scalar(select(AttendanceEvent).where(AttendanceEvent.attendance_id == record_id,
                                                         AttendanceEvent.event_type == event_type))


def records_for_day(day_id):
    return db.session.scalars(select(AttendanceRecord).where(AttendanceRecord.workday_id == day_id)
                              .with_for_update().execution_options(populate_existing=True)).all()


def due_records(now):
    return db.session.scalars(select(AttendanceRecord).where(AttendanceRecord.status == "open",
        AttendanceRecord.check_out_at.is_(None), AttendanceRecord.auto_checkout_due_at <= now)
        .with_for_update().execution_options(populate_existing=True)).all()


def participants():
    return db.session.scalars(select(User).where(User.status == "active", User.role.in_(("employee", "team_leader")))
                              .order_by(User.id)).all()


def approved_full_leave(user_id, day_date):
    # Partial cancellations need review; an hourly period never excuses a whole missing day.
    return db.session.scalar(select(LeaveSegment.id).join(LeaveRequest, LeaveSegment.request_id == LeaveRequest.id)
        .where(LeaveSegment.user_id == user_id, LeaveSegment.work_date == day_date,
               LeaveSegment.kind == "full_day", LeaveSegment.status == "approved",
               LeaveRequest.status.in_(("approved", "partially_cancelled"))).limit(1)) is not None


def affected_leaves(day_id):
    return db.session.scalars(select(LeaveRequest).join(LeaveSegment, LeaveSegment.request_id == LeaveRequest.id)
        .where(LeaveSegment.workday_id == day_id, LeaveSegment.status.in_(("pending", "approved", "partially_cancelled")),
               LeaveRequest.status.in_(("pending", "approved", "partially_cancelled")))
        .options(selectinload(LeaveRequest.segments)).distinct()).all()


def retention_months():
    settings = db.session.scalar(select(AppSettings).where(AppSettings.singleton.is_(True)))
    return settings.attendance_retention_months if settings else 6


def list_records(start, end, owner_id=None):
    statement = select(AttendanceRecord).where(AttendanceRecord.work_date.between(start, end))
    if owner_id is not None:
        statement = statement.where(AttendanceRecord.user_id == owner_id)
    return db.session.scalars(statement.options(selectinload(AttendanceRecord.user), selectinload(AttendanceRecord.events))
                              .order_by(AttendanceRecord.work_date.desc(), AttendanceRecord.user_id)).all()


def get_record(record_id):
    return db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.id == record_id)
                              .options(selectinload(AttendanceRecord.events), selectinload(AttendanceRecord.user)))


def find_open(user_id):
    return db.session.scalar(select(AttendanceRecord).where(AttendanceRecord.user_id == user_id,
                                                           AttendanceRecord.status == "open"))


def review_users():
    return db.session.scalars(select(User).where(User.role.in_(("employee", "team_leader")),
        User.status.in_(("active", "disabled"))).order_by(User.display_name, User.id)).all()


def dashboard_data(start, end):
    """Seven SELECTs, column projections only: no GPS, lazy loads, flushes or row locks."""
    from types import SimpleNamespace
    active = select(User.id).where(User.status == "active", User.role.in_(("employee", "team_leader")))
    approved = ("approved", "partially_cancelled")
    def read(query):
        return [SimpleNamespace(**row) for row in db.session.execute(query).mappings()]
    with db.session.no_autoflush:
        people = read(select(User.id, User.display_name, User.role, User.status, User.created_at, User.disabled_at)
                      .where(User.id.in_(active)))
        records = read(select(AttendanceRecord.user_id, AttendanceRecord.work_date, AttendanceRecord.check_in_at,
            AttendanceRecord.check_out_at, AttendanceRecord.scheduled_start_at, AttendanceRecord.status,
            AttendanceRecord.review_status, AttendanceRecord.checkout_source).where(
                AttendanceRecord.work_date.between(start, end), AttendanceRecord.user_id.in_(active)))
        days = read(select(Workday.work_date, Workday.is_working_day, Workday.starts_at, Workday.ends_at, Workday.kind)
                    .where(Workday.work_date.between(start, end)))
        schedules = read(select(ScheduleRule.effective_from, ScheduleRule.end_local)
                         .where(ScheduleRule.effective_from <= end))
        holidays = read(select(Holiday.holiday_date, Holiday.is_active).where(
            Holiday.holiday_date.between(start, end), Holiday.is_active.is_(True)))
        leaves = read(select(LeaveSegment.id, LeaveSegment.user_id, LeaveSegment.work_date, LeaveSegment.kind,
            LeaveSegment.status, LeaveSegment.starts_at, LeaveSegment.ends_at,
            LeaveRequest.attendance_review_required.label("leave_review_required"))
            .join(LeaveRequest, LeaveRequest.id == LeaveSegment.request_id).where(
                LeaveSegment.work_date.between(start, end), LeaveSegment.user_id.in_(active),
                LeaveSegment.status.in_(approved), LeaveRequest.status.in_(approved)))
        cancelled = read(select(LeaveCancellationSegment.leave_segment_id, LeaveCancellationSegment.starts_at,
            LeaveCancellationSegment.ends_at).join(LeaveCancellationRequest,
                LeaveCancellationRequest.id == LeaveCancellationSegment.cancellation_id)
            .join(LeaveSegment, LeaveSegment.id == LeaveCancellationSegment.leave_segment_id)
            .where(LeaveCancellationRequest.status == "approved", LeaveSegment.work_date.between(start, end),
                   LeaveSegment.user_id.in_(active), LeaveSegment.status.in_(approved)))
    return {"participants": people, "records": records, "workdays": days, "schedules": schedules,
            "holidays": holidays, "segments": leaves, "cancellations": cancelled}
