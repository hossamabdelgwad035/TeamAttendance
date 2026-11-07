"""Leave requests, day-based balances, and immutable accounting references."""
import sqlalchemy as sa
from .base import Entity, Operation, JSON, DAYS, choice, reference, reason_required, timestamp
from app.extensions import db


class LeaveType(Entity, db.Model):
    __tablename__ = "leave_types"
    code = db.Column(sa.String(40), nullable=False, unique=True)
    name = db.Column(sa.Text, nullable=False)
    deducts_balance = db.Column(sa.Boolean, nullable=False, server_default=sa.true())
    is_sick = db.Column(sa.Boolean, nullable=False, server_default=sa.false())
    is_annual = db.Column(sa.Boolean, nullable=False, server_default=sa.false())
    requires_medical_document = db.Column(sa.Boolean, nullable=False, server_default=sa.false())
    is_active = db.Column(sa.Boolean, nullable=False, server_default=sa.true())
    created_by_id = reference("users")
    updated_at = timestamp(default=True)
    __table_args__ = (
        sa.CheckConstraint("length(trim(code)) > 0 AND length(trim(name)) > 0", name="nonblank_labels"),
        sa.CheckConstraint("NOT (is_sick AND is_annual)", name="distinct_categories"),
    )


class LeaveYear(Entity, db.Model):
    __tablename__ = "leave_years"
    code = db.Column(sa.String(40), nullable=False, unique=True)
    starts_on = db.Column(sa.Date, nullable=False)
    ends_on = db.Column(sa.Date, nullable=False)
    status = db.Column(sa.String(20), nullable=False, server_default="planned")
    closed_at = timestamp(nullable=True)
    ledger_retain_until = timestamp(nullable=True)
    created_by_id = reference("users")
    reason = db.Column(sa.Text, nullable=False)
    __table_args__ = (
        choice("status", ["planned", "open", "closed"], "status_allowed"),
        sa.CheckConstraint("ends_on >= starts_on", name="valid_dates"),
        sa.CheckConstraint("(status <> 'closed' AND closed_at IS NULL AND ledger_retain_until IS NULL) OR (status = 'closed' AND closed_at IS NOT NULL AND ledger_retain_until IS NOT NULL AND ledger_retain_until >= closed_at + interval '6 months')", name="closed_year_retention"),
        reason_required(),
    )


class LeaveRequest(Entity, Operation, db.Model):
    __tablename__ = "leave_requests"
    requester_id = reference("users")
    leave_type_id = reference("leave_types")
    kind = db.Column(sa.String(20), nullable=False)
    status = db.Column(sa.String(20), nullable=False, server_default="pending")
    revision = db.Column(sa.Integer, nullable=False, server_default="1")
    reason = db.Column(sa.Text, nullable=True)
    policy_snapshot = db.Column(JSON, nullable=False)
    submitted_at = timestamp(default=True)
    updated_at = timestamp(default=True)
    reviewed_by_id = reference("users", nullable=True)
    reviewed_at = timestamp(nullable=True)
    decision_reason = db.Column(sa.Text, nullable=True)
    late_submission_approved_by_id = reference("users", nullable=True)
    late_submission_reason = db.Column(sa.Text, nullable=True)
    late_submission_approved_at = timestamp(nullable=True)
    negative_balance_approved_by_id = reference("users", nullable=True)
    negative_balance_reason = db.Column(sa.Text, nullable=True)
    negative_balance_approved_at = timestamp(nullable=True)
    attendance_review_required = db.Column(sa.Boolean, nullable=False, server_default=sa.false())
    retain_until = timestamp()
    requester = db.relationship("User", foreign_keys=[requester_id])
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])
    leave_type = db.relationship("LeaveType")
    segments = db.relationship("LeaveSegment", back_populates="request", passive_deletes="all")
    __table_args__ = (
        choice("kind", ["full_day", "hourly"], "kind_allowed"),
        choice("status", ["pending", "approved", "rejected", "withdrawn", "partially_cancelled", "cancelled"], "status_allowed"),
        sa.CheckConstraint("revision > 0", name="positive_revision"),
        sa.CheckConstraint("reviewed_by_id IS NULL OR reviewed_by_id <> requester_id", name="no_self_approval"),
        sa.CheckConstraint("negative_balance_approved_by_id IS NULL OR negative_balance_approved_by_id <> requester_id", name="no_self_negative_approval"),
        sa.CheckConstraint("late_submission_approved_by_id IS NULL OR late_submission_approved_by_id <> requester_id", name="no_self_exception_approval"),
        sa.CheckConstraint("(reviewed_by_id IS NULL AND reviewed_at IS NULL AND decision_reason IS NULL) OR (reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND decision_reason IS NOT NULL AND length(trim(decision_reason)) > 0)", name="complete_decision"),
        sa.CheckConstraint("status NOT IN ('approved','rejected','partially_cancelled','cancelled') OR reviewed_by_id IS NOT NULL", name="final_decision_present"),
        sa.CheckConstraint("(negative_balance_approved_by_id IS NULL AND negative_balance_reason IS NULL AND negative_balance_approved_at IS NULL) OR (negative_balance_approved_by_id IS NOT NULL AND negative_balance_reason IS NOT NULL AND length(trim(negative_balance_reason)) > 0 AND negative_balance_approved_at IS NOT NULL)", name="negative_approval_evidence"),
        sa.CheckConstraint("(late_submission_approved_by_id IS NULL AND late_submission_reason IS NULL AND late_submission_approved_at IS NULL) OR (late_submission_approved_by_id IS NOT NULL AND late_submission_reason IS NOT NULL AND length(trim(late_submission_reason)) > 0 AND late_submission_approved_at IS NOT NULL)", name="late_approval_evidence"),
        sa.UniqueConstraint("id", "requester_id", name="uq_leave_requests_id_requester"),
        sa.UniqueConstraint("id", "requester_id", "kind", name="uq_leave_requests_identity_kind"),
        sa.Index("ix_leave_requests_requester_time", "requester_id", "submitted_at"),
        sa.Index("ix_leave_requests_queue", "status", "submitted_at"),
        sa.Index("ix_leave_requests_retention", "retain_until"),
    )


