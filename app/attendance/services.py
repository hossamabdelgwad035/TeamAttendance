"""Attendance transactions preserve immutable original events and historical schedules."""
from flask_babel import gettext, lazy_gettext
from flask_babel import gettext as _, lazy_gettext as _l
from datetime import timedelta, time
from decimal import Decimal
import uuid

from app.accounts.services import audit
from app.models import AttendanceEvent, AttendanceRecord, LeaveImpactReview, ScheduleRule, Workday
from . import store
from .rules import AttendanceError, correction_window, gps, metrics, period, retention, work_date


def authorize(actor_id, version, roles):
    if store.lock_leader() is None:
        raise AttendanceError(_('The active team leader could not be found. Contact your team leader.'), 409)
    actor = store.lock_user(actor_id)
    if not actor or actor.status != "active" or actor.role not in roles or actor.session_version != version:
        raise AttendanceError(_('Your account or permissions have changed. Please sign in again.'), 403)
    return actor


def schedule_snapshot(day):
    return {"work_date": day.work_date.isoformat(), "kind": day.kind, "revision": day.revision,
            "working": day.is_working_day, "start": day.starts_at.isoformat() if day.starts_at else None,
            "end": day.ends_at.isoformat() if day.ends_at else None,
            "scheduled_minutes": day.scheduled_minutes, "timezone": "Africa/Cairo", "grace_minutes": 15}


def record_snapshot(record):
    return {"check_in": record.check_in_at.isoformat() if record.check_in_at else None,
            "check_out": record.check_out_at.isoformat() if record.check_out_at else None,
            "status": record.status, "checkout_source": record.checkout_source,
            "schedule": record.schedule_snapshot, "revision": record.revision,
            "review_status": record.review_status, **metrics(record)}


def build_day(day_date):
    existing = store.day(day_date)
    if existing:
        return existing
    rule = store.rule(day_date)
    if rule is None:
        raise AttendanceError(_('No work schedule covers this date. Ask your team leader to set it up.'), 409)
    holiday = store.holiday(day_date)
    working = not holiday and day_date.weekday() not in (4, 5)
    start, end = period(day_date, rule.end_local.hour)
    day = Workday(id=uuid.uuid4(), work_date=day_date, schedule_rule_id=rule.id,
                  holiday_id=holiday.id if holiday else None,
                  kind="holiday" if holiday else "normal" if working else "weekly_off",
                  is_working_day=bool(working), start_local=time(10) if working else None,
                  end_local=rule.end_local if working else None, starts_at=start if working else None,
                  ends_at=end if working else None, scheduled_minutes=(rule.end_local.hour - 10) * 60 if working else 0,
                  revision=1, history=[], changed_by_id=rule.created_by_id, reason="من الجدول المعتمد")
    store.add(day)
    store.flush()
    return day


def new_record(user, day, status):
    record = AttendanceRecord(id=uuid.uuid4(), user_id=user.id, workday_id=day.id, work_date=day.work_date,
        schedule_snapshot=schedule_snapshot(day), scheduled_start_at=day.starts_at,
        scheduled_end_at=day.ends_at, auto_checkout_due_at=day.ends_at + timedelta(hours=12),
        status=status, review_status="pending" if status == "needs_review" else "not_required",
        revision=1, correction_history=[], retain_until=retention(day.work_date, store.retention_months()))
    store.add(record)
    return record


def add_event(record, event_type, source, effective, now, actor=None, reason=None, evidence=None):
    # Never replace or update original evidence. Existing event means it must be reviewed.
    if store.event(record.id, event_type) is not None:
        raise AttendanceError(_('This action already has an original record. Ask your team leader to correct it.'), 409)
    event = AttendanceEvent(id=uuid.uuid4(), attendance_id=record.id, event_type=event_type,
        source=source, effective_at=effective, processed_at=now, actor_id=actor.id if actor else None,
        reason=reason, operation_id=uuid.uuid4(), **(evidence or {}))
    store.add(event)
    return event


def automatic_checkout(record, now):
    if record.status != "open" or record.check_out_at or now < record.auto_checkout_due_at:
        return False
    if record.check_in_at > record.auto_checkout_due_at:
        # Do not invent a negative-duration checkout after an inconsistent manual edit.
        raise AttendanceError(_('The check-in time is after the automatic checkout deadline. Ask your team leader to review it.'), 409)
    old = record_snapshot(record)
    add_event(record, "check_out", "system_auto_checkout", record.auto_checkout_due_at, now)
    record.check_out_at = record.auto_checkout_due_at
    record.checkout_source, record.status = "system_auto_checkout", "completed"
    record.review_status = "pending"
    record.revision += 1
    record.updated_at = now
    audit(None, "system_auto_checkout", record.id, old, record_snapshot(record),
          "انصراف تلقائي بعد 12 ساعة من نهاية الدوام", "attendance_records")
    return True


