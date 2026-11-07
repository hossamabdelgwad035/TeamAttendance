"""Pure Cairo calendar, duration and GPS validation; no persistence."""
from flask_babel import gettext, lazy_gettext
from flask_babel import gettext as _, lazy_gettext as _l
import calendar
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from zoneinfo import ZoneInfo

CAIRO = ZoneInfo("Africa/Cairo")
UTC = timezone.utc


class AttendanceError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def now_utc():
    return datetime.now(UTC)


def work_date(now):
    return now.astimezone(CAIRO).date()


def period(day, end_hour):
    if end_hour not in (16, 18):
        raise AttendanceError(_('The workday must end at 16:00 or 18:00.'))
    return (datetime.combine(day, time(10), CAIRO).astimezone(UTC),
            datetime.combine(day, time(end_hour), CAIRO).astimezone(UTC))


def correction_window(day, now):
    if not 0 <= (work_date(now) - day).days <= 30:
        raise AttendanceError(gettext('Changes are allowed for today and the previous 30 days only.'))


def retention(day, months):
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    end = date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))
    return datetime.combine(end, time(23, 59, 59), CAIRO).replace(fold=1).astimezone(UTC)


def metrics(record):
    late = 0
    if record.check_in_at:
        minutes = int((record.check_in_at.astimezone(UTC) - record.scheduled_start_at.astimezone(UTC)).total_seconds() // 60)
        late = max(0, minutes - 15)
    worked = None
    if record.check_in_at and record.check_out_at:
        worked = max(0, int((record.check_out_at.astimezone(UTC) - record.check_in_at.astimezone(UTC)).total_seconds() // 60))
    return {"late_minutes": late, "worked_minutes": worked}


def mobile_phone(user_agent):
    return bool(re.search(r"iPhone|Android.*Mobile|Windows Phone", user_agent, re.I))


def gps(data, now):
    result = {}
    for name, minimum, maximum in (("latitude", -90, 90), ("longitude", -180, 180),
                                    ("reported_accuracy_m", 0, Decimal("999999999.999"))):
        try:
            value = Decimal(data[name])
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise AttendanceError(_('Your location is required before checking in or out.'), 422) from None
        if not value.is_finite() or not minimum <= value <= maximum:
            raise AttendanceError(_('The location data is invalid. Try again.'), 422)
        result[name] = value
    try:
        captured = datetime.fromisoformat(data["location_captured_at"].replace("Z", "+00:00"))
        if captured.tzinfo is None or abs((now - captured).total_seconds()) > 300:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise AttendanceError(_('The location time is invalid or over five minutes old. Check your phone clock and try again.'), 422) from None
    result["location_captured_at"] = captured.astimezone(UTC)
    return result


def local_input(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
            raise ValueError
        # Reject nonexistent or ambiguous local times instead of guessing a DST fold.
        first, second = parsed.replace(tzinfo=CAIRO, fold=0), parsed.replace(tzinfo=CAIRO, fold=1)
        if first.utcoffset() != second.utcoffset():
            raise ValueError
        if first.astimezone(UTC).astimezone(CAIRO).replace(tzinfo=None) != parsed:
            raise ValueError
        return first.astimezone(UTC)
    except ValueError:
        raise AttendanceError(_('Enter an unambiguous Cairo time to the nearest minute.')) from None


def display_time(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return "—"
    if not isinstance(value, datetime) or value.tzinfo is None:
        return "—"
    return value.astimezone(CAIRO).strftime("%Y-%m-%d %H:%M")