class LeaveSegment(Entity, db.Model):
    __tablename__ = "leave_segments"
    request_id = db.Column(sa.Uuid(as_uuid=True), nullable=False)
    user_id = reference("users")
    kind = db.Column(sa.String(20), nullable=False)
    workday_id = db.Column(sa.Uuid(as_uuid=True), nullable=False)
    work_date = db.Column(sa.Date, nullable=False)
    leave_year_id = reference("leave_years")
    starts_at = timestamp()
    ends_at = timestamp()
    duration_minutes = db.Column(sa.Integer, nullable=False)
    day_quantity = db.Column(DAYS, nullable=False)
    schedule_snapshot = db.Column(JSON, nullable=False)
    status = db.Column(sa.String(20), nullable=False, server_default="pending")
    request = db.relationship("LeaveRequest", back_populates="segments")
    workday = db.relationship("Workday")
    leave_year = db.relationship("LeaveYear")
    __table_args__ = (
        sa.ForeignKeyConstraint(["request_id", "user_id", "kind"], ["team_attendance.leave_requests.id", "team_attendance.leave_requests.requester_id", "team_attendance.leave_requests.kind"], name="fk_leave_segments_request_identity", ondelete="RESTRICT", deferrable=True, initially="IMMEDIATE"),
        sa.ForeignKeyConstraint(["workday_id", "work_date"], ["team_attendance.workdays.id", "team_attendance.workdays.work_date"], name="fk_leave_segments_workday_date", ondelete="RESTRICT"),
        sa.UniqueConstraint("request_id", "work_date", name="uq_leave_segments_request_date"),
        choice("kind", ["full_day", "hourly"], "kind_allowed"),
        choice("status", ["pending", "approved", "rejected", "withdrawn", "partially_cancelled", "cancelled"], "status_allowed"),
        sa.CheckConstraint("ends_at > starts_at AND duration_minutes > 0", name="positive_period"),
        sa.CheckConstraint("ends_at = starts_at + duration_minutes * interval '1 minute'", name="duration_matches_period"),
        sa.CheckConstraint("extract(second FROM starts_at) = 0 AND extract(second FROM ends_at) = 0", name="minute_precision"),
        sa.CheckConstraint("(kind = 'full_day' AND day_quantity = 1 AND duration_minutes IN (360,480)) OR (kind = 'hourly' AND day_quantity = 0 AND duration_minutes >= 60)", name="day_or_hourly_units"),
        sa.Index("uq_leave_segments_one_active_hourly_day", "user_id", "work_date", unique=True, postgresql_where=sa.text("kind = 'hourly' AND status IN ('pending','approved','partially_cancelled')")),
        sa.Index("ix_leave_segments_overlap", "user_id", "starts_at", "ends_at"),
    )


