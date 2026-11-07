"""Attendance administration reuses the confirmed, CSRF-protected account form."""
from flask_babel import gettext, lazy_gettext as _l
from wtforms import DateField, StringField
from wtforms.fields import SelectChoice
from wtforms.validators import DataRequired, Optional

from app.accounts.forms import ArabicSelectField, ConfirmForm, REQUIRED


class CorrectionForm(ConfirmForm):
    user_id = ArabicSelectField(_l('Employee'), choices=[])
    work_date = DateField(_l('Work date'), validators=[DataRequired(message=REQUIRED)])
    action = ArabicSelectField(_l('Action'), choices=[SelectChoice("correct", _l('Enter or correct attendance times')),
                                                   SelectChoice("absent", _l('Confirm absence'))])
    check_in = StringField(_l('Check-in time (Cairo)'), validators=[Optional()])
    check_out = StringField(_l('Checkout time (Cairo; may be the next day)'), validators=[Optional()])


class ScheduleForm(ConfirmForm):
    work_date = DateField(_l('Day'), validators=[DataRequired(message=REQUIRED)])
    operation = ArabicSelectField(_l('Action'), choices=[SelectChoice("normal", _l('Set work hours for this day')),
        SelectChoice("exceptional", _l('Work on Friday or Saturday')),
        SelectChoice("cancel", _l('Cancel work on a day off'))])
    end_hour = ArabicSelectField(_l('End time (work always starts at 10:00)'), choices=[SelectChoice("16", "16:00"), SelectChoice("18", "18:00")])