def register(actor_id, version, action, evidence, device, is_mobile, now):
    actor = authorize(actor_id, version, {"employee", "team_leader"})
    if not is_mobile:
        raise AttendanceError(_('Check in and out from a phone. The app detects your device type from the browser.'), 403)
    location = gps(evidence, now)
    if action not in {"check_in", "check_out"}:
        raise AttendanceError(_('Choose a valid action.'))
    opened = store.open_record(actor.id)
    if opened and automatic_checkout(opened, now):
        store.commit()
        if action == "check_out":
            return opened
        # The completed previous day remains intact; start a separate current-day transaction.
        actor = authorize(actor_id, version, {"employee", "team_leader"})
        opened = None
    if action == "check_in":
        if opened:
            raise AttendanceError(_('You are already checked in. Check out first.'), 409)
        day = build_day(work_date(now))
        if not day.is_working_day:
            raise AttendanceError(_('This is a day off. Your team leader must approve it as an extra workday first.'), 409)
        record = store.record(actor.id, day.work_date)
        if record and (record.check_in_at or record.status in {"confirmed_absent", "voided", "excused"}):
            raise AttendanceError(_('Attendance is already recorded or reviewed for this day.'), 409)
        record = record or new_record(actor, day, "open")
        old = record_snapshot(record)
        record.check_in_at, record.status = now, "open"
        record.review_status = "not_required"
    else:
        record = opened
        if record is None:
            raise AttendanceError(_('You have not checked in yet.'), 409)
        old = record_snapshot(record)
        record.check_out_at, record.checkout_source, record.status = now, "self_service", "completed"
    event = add_event(record, action, "self_service", now, now, actor=actor, evidence=location)
    record.revision += 1
    record.updated_at = now
    audit(actor, action, record.id, old,
          {**record_snapshot(record), "event_id": str(event.id), "device_browser": device[:512]}, None,
          "attendance_records")
    store.commit()
    return record


def maintenance(day_dates, now):
    if store.lock_leader() is None:
        raise AttendanceError("لا يوجد قائد فريق نشط.", 409)
    auto_count, review_count = 0, 0
    for record in store.due_records(now):
        auto_count += int(automatic_checkout(record, now))
    for day_date in sorted(set(day_dates)):
        if day_date > work_date(now):
            raise AttendanceError("لا يمكن مراجعة يوم مستقبلي.")
        if retention(day_date, store.retention_months()) < now:
            raise AttendanceError("اليوم خارج فترة الاحتفاظ بالحضور.")
        if day_date < work_date(now) and store.day(day_date) is None and store.rule(day_date) is None:
            # Before the first approved schedule there is no established workday to infer.
            continue
        day = build_day(day_date)
        if not day.is_working_day or day.ends_at > now:
            continue
        for user in store.participants():
            if user.created_at and user.created_at > day.ends_at:
                continue
            if store.record(user.id, day_date) or store.approved_full_leave(user.id, day_date):
                continue
            record = new_record(user, day, "needs_review")
            audit(None, "attendance_needs_review", record.id, None, record_snapshot(record),
                  "انتهى اليوم دون حضور أو إجازة يوم كامل معتمدة", "attendance_records")
            review_count += 1
    store.commit()
    return {"automatic_checkouts": auto_count, "needs_review": review_count}


def correct(actor_id, version, user_id, day_date, check_in, check_out, absent, reason, now):
    actor = authorize(actor_id, version, {"team_leader"})
    correction_window(day_date, now)
    user = store.lock_user(user_id)
    record = store.record(user_id, day_date)
    if not user or (not record and (user.role not in {"employee", "team_leader"}
                                   or user.status not in {"active", "disabled"})):
        raise AttendanceError(gettext('This account cannot record attendance.'), 403)
    if not reason.strip():
        raise AttendanceError(gettext('Enter a reason for the correction.'))
    if ((check_in and check_in.tzinfo is None) or (check_out and check_out.tzinfo is None)):
        raise AttendanceError(gettext('The times must include a timezone.'))
    day = build_day(day_date)
    if not day.is_working_day:
        raise AttendanceError(gettext('Manual attendance or absence cannot be recorded on a day off.'), 409)
    if absent:
        if check_in or check_out:
            raise AttendanceError(gettext('Leave check-in and checkout times empty when confirming absence.'))
        if day.ends_at > now or store.approved_full_leave(user.id, day_date):
            raise AttendanceError(gettext('Absence can only be confirmed after work ends, and not during approved leave.'), 409)
    elif (not check_in or check_in > now or work_date(check_in) != day_date
          or (check_out and (check_out > now or check_out < check_in))
          or (not check_out and check_in > day.ends_at + timedelta(hours=12))):
        raise AttendanceError(gettext('Check the attendance date and time order. Future times are not allowed.'))
    other = store.open_record(user.id)
    if not absent and not check_out and other and (not record or other.id != record.id):
        raise AttendanceError(gettext('This employee is already checked in on another record.'), 409)
    record = record or new_record(user, day, "needs_review")
    old = record_snapshot(record)
    record.check_in_at, record.check_out_at = check_in, check_out
    record.checkout_source = "manual" if check_out else None
    record.status = "confirmed_absent" if absent else "completed" if check_out else "open"
    if not absent:
        for kind, effective in (("check_in", check_in), ("check_out", check_out)):
            if effective and not store.event(record.id, kind):
                add_event(record, kind, "manual", effective, now, actor, reason)
        if not check_out and store.event(record.id, "check_out"):
            record.status = "needs_review"
    record.review_status, record.reviewed_by_id = ("pending" if record.status == "needs_review" else "resolved"), actor.id
    record.reviewed_at, record.review_reason = now, reason
    record.revision += 1
    record.updated_at = now
    record.correction_history = [*(record.correction_history or []), {
        "actor_id": str(actor.id), "processed_at": now.isoformat(), "reason": reason,
        "old": old, "new": record_snapshot(record),
    }]
    audit(actor, "attendance_absence_confirmed" if absent else "attendance_corrected", record.id,
          old, record_snapshot(record), reason, "attendance_records")
    store.commit()
    return record


