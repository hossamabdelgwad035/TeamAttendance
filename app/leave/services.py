"""Atomic pending-leave mutations and shared validation; decisions live separately."""
from flask_babel import gettext, lazy_gettext, ngettext
from flask_babel import gettext as _, lazy_gettext as _l
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import re
import uuid

from app.accounts.services import audit
from app.attendance import services as attendance
from app.attendance import store as calendar
from app.attendance.rules import local_input, retention, work_date
from app.models import LeaveRequest, LeaveSegment
from . import store

SICK_LEAVE_LATE_DAYS = 30


class LeaveError(Exception):
    def __init__(self, message, status=422):
        self.message, self.status = message, status


def authorize(actor_id, version):
    if store.lock_leader() is None:
        raise LeaveError(_('The active team leader could not be found. Contact your team leader.'), 409)
    actor = store.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.role not in ("employee", "team_leader") or actor.session_version != version:
        raise LeaveError(_('Your account or permissions have changed. Please sign in again.'), 403)
    return actor


def owned_pending(actor, key, revision):
    item = store.get_request(key, lock=True)
    if item is None:
        raise LeaveError(_('The request was not found.'), 404)
    if item.requester_id != actor.id:
        raise LeaveError(_('You can only edit your own requests.'), 403)
    if item.status != "pending" or item.revision != revision:
        raise LeaveError(_('The request changed. Reload the page.'), 409)
    if any(segment.status not in ("pending", "withdrawn") for segment in item.segments):
        raise LeaveError(_('The request periods need review. Contact your team leader.'), 409)
    return item


def snapshot(item):
    return {"kind": item.kind, "leave_type_id": str(item.leave_type_id), "status": item.status,
        "revision": item.revision, "reason": item.reason,
        "current_segment_ids": list(item.policy_snapshot.get("current_segment_ids", [])),
        "attendance_review_required": item.attendance_review_required,
        "segments": [{"id": str(s.id), "date": s.work_date.isoformat(), "kind": s.kind,
            "start": s.starts_at.isoformat(), "end": s.ends_at.isoformat(), "minutes": s.duration_minutes,
            "days": str(s.day_quantity), "status": s.status, "schedule": deepcopy(s.schedule_snapshot),
            "workday_id": str(s.workday_id), "leave_year_id": str(s.leave_year_id)}
            for s in sorted(item.segments, key=lambda s: s.work_date)]}


def eligible(day):
    return (day.is_working_day and not calendar.holiday(day.work_date)
        and (day.work_date.weekday() not in (4, 5) or day.kind == "exceptional_workday"))


