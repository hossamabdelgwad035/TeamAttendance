"""Private file references, retention metadata, and operational records."""
import sqlalchemy as sa
from .base import Entity, Operation, JSON, choice, reference, reason_required, timestamp
from app.extensions import db


class Document(Entity, db.Model):
    __tablename__ = "documents"
    owner_id = reference("users")
    uploaded_by_id = reference("users")
    leave_request_id = reference("leave_requests", nullable=True)
    cancellation_id = reference("leave_cancellation_requests", nullable=True)
    kind = db.Column(sa.String(30), nullable=False)
    storage_reference = db.Column(sa.Text, nullable=False, unique=True)
    original_filename = db.Column(sa.Text, nullable=True)
    content_type = db.Column(sa.String(30), nullable=False)
    size_bytes = db.Column(sa.BigInteger, nullable=False)
    sha256 = db.Column(sa.String(64), nullable=False)
    scan_status = db.Column(sa.String(20), nullable=False, server_default="pending")
    uploaded_at = timestamp(default=True)
    delete_after = db.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now() + interval '30 days'"))
    deleted_at = timestamp(nullable=True)
    deletion_error_code = db.Column(sa.String(60), nullable=True)
    owner = db.relationship("User", foreign_keys=[owner_id])
    __table_args__ = (
        choice("kind", ["medical", "work_evidence"], "kind_allowed"),
        choice("content_type", ["application/pdf", "image/jpeg", "image/png"], "content_type_allowed"),
        choice("scan_status", ["pending", "clean", "rejected", "failed"], "scan_status_allowed"),
        sa.CheckConstraint("size_bytes > 0 AND size_bytes <= 10000000", name="size_limit_10mb"),
        sa.CheckConstraint("length(sha256) = 64", name="sha256_length"),
        sa.CheckConstraint("(leave_request_id IS NOT NULL AND cancellation_id IS NULL) OR (leave_request_id IS NULL AND cancellation_id IS NOT NULL)", name="single_parent"),
        sa.CheckConstraint("kind <> 'medical' OR leave_request_id IS NOT NULL", name="medical_request"),
        sa.CheckConstraint("delete_after = uploaded_at + interval '30 days'", name="retention_30_days"),
        sa.CheckConstraint("position('://' in storage_reference) = 0 AND length(trim(storage_reference)) > 0", name="private_storage_reference"),
        sa.Index("ix_documents_delete_queue", "delete_after", postgresql_where=sa.text("deleted_at IS NULL")),
        sa.Index("ix_documents_owner", "owner_id"),
        sa.Index("ix_documents_request", "leave_request_id"),
    )


class Notification(Entity, db.Model):
    __tablename__ = "notifications"
    recipient_id = reference("users")
    event_key = db.Column(sa.String(150), nullable=False)
    notification_type = db.Column(sa.String(60), nullable=False)
    entity_type = db.Column(sa.String(60), nullable=True)
    entity_id = db.Column(sa.Uuid(as_uuid=True), nullable=True)
    safe_payload = db.Column(JSON, nullable=False, default=dict, server_default=sa.text("'{}'"))
    read_at = timestamp(nullable=True)
    broadcast_at = timestamp(nullable=True)
    delivery_attempts = db.Column(sa.Integer, nullable=False, server_default="0")
    expires_at = db.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now() + interval '30 days'"))
    recipient = db.relationship("User", foreign_keys=[recipient_id])
    __table_args__ = (
        sa.UniqueConstraint("recipient_id", "event_key", name="uq_notifications_recipient_event"),
        sa.CheckConstraint("delivery_attempts >= 0", name="nonnegative_attempts"),
        sa.CheckConstraint("expires_at = created_at + interval '30 days'", name="retention_30_days"),
        sa.Index("ix_notifications_recipient_time", "recipient_id", "created_at"),
        sa.Index("ix_notifications_unread", "recipient_id", "created_at", postgresql_where=sa.text("read_at IS NULL")),
        sa.Index("ix_notifications_pending_broadcast", "created_at", postgresql_where=sa.text("broadcast_at IS NULL")),
        sa.Index("ix_notifications_expiry", "expires_at"),
    )


