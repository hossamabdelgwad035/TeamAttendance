"""Effective calendars and immutable attendance evidence."""
import sqlalchemy as sa
from app.extensions import db
from .base import Entity, Operation, JSON, choice, reference, reason_required, timestamp


class ScheduleRule(Entity, db.Model):
    __tablename__ = "schedule_rules"
    effective_from = db.Column(sa.Date, nullable=False, unique=True)
    start_local = db.Column(sa.Time, nullable=False, server_default=sa.text("TIME '10:00'"))
    end_local = db.Column(sa.Time, nullable=False)
    timezone_name = db.Column(sa.String(40), nullable=False, server_default="Africa/Cairo")
    grace_minutes = db.Column(sa.SmallInteger, nullable=False, server_default="15")
    created_by_id = reference("users")
    reason = db.Column(sa.Text, nullable=False)
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    __table_args__ = (
        sa.CheckConstraint("start_local = TIME '10:00'", name="start_at_ten"),
        sa.CheckConstraint("end_local IN (TIME '16:00', TIME '18:00')", name="end_allowed"),
        sa.CheckConstraint("timezone_name = 'Africa/Cairo'", name="cairo_timezone"),
        sa.CheckConstraint("grace_minutes = 15", name="grace_fifteen"),
        reason_required(),
    )


class Holiday(Entity, db.Model):
    __tablename__ = "holidays"
    holiday_date = db.Column(sa.Date, nullable=False, unique=True)
    name = db.Column(sa.Text, nullable=False)
    is_active = db.Column(sa.Boolean, nullable=False, server_default=sa.true())
    created_by_id = reference("users")
    updated_at = timestamp(default=True)
    reason = db.Column(sa.Text, nullable=False)
    __table_args__ = (reason_required(),)


class Workday(Entity, db.Model):
    __tablename__ = "workdays"
    work_date = db.Column(sa.Date, nullable=False, unique=True)
    schedule_rule_id = reference("schedule_rules")
    holiday_id = reference("holidays", nullable=True)
    kind = db.Column(sa.String(30), nullable=False)
    is_working_day = db.Column(sa.Boolean, nullable=False)
    start_local = db.Column(sa.Time, nullable=True)
    end_local = db.Column(sa.Time, nullable=True)
    starts_at = timestamp(nullable=True)
    ends_at = timestamp(nullable=True)
    scheduled_minutes = db.Column(sa.Integer, nullable=False)
    revision = db.Column(sa.Integer, nullable=False, server_default="1")
    history = db.Column(JSON, nullable=False, default=list, server_default=sa.text("'[]'"))
    changed_by_id = reference("users")
    reason = db.Column(sa.Text, nullable=False)
    updated_at = timestamp(default=True)
    schedule_rule = db.relationship("ScheduleRule")
    holiday = db.relationship("Holiday")
    __table_args__ = (
        choice("kind", ["normal", "weekly_off", "holiday", "exceptional_workday"], "kind_allowed"),
        sa.CheckConstraint("revision > 0", name="positive_revision"),
        sa.CheckConstraint("(NOT is_working_day AND scheduled_minutes = 0 AND starts_at IS NULL AND ends_at IS NULL AND start_local IS NULL AND end_local IS NULL) OR (is_working_day AND starts_at IS NOT NULL AND ends_at IS NOT NULL AND ends_at > starts_at AND start_local IS NOT NULL AND end_local IS NOT NULL AND start_local = TIME '10:00' AND ((end_local = TIME '16:00' AND scheduled_minutes = 360) OR (end_local = TIME '18:00' AND scheduled_minutes = 480)))", name="working_period"),
        reason_required(),
        sa.UniqueConstraint("id", "work_date", name="uq_workdays_id_date"),
    )


