"""Import model modules once so Flask-Migrate sees the complete application schema."""
from .accounts import User, AccountToken, RoleChangeRequest, LoginHistory
from .attendance import ScheduleRule, Workday, Holiday, AttendanceRecord, AttendanceEvent
from .leave import (
    LeaveType, LeaveYear, LeaveRequest, LeaveSegment, LeaveAccount,
    LeaveLedgerEntry, LeaveBalanceAdjustment, LeaveCancellationRequest,
    LeaveCancellationSegment, LeaveImpactReview,
)
from .support import Document, Notification, AuditLog, AppSettings, OperationalRun

__all__ = [
    "User", "AccountToken", "RoleChangeRequest", "LoginHistory", "ScheduleRule",
    "Workday", "Holiday", "AttendanceRecord", "AttendanceEvent", "LeaveType",
    "LeaveYear", "LeaveRequest", "LeaveSegment", "LeaveAccount", "LeaveLedgerEntry",
    "LeaveBalanceAdjustment", "LeaveCancellationRequest", "LeaveCancellationSegment",
    "LeaveImpactReview", "Document", "Notification", "AuditLog", "AppSettings",
    "OperationalRun",
]