class AuditLog(Entity, Operation, db.Model):
    __tablename__ = "audit_logs"
    actor_id = reference("users", nullable=True)
    actor_role_snapshot = db.Column(sa.String(20), nullable=True)
    action = db.Column(sa.String(100), nullable=False)
    entity_type = db.Column(sa.String(60), nullable=False)
    entity_id = db.Column(sa.Uuid(as_uuid=True), nullable=True)
    reason = db.Column(sa.Text, nullable=True)
    old_values = db.Column(JSON, nullable=True)
    new_values = db.Column(JSON, nullable=True)
    request_id = db.Column(sa.Uuid(as_uuid=True), nullable=True)
    expires_at = db.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now() + interval '30 days'"))
    actor = db.relationship("User", foreign_keys=[actor_id])
    __table_args__ = (
        sa.CheckConstraint("expires_at = created_at + interval '30 days'", name="retention_30_days"),
        sa.Index("ix_audit_logs_entity_time", "entity_type", "entity_id", "created_at"),
        sa.Index("ix_audit_logs_actor_time", "actor_id", "created_at"),
        sa.Index("ix_audit_logs_expiry", "expires_at"),
    )


class AppSettings(Entity, db.Model):
    __tablename__ = "app_settings"
    singleton = db.Column(sa.Boolean, nullable=False, server_default=sa.true(), unique=True)
    timezone_name = db.Column(sa.String(40), nullable=False, server_default="Africa/Cairo")
    correction_window_days = db.Column(sa.SmallInteger, nullable=False, server_default="30")
    sick_retro_workdays = db.Column(sa.SmallInteger, nullable=False, server_default="3")
    attendance_retention_months = db.Column(sa.SmallInteger, nullable=False, server_default="6")
    leave_retention_months = db.Column(sa.SmallInteger, nullable=False, server_default="6")
    report_retention_months = db.Column(sa.SmallInteger, nullable=False, server_default="6")
    audit_retention_days = db.Column(sa.SmallInteger, nullable=False, server_default="30")
    notification_retention_days = db.Column(sa.SmallInteger, nullable=False, server_default="30")
    login_retention_days = db.Column(sa.SmallInteger, nullable=False, server_default="30")
    document_retention_days = db.Column(sa.SmallInteger, nullable=False, server_default="30")
    backup_retained_count = db.Column(sa.SmallInteger, nullable=False, server_default="12")
    revision = db.Column(sa.Integer, nullable=False, server_default="1")
    updated_by_id = reference("users", nullable=True)
    updated_at = timestamp(default=True)
    __table_args__ = (
        sa.CheckConstraint("singleton = true", name="singleton_row"),
        sa.CheckConstraint("timezone_name = 'Africa/Cairo' AND correction_window_days = 30 AND sick_retro_workdays = 3", name="approved_business_limits"),
        sa.CheckConstraint("attendance_retention_months > 0 AND leave_retention_months > 0 AND report_retention_months > 0", name="positive_retention_months"),
        sa.CheckConstraint("audit_retention_days = 30 AND notification_retention_days = 30 AND login_retention_days = 30 AND document_retention_days = 30 AND backup_retained_count = 12", name="approved_retention_days"),
        sa.CheckConstraint("revision > 0", name="positive_revision"),
    )


class OperationalRun(Entity, Operation, db.Model):
    __tablename__ = "operational_runs"
    kind = db.Column(sa.String(30), nullable=False)
    status = db.Column(sa.String(20), nullable=False)
    started_at = timestamp(default=True)
    finished_at = timestamp(nullable=True)
    initiated_by_id = reference("users", nullable=True)
    artifact_reference = db.Column(sa.Text, nullable=True)
    artifact_sha256 = db.Column(sa.String(64), nullable=True)
    verification_status = db.Column(sa.String(20), nullable=False, server_default="pending")
    affected_count = db.Column(sa.BigInteger, nullable=False, server_default="0")
    safe_error_code = db.Column(sa.String(80), nullable=True)
    summary = db.Column(JSON, nullable=False, default=dict, server_default=sa.text("'{}'"))
    __table_args__ = (
        choice("kind", ["backup", "restore_test", "retention", "document_cleanup", "account_anonymization", "auto_checkout"], "kind_allowed"),
        choice("status", ["running", "succeeded", "failed"], "status_allowed"),
        choice("verification_status", ["pending", "passed", "failed", "not_applicable"], "verification_allowed"),
        sa.CheckConstraint("finished_at IS NULL OR finished_at >= started_at", name="valid_period"),
        sa.CheckConstraint("status = 'running' OR finished_at IS NOT NULL", name="finished_result"),
        sa.CheckConstraint("affected_count >= 0", name="nonnegative_count"),
        sa.Index("ix_operational_runs_kind_time", "kind", "started_at"),
    )