class AttendanceRecord(Entity, db.Model):
    __tablename__ = "attendance_records"
    user_id = reference("users")
    workday_id = db.Column(sa.Uuid(as_uuid=True), nullable=False)
    work_date = db.Column(sa.Date, nullable=False)
    schedule_snapshot = db.Column(JSON, nullable=False)
    scheduled_start_at = timestamp()
    scheduled_end_at = timestamp()
    auto_checkout_due_at = timestamp()
    check_in_at = timestamp(nullable=True)
    check_out_at = timestamp(nullable=True)
    checkout_source = db.Column(sa.String(30), nullable=True)
    status = db.Column(sa.String(30), nullable=False)
    review_status = db.Column(sa.String(20), nullable=False, server_default="not_required")
    reviewed_by_id = reference("users", nullable=True)
    reviewed_at = timestamp(nullable=True)
    review_reason = db.Column(sa.Text, nullable=True)
    revision = db.Column(sa.Integer, nullable=False, server_default="1")
    correction_history = db.Column(JSON, nullable=False, default=list, server_default=sa.text("'[]'"))
    updated_at = timestamp(default=True)
    retain_until = db.Column(sa.DateTime(timezone=True), nullable=False)
    user = db.relationship("User", foreign_keys=[user_id])
    workday = db.relationship("Workday")
    events = db.relationship("AttendanceEvent", back_populates="attendance", passive_deletes="all")
    __table_args__ = (
        sa.ForeignKeyConstraint(["workday_id", "work_date"], ["team_attendance.workdays.id", "team_attendance.workdays.work_date"], name="fk_attendance_workday_date", ondelete="RESTRICT"),
        sa.UniqueConstraint("user_id", "work_date", name="uq_attendance_user_date"),
        choice("status", ["needs_review", "open", "completed", "confirmed_absent", "excused", "voided"], "status_allowed"),
        choice("review_status", ["not_required", "pending", "resolved"], "review_status_allowed"),
        choice("checkout_source", ["self_service", "manual", "system_auto_checkout"], "checkout_source_allowed"),
        sa.CheckConstraint("revision > 0", name="positive_revision"),
        sa.CheckConstraint("scheduled_end_at > scheduled_start_at AND auto_checkout_due_at = scheduled_end_at + interval '12 hours'", name="auto_checkout_deadline"),
        sa.CheckConstraint("check_out_at IS NULL OR (check_in_at IS NOT NULL AND check_out_at >= check_in_at)", name="checkout_after_checkin"),
        sa.CheckConstraint("(check_out_at IS NULL) = (checkout_source IS NULL)", name="checkout_source_present"),
        sa.CheckConstraint("status <> 'open' OR (check_in_at IS NOT NULL AND check_out_at IS NULL)", name="open_period"),
        sa.CheckConstraint("status <> 'completed' OR (check_in_at IS NOT NULL AND check_out_at IS NOT NULL)", name="completed_period"),
        sa.CheckConstraint("review_status <> 'resolved' OR (reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND review_reason IS NOT NULL AND length(trim(review_reason)) > 0)", name="review_evidence"),
        sa.Index("uq_attendance_one_open", "user_id", unique=True, postgresql_where=sa.text("status = 'open'")),
        sa.Index("ix_attendance_work_date", "work_date"),
        sa.Index("ix_attendance_auto_checkout_queue", "auto_checkout_due_at", postgresql_where=sa.text("status = 'open'")),
        sa.Index("ix_attendance_retention", "retain_until"),
    )


class AttendanceEvent(Entity, Operation, db.Model):
    __tablename__ = "attendance_events"
    attendance_id = reference("attendance_records")
    event_type = db.Column(sa.String(20), nullable=False)
    source = db.Column(sa.String(30), nullable=False)
    effective_at = timestamp()
    processed_at = timestamp(default=True)
    latitude = db.Column(sa.Numeric(9, 6), nullable=True)
    longitude = db.Column(sa.Numeric(9, 6), nullable=True)
    reported_accuracy_m = db.Column(sa.Numeric(12, 3), nullable=True)
    location_captured_at = timestamp(nullable=True)
    actor_id = reference("users", nullable=True)
    reason = db.Column(sa.Text, nullable=True)
    attendance = db.relationship("AttendanceRecord", back_populates="events")
    actor = db.relationship("User", foreign_keys=[actor_id])
    __table_args__ = (
        sa.UniqueConstraint("attendance_id", "event_type", name="uq_attendance_events_record_type"),
        choice("event_type", ["check_in", "check_out"], "event_type_allowed"),
        choice("source", ["self_service", "manual", "system_auto_checkout"], "source_allowed"),
        sa.CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_range"),
        sa.CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_range"),
        sa.CheckConstraint("reported_accuracy_m >= 0", name="accuracy_nonnegative"),
        sa.CheckConstraint("(latitude IS NULL AND longitude IS NULL AND reported_accuracy_m IS NULL AND location_captured_at IS NULL) OR (latitude IS NOT NULL AND longitude IS NOT NULL AND reported_accuracy_m IS NOT NULL AND location_captured_at IS NOT NULL)", name="gps_complete"),
        sa.CheckConstraint("source <> 'self_service' OR (actor_id IS NOT NULL AND latitude IS NOT NULL AND longitude IS NOT NULL AND reported_accuracy_m IS NOT NULL AND location_captured_at IS NOT NULL)", name="self_service_gps"),
        sa.CheckConstraint("source <> 'manual' OR (actor_id IS NOT NULL AND reason IS NOT NULL AND length(trim(reason)) > 0)", name="manual_reason"),
        sa.CheckConstraint("source <> 'system_auto_checkout' OR (event_type = 'check_out' AND actor_id IS NULL AND latitude IS NULL AND longitude IS NULL AND reported_accuracy_m IS NULL AND location_captured_at IS NULL)", name="auto_no_fabricated_gps"),
    )
