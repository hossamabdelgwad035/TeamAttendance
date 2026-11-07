"""Read-only attendance projections. Inputs are loaded in bulk; no persistence here."""
from dataclasses import dataclass
from datetime import date, timedelta

from flask_babel import gettext, lazy_gettext as _l

from . import rules


STATUS = {
    "day_off": (_l("Day off"), "calendar-x"),
    "future": (_l("Future day"), "calendar-event"),
    "not_in": (_l("Not in yet"), "clock"),
    "in_progress": (_l("In progress"), "person-check"),
    "present": (_l("Present"), "check-circle"),
    "late": (_l("Late"), "clock-history"),
    "auto_checkout": (_l("Auto check-out"), "clock-history"),
    "missing": (_l("Missing check-in"), "question-circle"),
    "absent": (_l("Absent (confirmed)"), "person-x"),
    "on_leave": (_l("On leave"), "calendar2-check"),
    "conflict": (_l("Leave and attendance conflict"), "exclamation-triangle"),
    "not_scheduled": (_l("Work schedule not set"), "calendar-minus"),
    "excused": (_l("Excused"), "info-circle"),
    "voided": (_l("Cancelled"), "slash-circle"),
}
COUNTERS = ("present", "late_count", "late_minutes", "missing", "absent", "leave", "review")

MEANINGS = {
    "present": _l("Present — Check-in recorded, including late days."),
    "in_progress": _l("In progress — Checked in, not checked out yet."),
    "late": _l("Late — Minutes after the 15-minute grace period; leave does not excuse them."),
    "not_in": _l("Not in yet — No check-in; the workday has not ended."),
    "missing": _l("Missing check-in — Work ended without check-in; not confirmed absence."),
    "absent": _l("Absent (confirmed) — Confirmed by the team leader."),
    "on_leave": _l("On leave — Approved full-day leave."),
    "review": _l("Needs review — A conflict, a saved attendance review, or an hourly-leave review flag."),
    "auto_checkout": _l("Auto check-out — Counts as present; review appears only while pending."),
    "conflict": _l("Leave and attendance conflict — Counted only under Needs review."),
    "day_off": _l("Day off / Future day — Not counted."),
    "future": _l("Day off / Future day — Not counted."),
    "not_scheduled": _l("Work schedule not set — Not counted as absence."),
    "excused": _l("Excused attendance record."),
    "voided": _l("Cancelled attendance record; not counted as present."),
}


def select_range(args, today):
    preset = args.get("preset", "today")
    if preset == "today":
        start, end = today, today
    elif preset == "week":
        start, end = today - timedelta(days=(today.weekday() + 1) % 7), today
    elif preset == "last_week":
        end = today - timedelta(days=(today.weekday() + 1) % 7 + 1)
        start = end - timedelta(days=6)
    elif preset == "month":
        start, end = today.replace(day=1), today
    elif preset == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
    elif preset == "custom":
        try:
            start, end = (date.fromisoformat(args.get(key, "")) for key in ("start", "end"))
        except (ValueError, TypeError):
            raise rules.AttendanceError(gettext("Choose a valid start and end date.")) from None
    else:
        raise rules.AttendanceError(gettext("Choose a preset period or a custom range."))
    if not 0 <= (end - start).days <= 30:
        raise rules.AttendanceError(gettext("Choose a date range of no more than 31 days."))
    return start, end, preset


@dataclass(frozen=True)
class CalendarDay:
    work_date: date
    is_working_day: bool
    starts_at: object
    ends_at: object
    kind: str


def calendar_days(start, end, workdays, schedules, holidays):
    """Mirror build_day's existing-row precedence without creating or flushing rows."""
    saved = {day.work_date: day for day in workdays}
    holiday_dates = {day.holiday_date for day in holidays if day.is_active}
    ordered = sorted(schedules, key=lambda rule: rule.effective_from)
    result = {}
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        if day in saved:
            old = saved[day]
            result[day] = CalendarDay(day, old.is_working_day, old.starts_at, old.ends_at, old.kind)
            continue
        rule = next((rule for rule in reversed(ordered) if rule.effective_from <= day), None)
        if rule is None:
            result[day] = None
            continue
        holiday = day in holiday_dates
        working = not holiday and day.weekday() not in (4, 5)
        begins, ends = rules.period(day, rule.end_local.hour)
        result[day] = CalendarDay(day, working, begins if working else None, ends if working else None,
                                  "holiday" if holiday else "normal" if working else "weekly_off")
    return result