class LeaveAccount(Entity, db.Model):
    __tablename__ = "leave_accounts"
    user_id = reference("users")
    leave_type_id = reference("leave_types")
    leave_year_id = reference("leave_years")
    final_balance_days = db.Column(DAYS, nullable=True)
    summarized_at = timestamp(nullable=True)
    ledger_retain_until = timestamp(nullable=True)
    user = db.relationship("User", foreign_keys=[user_id])
    leave_type = db.relationship("LeaveType")
    leave_year = db.relationship("LeaveYear")
    __table_args__ = (
        sa.UniqueConstraint("id", "user_id", name="uq_leave_accounts_id_user"),
        sa.UniqueConstraint("user_id", "leave_type_id", "leave_year_id", name="uq_leave_accounts_user_type_year"),
        sa.CheckConstraint("final_balance_days IS NULL OR final_balance_days BETWEEN -99999999.9999 AND 99999999.9999", name="finite_summary_days"),
        sa.CheckConstraint("(final_balance_days IS NULL AND summarized_at IS NULL AND ledger_retain_until IS NULL) OR (final_balance_days IS NOT NULL AND summarized_at IS NOT NULL AND ledger_retain_until IS NOT NULL AND ledger_retain_until >= summarized_at + interval '6 months')", name="summary_retention"),
    )


class LeaveBalanceAdjustment(Entity, Operation, db.Model):
    __tablename__ = "leave_balance_adjustments"
    account_id = db.Column(sa.Uuid(as_uuid=True), nullable=False)
    beneficiary_id = reference("users")
    days_delta = db.Column(DAYS, nullable=False)
    status = db.Column(sa.String(20), nullable=False, server_default="pending")
    requested_by_id = reference("users")
    reviewed_by_id = reference("users", nullable=True)
    reviewed_at = timestamp(nullable=True)
    reason = db.Column(sa.Text, nullable=False)
    decision_reason = db.Column(sa.Text, nullable=True)
    account = db.relationship("LeaveAccount")
    beneficiary = db.relationship("User", foreign_keys=[beneficiary_id], viewonly=True)
    __table_args__ = (
        sa.ForeignKeyConstraint(["account_id", "beneficiary_id"], ["team_attendance.leave_accounts.id", "team_attendance.leave_accounts.user_id"], name="fk_balance_adjustment_account_owner", ondelete="RESTRICT"),
        choice("status", ["pending", "approved", "rejected", "withdrawn"], "status_allowed"),
        sa.CheckConstraint("days_delta BETWEEN -99999999.9999 AND 99999999.9999", name="finite_days"),
        sa.CheckConstraint("days_delta <> 0", name="nonzero_adjustment"),
        sa.CheckConstraint("reviewed_by_id IS NULL OR reviewed_by_id <> beneficiary_id", name="no_self_balance_approval"),
        sa.CheckConstraint("status NOT IN ('approved','rejected') OR (reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND decision_reason IS NOT NULL AND length(trim(decision_reason)) > 0)", name="decision_evidence"),
        reason_required(),
        sa.Index("ix_balance_adjustments_queue", "status", "created_at"),
    )


class LeaveCancellationRequest(Entity, Operation, db.Model):
    __tablename__ = "leave_cancellation_requests"
    leave_request_id = db.Column(sa.Uuid(as_uuid=True), nullable=False)
    beneficiary_id = reference("users")
    requested_by_id = reference("users")
    reason = db.Column(sa.Text, nullable=False)
    status = db.Column(sa.String(20), nullable=False, server_default="pending")
    reviewed_by_id = reference("users", nullable=True)
    reviewed_at = timestamp(nullable=True)
    decision_reason = db.Column(sa.Text, nullable=True)
    leave_request = db.relationship("LeaveRequest")
    __table_args__ = (
        choice("status", ["pending", "approved", "rejected", "withdrawn"], "status_allowed"),
        sa.ForeignKeyConstraint(["leave_request_id", "beneficiary_id"], ["team_attendance.leave_requests.id", "team_attendance.leave_requests.requester_id"], name="fk_cancellation_request_owner", ondelete="RESTRICT"),
        sa.CheckConstraint("reviewed_by_id IS NULL OR reviewed_by_id <> beneficiary_id", name="no_self_cancellation_approval"),
        sa.CheckConstraint("status NOT IN ('approved','rejected') OR (reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND decision_reason IS NOT NULL AND length(trim(decision_reason)) > 0)", name="decision_evidence"),
        reason_required(),
        sa.Index("uq_leave_cancellation_pending", "leave_request_id", unique=True, postgresql_where=sa.text("status = 'pending'")),
    )


class LeaveCancellationSegment(Entity, db.Model):
    __tablename__ = "leave_cancellation_segments"
    cancellation_id = reference("leave_cancellation_requests")
    leave_segment_id = reference("leave_segments")
    starts_at = timestamp()
    ends_at = timestamp()
    requested_restore_days = db.Column(DAYS, nullable=False)
    approved_restore_days = db.Column(DAYS, nullable=True)
    evidence_notes = db.Column(sa.Text, nullable=True)
    decision_reason = db.Column(sa.Text, nullable=True)
    cancellation = db.relationship("LeaveCancellationRequest")
    leave_segment = db.relationship("LeaveSegment")
    __table_args__ = (
        sa.UniqueConstraint("cancellation_id", "leave_segment_id", name="uq_cancellation_segment"),
        sa.CheckConstraint("ends_at > starts_at", name="valid_period"),
        sa.CheckConstraint("requested_restore_days BETWEEN 0 AND 1", name="requested_restore_range"),
        sa.CheckConstraint("approved_restore_days IS NULL OR (approved_restore_days BETWEEN 0 AND requested_restore_days AND decision_reason IS NOT NULL AND length(trim(decision_reason)) > 0)", name="approved_restore_evidence"),
    )


