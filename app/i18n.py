"""Browser language preference and display-only translations for daily pages."""
from pathlib import Path
from decimal import Decimal
from datetime import date, datetime
from markupsafe import Markup

from flask import Blueprint, abort, current_app, has_request_context, redirect, request, url_for
from flask_babel import Babel, force_locale, get_locale, gettext, lazy_gettext as _l, ngettext
from wtforms.validators import ValidationError

SUPPORTED = ("ar", "en")
COOKIE = "teamattendance_language"
babel = Babel()
language = Blueprint("language", __name__)


def select_locale():
    if not has_request_context():
        return "ar"
    code = request.cookies.get(COOKIE)
    return code if code in SUPPORTED else "ar"


def locale_code():
    return str(get_locale() or "ar")


def date_text(value):
    """Format display dates only; native inputs and stored values are unchanged."""
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError:
            return "—"
    return value.strftime("%d/%m/%Y") if isinstance(value, (date, datetime)) else "—"


def date_label(value, with_time=False):
    if with_time:
        from app.attendance.rules import display_time
        local = display_time(value)
        text = date_text(local[:10]) + local[10:] if local != "—" else "—"
    else:
        text = date_text(value)
    return Markup('<bdi dir="ltr">{}</bdi>').format(text)


def arabic_language_name():
    with force_locale("ar"):
        return gettext("Arabic")


@language.get("/language/<code>")
def switch(code):
    if code not in SUPPORTED:
        abort(404)
    from app.auth import safe_next
    target = safe_next(request.args.get("next")) or url_for("auth.landing")
    response = redirect(target)
    response.set_cookie(COOKIE, code, max_age=365 * 24 * 60 * 60,
                        secure=current_app.config.get("SESSION_COOKIE_SECURE", True),
                        httponly=True, samesite="Lax")
    response.headers["Cache-Control"] = "no-store"
    return response


def leave_type_label(item):
    # Unknown/custom types keep their stored names; never update stored values.
    labels = {"annual": _l("Annual"), "sick": _l("Sick"),
              "casual": _l("Casual"), "unpaid": _l("Unpaid")}
    return labels.get(getattr(item, "code", None), item.name)


def translated_clean_text(form, field):
    from app.accounts.forms import clean_text
    try:
        clean_text(form, field)
    except ValidationError:
        raise ValidationError(gettext("Enter text without control characters.")) from None


def day_quantity(value):
    """Display finite day quantities without rounding or redundant zeroes."""
    number = Decimal(str(value))
    if not number.is_finite():
        return "—"
    if number == 0:
        return "0"
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def day_label(value):
    """Localized unit; choose grammar from magnitude, retain the displayed sign."""
    return ngettext("%(days)s day", "%(days)s days", plural_count(value), days=day_quantity(value))


def plural_count(value):
    """Choose a gettext plural form without rounding the displayed day balance."""
    number = abs(Decimal(str(value)))
    # Fractional Arabic counts use the 'other' form; 100 selects that form in ar/en.
    return int(number) if number == number.to_integral_value() else 100


def balance_preview_messages():
    return {category: ngettext("Balance after: %(days)s day", "Balance after: %(days)s days",
                              count, days="%(days)s")
            for category, count in (("zero", 0), ("one", 1), ("two", 2),
                                    ("few", 3), ("many", 11), ("other", 100))}


def impact_summary(review):
    """Display selected human-readable snapshot fields, never raw IDs or revisions."""
    old = review.old_basis.get("year", review.old_basis)
    new = review.proposed_basis.get("year", review.proposed_basis)
    rows = []
    fields = (("code", gettext("Leave year name")), ("starts_on", gettext("Start date")),
              ("ends_on", gettext("End date")), ("work_date", gettext("Work date")),
              ("start", gettext("Work starts")), ("end", gettext("Work ends")),
              ("working", gettext("Day type")))
    for key, label in fields:
        if key not in old and key not in new:
            continue
        def display(value):
            if value is None:
                return gettext("Not set")
            if key == "working":
                return gettext("Working day") if value else gettext("Day off")
            if key in ("starts_on", "ends_on", "work_date"):
                return date_label(value)
            return date_label(value, True) if key in ("start", "end") else value
        rows.append((label, display(old.get(key)), display(new.get(key))))
    return rows


def init_i18n(app):
    app.config.setdefault("BABEL_DEFAULT_LOCALE", "ar")
    app.config.setdefault("BABEL_TRANSLATION_DIRECTORIES", str(Path(__file__).resolve().parents[1] / "translations"))
    babel.init_app(app, locale_selector=select_locale)
    app.register_blueprint(language)
    app.jinja_env.globals.update(locale_code=locale_code, leave_type_label=leave_type_label,
                                arabic_language_name=arabic_language_name,
                                impact_summary=impact_summary,
                                balance_preview_messages=balance_preview_messages)
    app.jinja_env.filters["day_quantity"] = day_quantity
    app.jinja_env.filters["day_label"] = day_label
    app.jinja_env.filters["plural_count"] = plural_count
    app.jinja_env.filters["display_date"] = date_label

    @app.after_request
    def language_headers(response):
        response.headers["Content-Language"] = locale_code()
        response.vary.add("Cookie")
        return response