def remaining_periods(segment, cancellations):
    periods = [(segment.starts_at, segment.ends_at)]
    for cancelled in cancellations:
        remaining = []
        for start, end in periods:
            if cancelled.starts_at >= end or cancelled.ends_at <= start:
                remaining.append((start, end))
            else:
                if start < cancelled.starts_at:
                    remaining.append((start, cancelled.starts_at))
                if cancelled.ends_at < end:
                    remaining.append((cancelled.ends_at, end))
        periods = remaining
    return periods


def aggregate(start, end, now, *, participants, records, workdays, schedules, holidays, segments, cancellations):
    """One primary bucket per employee-day; review flags may also mark present/missing days."""
    today = rules.work_date(now)
    calendar = calendar_days(start, end, workdays, schedules, holidays)
    attendance = {(record.user_id, record.work_date): record for record in records}
    leave = {}
    cancelled = {}
    for row in cancellations:
        cancelled.setdefault(row.leave_segment_id, []).append(row)
    for segment in segments:
        if segment.status in ("approved", "partially_cancelled"):
            leave.setdefault((segment.user_id, segment.work_date), []).append(segment)
    totals = dict.fromkeys(COUNTERS, 0)
    summaries, rows = [], []
    people = sorted((p for p in participants if p.status == "active" and p.role in ("employee", "team_leader")),
                    key=lambda p: (p.display_name.casefold(), str(p.id)))
    for person in people:
        summary = {"user_id": person.id, "name": person.display_name, **dict.fromkeys(COUNTERS, 0)}
        for day, basis in calendar.items():
            created = person.created_at
            disabled = person.disabled_at
            if created and (day < rules.work_date(created) or (basis and basis.ends_at and created > basis.ends_at)):
                continue
            if disabled and (day > rules.work_date(disabled) or
                    (basis and basis.starts_at and day == rules.work_date(disabled) and disabled <= basis.starts_at)):
                continue
            record = attendance.get((person.id, day))
            row = {"user_id": person.id, "name": person.display_name, "date": day,
                   "check_in_at": record.check_in_at if record else None,
                   "check_out_at": record.check_out_at if record else None,
                   "late_minutes": 0, "hourly_minutes": 0, "partial_minutes": 0,
                   "full_leave": False, "review": False}
            if day > today:
                row["status"] = "future"
            elif basis is None:
                row["status"] = "not_scheduled"
            elif not basis.is_working_day:
                row["status"] = "day_off"
            else:
                for segment in leave.get((person.id, day), []):
                    changes = cancelled.get(segment.id, [])
                    periods = remaining_periods(segment, changes)
                    minutes = sum(int((last - first).total_seconds() // 60) for first, last in periods)
                    if segment.kind == "full_day" and segment.status == "approved" and not changes:
                        row["full_leave"] = True
                    elif minutes:
                        row["hourly_minutes" if segment.kind == "hourly" else "partial_minutes"] += minutes
                    row["review"] |= segment.kind == "hourly" and bool(getattr(segment, "leave_review_required", False))
                row["review"] |= bool(record and record.review_status == "pending")
                if record and record.check_in_at:
                    row["late_minutes"] = rules.metrics(record)["late_minutes"]
                if row["full_leave"] and record and (record.check_in_at or record.status == "confirmed_absent"):
                    row["status"], row["review"] = "conflict", True
                elif record and record.check_in_at:
                    if record.status in ("voided", "excused"):
                        row["status"] = record.status
                    else:
                        row["status"] = ("auto_checkout" if record.checkout_source == "system_auto_checkout" else
                            "in_progress" if not record.check_out_at else "late" if row["late_minutes"] else "present")
                        summary["present"] += 1
                        summary["late_count"] += int(row["late_minutes"] > 0)
                        summary["late_minutes"] += row["late_minutes"]
                elif row["full_leave"]:
                    row["status"] = "on_leave"
                    summary["leave"] += 1
                elif record and record.status in ("confirmed_absent", "excused", "voided"):
                    row["status"] = {"confirmed_absent": "absent"}.get(record.status, record.status)
                    summary["absent"] += int(row["status"] == "absent")
                elif now >= basis.ends_at:
                    row["status"] = "missing"
                    summary["missing"] += 1
                else:
                    row["status"] = "not_in"
                summary["review"] += int(row["review"])
            rows.append(row)
        summaries.append(summary)
        for key in COUNTERS:
            totals[key] += summary[key]
    return {"rows": sorted(rows, key=lambda row: (row["date"], row["name"].casefold(), str(row["user_id"]))),
            "summaries": summaries, "totals": totals,
            "has_data": any(row["status"] not in ("future", "day_off", "not_scheduled") for row in rows)}