def change_schedule(actor_id, version, day_date, end_hour, exceptional, cancel, reason, now):
    actor = authorize(actor_id, version, {"team_leader"})
    if day_date < work_date(now):
        correction_window(day_date, now)
    if not reason.strip():
        raise AttendanceError(gettext('Enter a reason for changing the schedule.'))
    start, end = period(day_date, end_hour)
    weekend = day_date.weekday() in (4, 5)
    existing = store.day(day_date)
    if cancel:
        if not existing or existing.kind != "exceptional_workday" or not existing.is_working_day:
            raise AttendanceError(gettext('Only an existing approved extra workday can be cancelled.'), 409)
    elif exceptional != weekend:
        raise AttendanceError(gettext('Normal workdays are Sunday to Thursday. Friday and Saturday need approval as extra workdays.'))
    elif store.holiday(day_date) and not weekend:
        raise AttendanceError(gettext('This is an official holiday. Review the holiday settings before changing it.'), 409)
    rule = store.rule(day_date)
    if rule is None:
        rule = ScheduleRule(id=uuid.uuid4(), effective_from=day_date, start_local=time(10),
                            end_local=time(end_hour), timezone_name="Africa/Cairo", grace_minutes=15,
                            created_by_id=actor.id, reason=reason)
        store.add(rule)
        store.flush()
    day = existing or build_day(day_date)
    old = schedule_snapshot(day)
    day.history = [*(day.history or []), {"actor_id": str(actor.id), "timestamp": now.isoformat(), "reason": reason, "old": old}]
    day.kind = "weekly_off" if cancel else "exceptional_workday" if exceptional else "normal"
    day.is_working_day = not cancel
    day.start_local, day.end_local = (None, None) if cancel else (time(10), time(end_hour))
    day.starts_at, day.ends_at = (None, None) if cancel else (start, end)
    day.scheduled_minutes = 0 if cancel else (end_hour - 10) * 60
    day.revision += 1
    day.changed_by_id, day.reason, day.updated_at = actor.id, reason, now
    new = schedule_snapshot(day)
    day.history[-1] = {**day.history[-1], "new": new}
    # JSON columns are not mutable-tracked: assign the complete updated value.
    day.history = list(day.history)
    for record in store.records_for_day(day.id):
        previous = record_snapshot(record)
        if not cancel:
            record.scheduled_start_at, record.scheduled_end_at = start, end
            record.auto_checkout_due_at = end + timedelta(hours=12)
            record.schedule_snapshot = new
        record.review_status = "pending"
        record.revision += 1
        record.updated_at = now
        record.correction_history = [*(record.correction_history or []), {
            "actor_id": str(actor.id), "processed_at": now.isoformat(), "reason": reason,
            "old": previous, "new": record_snapshot(record),
        }]
        audit(actor, "attendance_schedule_recalculated", record.id, previous, record_snapshot(record), reason, "attendance_records")
    for leave in store.affected_leaves(day.id):
        total = sum((segment.day_quantity for segment in leave.segments), Decimal(0))
        affected = sum((segment.day_quantity for segment in leave.segments if segment.workday_id == day.id), Decimal(0))
        store.add(LeaveImpactReview(id=uuid.uuid4(), request_id=leave.id, trigger_kind="schedule_change", status="pending",
            old_basis=old, proposed_basis=new, old_days=total, proposed_days=total - affected if cancel else total,
            reason=reason, operation_id=uuid.uuid4()))
        leave.attendance_review_required = True
    audit(actor, "exceptional_workday_cancelled" if cancel else "workday_schedule_changed", day.id, old, new, reason, "workdays")
    store.commit()
    return day
