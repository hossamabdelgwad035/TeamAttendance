"""Existing account identities, password helpers, and approval records."""
import sqlalchemy as sa
from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash
from app.extensions import db
from sqlalchemy.dialects.postgresql import INET
from .base import Entity, Operation, choice, reference, reason_required, timestamp


class User(UserMixin, Entity, db.Model):
    __tablename__ = "users"
    role = db.Column(sa.String(20), nullable=False)
    status = db.Column(sa.String(20), nullable=False, default="invited", server_default="invited")
    email_normalized = db.Column(sa.Text, nullable=True, unique=True)
    display_name = db.Column(sa.Text, nullable=False)
    password_hash = db.Column(sa.Text, nullable=True)
    session_version = db.Column(sa.BigInteger, nullable=False, default=1, server_default="1")
    must_change_password = db.Column(sa.Boolean, nullable=False, default=True, server_default=sa.true())
    password_changed_at = timestamp(nullable=True)
    disabled_at = timestamp(nullable=True)
    deleted_at = timestamp(nullable=True)
    recoverable_until = timestamp(nullable=True)
    anonymized_at = timestamp(nullable=True)
    updated_at = timestamp(default=True)
    created_by_id = reference("users", nullable=True)
    created_by = db.relationship("User", remote_side="User.id", foreign_keys=[created_by_id])

    @property
    def is_active(self):
        return self.status == "active"

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        try:
            return check_password_hash(self.password_hash, password)
        except ValueError:
            return False

    __table_args__ = (
        choice("role", ["employee", "team_leader", "director"], "role_allowed"),
        choice("status", ["invited", "active", "disabled", "deleted", "anonymized"], "status_allowed"),
        sa.CheckConstraint("session_version > 0", name="positive_session_version"),
        sa.CheckConstraint("email_normalized IS NULL OR (email_normalized = lower(trim(email_normalized)) AND length(email_normalized) > 0)", name="normalized_email"),
        sa.CheckConstraint("status <> 'active' OR (email_normalized IS NOT NULL AND password_hash IS NOT NULL AND length(password_hash) > 0)", name="active_credentials"),
        sa.CheckConstraint("(deleted_at IS NULL AND recoverable_until IS NULL) OR (deleted_at IS NOT NULL AND recoverable_until = deleted_at + interval '30 days')", name="recovery_window"),
        sa.CheckConstraint("status <> 'anonymized' OR (anonymized_at IS NOT NULL AND email_normalized IS NULL AND password_hash IS NULL)", name="anonymized_credentials_removed"),
        sa.Index("uq_users_active_team_leader", "role", unique=True, postgresql_where=sa.text("role = 'team_leader' AND status = 'active'")),
    )


class AccountToken(Entity, db.Model):
    __tablename__ = "account_tokens"
    user_id = reference("users", index=True)
    purpose = db.Column(sa.String(30), nullable=False)
    token_hash = db.Column(sa.Text, nullable=False, unique=True)
    expires_at = timestamp()
    used_at = timestamp(nullable=True)
    revoked_at = timestamp(nullable=True)
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (
        choice("purpose", ["invitation", "password_reset", "account_recovery"], "purpose_allowed"),
        sa.CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
        sa.Index("ix_account_tokens_expiry", "expires_at"),
    )


class RoleChangeRequest(Entity, Operation, db.Model):
    __tablename__ = "role_change_requests"
    target_user_id = reference("users")
    old_role = db.Column(sa.String(20), nullable=False)
    new_role = db.Column(sa.String(20), nullable=False)
    requested_by_id = reference("users")
    reviewed_by_id = reference("users", nullable=True)
    status = db.Column(sa.String(20), nullable=False, default="pending", server_default="pending")
    reason = db.Column(sa.Text, nullable=False)
    decision_reason = db.Column(sa.Text, nullable=True)
    reviewed_at = timestamp(nullable=True)
    target_user = db.relationship("User", foreign_keys=[target_user_id])
    requested_by = db.relationship("User", foreign_keys=[requested_by_id])
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])
    __table_args__ = (
        choice("old_role", ["employee", "team_leader", "director"], "old_role_allowed"),
        choice("new_role", ["employee", "team_leader", "director"], "new_role_allowed"),
        choice("status", ["pending", "approved", "rejected", "withdrawn"], "status_allowed"),
        reason_required(),
        sa.CheckConstraint("old_role <> new_role", name="different_roles"),
        sa.CheckConstraint("(status IN ('pending','withdrawn') AND reviewed_by_id IS NULL AND reviewed_at IS NULL) OR (status IN ('approved','rejected') AND reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND decision_reason IS NOT NULL AND length(trim(decision_reason)) > 0)", name="decision_complete"),
        sa.Index("uq_role_change_requests_pending_target", "target_user_id", unique=True, postgresql_where=sa.text("status = 'pending'")),
        sa.Index("ix_role_change_requests_queue", "status", "created_at"),
    )


class LoginHistory(Entity, db.Model):
    __tablename__ = "login_history"
    user_id = reference("users", nullable=True)
    success = db.Column(sa.Boolean, nullable=False)
    event_type = db.Column(sa.String(30), nullable=False)
    failure_code = db.Column(sa.String(60), nullable=True)
    ip_address = db.Column(sa.String(45).with_variant(INET(), "postgresql"), nullable=True)
    device_browser = db.Column(sa.Text, nullable=True)
    request_id = db.Column(sa.Uuid(as_uuid=True), nullable=False)
    expires_at = db.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now() + interval '30 days'"))
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (
        choice("event_type", ["login", "logout", "password_reset", "session_revoked"], "event_type_allowed"),
        sa.CheckConstraint("expires_at = created_at + interval '30 days'", name="retention_30_days"),
        sa.Index("ix_login_history_user_time", "user_id", "created_at"),
        sa.Index("ix_login_history_expiry", "expires_at"),
    )