class LeaveImpactReview(Entity, Operation, db.Model):
    __tablename__ = "leave_impact_reviews"
    request_id = reference("leave_requests")
    trigger_kind = db.Column(sa.String(30), nullable=False)
    status = db.Column(sa.String(20), nullable=False, server_default="pending")
    old_basis = db.Column(JSON, nullable=False)
    proposed_basis = db.Column(JSON, nullable=False)
    old_days = db.Column(DAYS, nullable=False)
    proposed_days = db.Column(DAYS, nullable=False)
    reviewed_by_id = reference("users", nullable=True)
    reviewed_at = timestamp(nullable=True)
    reason = db.Column(sa.Text, nullable=True)
    request = db.relationship("LeaveRequest")
    __table_args__ = (
        choice("trigger_kind", ["schedule_change", "holiday_change", "leave_year_change", "leave_type_change"], "trigger_allowed"),
        choice("status", ["pending", "accepted", "rejected"], "status_allowed"),
        sa.CheckConstraint("old_days BETWEEN 0 AND 99999999.9999 AND proposed_days BETWEEN 0 AND 99999999.9999", name="nonnegative_days"),
        sa.CheckConstraint("status = 'pending' OR (reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND reason IS NOT NULL AND length(trim(reason)) > 0)", name="decision_evidence"),
    )


class LeaveLedgerEntry(Entity, Operation, db.Model):
    __tablename__ = "leave_ledger_entries"
    account_id = reference("leave_accounts")
    entry_type = db.Column(sa.String(20), nullable=False)
    days_delta = db.Column(DAYS, nullable=False)
    leave_segment_id = reference("leave_segments", nullable=True)
    adjustment_id = reference("leave_balance_adjustments", nullable=True)
    cancellation_segment_id = reference("leave_cancellation_segments", nullable=True)
    impact_review_id = reference("leave_impact_reviews", nullable=True)
    reverses_entry_id = reference("leave_ledger_entries", nullable=True)
    actor_id = reference("users", nullable=True)
    reason = db.Column(sa.Text, nullable=False)
    effective_at = timestamp()
    account = db.relationship("LeaveAccount")
    original_entry = db.relationship("LeaveLedgerEntry", remote_side="LeaveLedgerEntry.id", foreign_keys=[reverses_entry_id])
    __table_args__ = (
        choice("entry_type", ["grant", "deduction", "adjustment", "restoration", "reversal", "expiry"], "entry_type_allowed"),
        sa.CheckConstraint("days_delta BETWEEN -99999999.9999 AND 99999999.9999", name="finite_days"),
        sa.CheckConstraint("days_delta <> 0", name="nonzero_days"),
        sa.CheckConstraint("entry_type NOT IN ('deduction','expiry') OR days_delta < 0", name="debit_sign"),
        sa.CheckConstraint("entry_type NOT IN ('grant','restoration') OR days_delta > 0", name="credit_sign"),
        sa.CheckConstraint("reverses_entry_id IS NULL OR reverses_entry_id <> id", name="no_self_reversal"),
        sa.CheckConstraint("entry_type <> 'deduction' OR leave_segment_id IS NOT NULL", name="deduction_source"),
        sa.CheckConstraint("entry_type <> 'adjustment' OR adjustment_id IS NOT NULL", name="adjustment_source"),
        sa.CheckConstraint("entry_type <> 'restoration' OR (cancellation_segment_id IS NOT NULL AND reverses_entry_id IS NOT NULL)", name="restoration_source"),
        sa.CheckConstraint("entry_type <> 'reversal' OR reverses_entry_id IS NOT NULL", name="reversal_source"),
        reason_required(),
        sa.Index("ix_leave_ledger_account_time", "account_id", "effective_at", "id"),
        sa.Index("uq_leave_ledger_deduction_segment", "leave_segment_id", unique=True, postgresql_where=sa.text("entry_type = 'deduction'")),
        sa.Index("uq_leave_ledger_adjustment", "adjustment_id", unique=True, postgresql_where=sa.text("entry_type = 'adjustment'")),
        sa.Index("uq_leave_ledger_restoration", "cancellation_segment_id", unique=True, postgresql_where=sa.text("entry_type = 'restoration'")),
        sa.Index("uq_leave_ledger_full_reversal", "reverses_entry_id", unique=True, postgresql_where=sa.text("entry_type = 'reversal'")),
    )