def prepare(data, now):
    """Validate server-side again, independently of form/UI choices."""
    try:
        kind = data["kind"]
        type_id = uuid.UUID(str(data["leave_type_id"]))
        first = date.fromisoformat(data["starts_on"])
        last = date.fromisoformat(data.get("ends_on") or data["starts_on"])
    except (ValueError, KeyError, TypeError):
        raise LeaveError(_('Check the request details.')) from None
    if kind not in ("full_day", "hourly") or last < first:
        raise LeaveError(_('Choose a valid date range.'))
    leave_type = store.leave_type(type_id)
    if not leave_type or not leave_type.is_active:
        raise LeaveError(_('This leave type is unavailable. Choose another type or ask your team leader.'))
    reason = (data.get("reason") or "").strip()
    if len(reason) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in reason):
        raise LeaveError(_('Enter a valid reason for leave.'))
    if kind == "hourly" and last != first:
        raise LeaveError(_('Hourly leave must be within one day.'))
    if kind == "full_day" and (data.get("start_time") or data.get("end_time")):
        raise LeaveError(_('Leave the time fields empty for full-day leave.'))
    prepared = []
    for offset in range((last - first).days + 1):
        day = attendance.build_day(first + timedelta(days=offset))
        if not eligible(day):
            if kind == "hourly":
                raise LeaveError(_('This is not a working day. Choose a workday, or ask your team leader to check the calendar.'))
            continue
        if not day.starts_at or not day.ends_at or day.scheduled_minutes not in (360, 480):
            raise LeaveError(_('The work schedule needs correction. Contact your team leader.'), 409)
        start, end = day.starts_at, day.ends_at
        if kind == "hourly":
            times = [data.get(name, "") for name in ("start_time", "end_time")]
            if not all(isinstance(value, str) and re.fullmatch(r"\d{2}:\d{2}", value) for value in times):
                raise LeaveError(_('Enter start and end times as HH:MM, to the nearest minute.'))
            start, end = [local_input(f"{first.isoformat()}T{value}") for value in times]
            if start < day.starts_at or end > day.ends_at or (end - start).total_seconds() < 3600:
                raise LeaveError(_('Hourly leave must last at least 60 minutes and be within work hours.'))
        matching = store.years(day.work_date)
        if len(matching) != 1:
            raise LeaveError(_('Ask your team leader to check the year dates. Each workday must fall in one leave year, which must not be closed.'), 409)
        if start <= now and not leave_type.is_sick:
            raise LeaveError(_('Submit your leave request before it starts.'))
        if leave_type.is_sick and (work_date(now) - first).days > SICK_LEAVE_LATE_DAYS:
            raise LeaveError(ngettext('Sick leave can be submitted up to %(days)s day after it starts. For older dates, ask your team leader.',
                               'Sick leave can be submitted up to %(days)s days after it starts. For older dates, ask your team leader.',
                               SICK_LEAVE_LATE_DAYS, days=SICK_LEAVE_LATE_DAYS))
        prepared.append(dict(workday_id=day.id, work_date=day.work_date, leave_year_id=matching[0].id,
            starts_at=start, ends_at=end, duration_minutes=int((end-start).total_seconds() // 60),
            day_quantity=Decimal(1 if kind == "full_day" else 0), schedule_snapshot=attendance.schedule_snapshot(day)))
    if not prepared:
        raise LeaveError(_('No workdays in this period. Choose other dates or ask your team leader to check the calendar. Friday and Saturday need an approved extra workday.'))
    return leave_type, kind, reason, prepared


def overlaps(user_id, kind, proposed, exclude=None):
    for existing in store.active_segments(user_id):
        if existing.request_id == exclude:
            continue
        for segment in proposed:
            if (kind == existing.kind == "hourly" and existing.work_date == segment["work_date"]):
                raise LeaveError(_('An hourly leave request is already pending or approved for this day.'), 409)
            # Half-open intervals: touching endpoints do not overlap.
            periods = [(existing.starts_at,existing.ends_at)]
            if existing.status == "partially_cancelled":
                from .cancellation_store import approved_intervals
                for cancelled in approved_intervals(existing.id):
                    remainder = []
                    for start,end in periods:
                        if cancelled.starts_at >= end or cancelled.ends_at <= start:
                            remainder.append((start,end))
                        else:
                            if start < cancelled.starts_at: remainder.append((start,cancelled.starts_at))
                            if cancelled.ends_at < end: remainder.append((cancelled.ends_at,end))
                    periods = remainder
            if any(start < segment["ends_at"] and segment["starts_at"] < end for start,end in periods):
                raise LeaveError(_('These times overlap a pending or approved leave request.'), 409)


def policy(leave_type):
    return {"timezone": "Africa/Cairo", "balance_unit": "days", "hourly_deducts_days": False,
        "deducts_balance": bool(leave_type.deducts_balance), "type_name": leave_type.name,
        "is_sick": bool(leave_type.is_sick), "medical_required": bool(leave_type.requires_medical_document)}


def late_submission_days(item):
    """Display-only delay from the existing submission timestamp and current leave periods."""
    if not item.leave_type.is_sick:
        return None
    ids = item.policy_snapshot.get("current_segment_ids")
    segments = [s for s in item.segments if (str(s.id) in ids if ids is not None else s.status != "withdrawn")]
    if not segments:
        return None
    start = min(s.starts_at for s in segments)
    if item.submitted_at <= start:
        return None
    return (work_date(item.submitted_at) - work_date(start)).days


def attendance_review(user_id, kind, proposed, now):
    if kind != "hourly":
        return False
    record = calendar.record(user_id, proposed[0]["work_date"])
    return bool((record and record.check_in_at) or proposed[0]["starts_at"] <= now)


def apply_segments(item, proposed):
    """Reconcile pending drafts without deleting segment rows or breaking date uniqueness.

    Removed dates become withdrawn. All child kinds must match the parent, including
    inactive draft rows. Their previous evidence is retained in revision snapshots.
    """
    by_date = {s.work_date: s for s in item.segments}
    for segment in item.segments:
        segment.status = "withdrawn"
        if segment.kind != item.kind:
            segment.kind = item.kind
            if item.kind == "full_day":
                basis = segment.schedule_snapshot
                segment.starts_at = datetime.fromisoformat(basis["start"])
                segment.ends_at = datetime.fromisoformat(basis["end"])
                segment.duration_minutes = basis["scheduled_minutes"]
            segment.day_quantity = Decimal(1 if item.kind == "full_day" else 0)
    for values in proposed:
        segment = by_date.get(values["work_date"])
        if segment is None:
            segment = LeaveSegment(id=uuid.uuid4(), request_id=item.id, user_id=item.requester_id)
            item.segments.append(segment)
        for name, value in values.items():
            setattr(segment, name, value)
        segment.kind, segment.status = item.kind, "pending"
    item.policy_snapshot = {**item.policy_snapshot, "current_segment_ids":
        [str(s.id) for s in item.segments if s.status == "pending"]}


def submit(actor_id, version, data, operation_id, now):
    actor = authorize(actor_id, version)
    if store.operation(operation_id) is not None:
        raise LeaveError(_('This request has already been submitted. Check your leave list.'), 409)
    leave_type, kind, reason, proposed = prepare(data, now)
    overlaps(actor.id, kind, proposed)
    item = LeaveRequest(id=uuid.uuid4(), requester_id=actor.id, leave_type_id=leave_type.id,
        kind=kind, status="pending", revision=1, operation_id=operation_id, reason=reason,
        policy_snapshot=policy(leave_type), submitted_at=now, updated_at=now,
        attendance_review_required=attendance_review(actor.id, kind, proposed, now),
        retain_until=retention(proposed[-1]["work_date"], store.retention_months()))
    apply_segments(item, proposed)
    store.add(item)
    audit(actor, "leave_request_created", item.id, None, snapshot(item), reason or None, "leave_requests")
    from app.notifications.services import new_request
    new_request(item,actor,now)
    store.commit()
    return item


def edit(actor_id, version, key, revision, data, change_reason, now):
    actor = authorize(actor_id, version)
    item = owned_pending(actor, key, revision)
    if not change_reason or not change_reason.strip() or len(change_reason) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in change_reason):
        raise LeaveError(_('Enter a valid reason for the edit.'))
    leave_type, kind, reason, proposed = prepare(data, now)
    overlaps(actor.id, kind, proposed, item.id)
    # Finish queries before changing the composite parent identity. An autoflush
    # here would synchronize child.kind in memory while the NO ACTION FK leaves
    # its stored value unchanged, hiding the required child UPDATE from the ORM.
    retain_until = retention(proposed[-1]["work_date"], store.retention_months())
    needs_attendance_review = item.attendance_review_required or attendance_review(actor.id, kind, proposed, now)
    old, changed_kind = snapshot(item), item.kind != kind
    if changed_kind:
        store.defer_identity()
    item.kind, item.leave_type_id, item.reason = kind, leave_type.id, reason
    history = list(item.policy_snapshot.get("draft_history", []))
    history.append({"at": now.isoformat(), "actor_id": str(actor.id), "reason": change_reason, "previous": old})
    item.policy_snapshot = {**policy(leave_type), "draft_history": history,
        "medical_documents":dict(item.policy_snapshot.get("medical_documents",{}))}
    item.revision += 1
    item.updated_at = now
    item.retain_until = max(item.retain_until, retain_until)
    # Existing attendance-impact reviews are never silently cleared by an edit.
    item.attendance_review_required = needs_attendance_review
    apply_segments(item, proposed)
    store.flush()
    if changed_kind:
        store.check_identity()
    audit(actor, "leave_request_type_changed" if changed_kind else "leave_request_edited", item.id,
        old, snapshot(item), change_reason.strip(), "leave_requests")
    store.commit()
    return item


def withdraw(actor_id, version, key, revision, reason, now):
    actor = authorize(actor_id, version)
    item = owned_pending(actor, key, revision)
    if not reason or not reason.strip() or len(reason) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in reason):
        raise LeaveError(gettext('Enter a valid reason for withdrawing the request.'))
    old = snapshot(item)
    item.status, item.updated_at = "withdrawn", now
    item.revision += 1
    for segment in item.segments:
        if segment.status == "pending":
            segment.status = "withdrawn"
    audit(actor, "leave_request_withdrawn", item.id, old, snapshot(item), reason.strip(), "leave_requests")
    store.commit()
    return item
