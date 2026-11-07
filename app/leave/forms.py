"""Allowlisted pending-request forms, retaining application-wide CSRF protection."""
from flask_babel import gettext, lazy_gettext as _l
from flask_babel import gettext as _, lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import BooleanField, DateField, HiddenField, StringField, TextAreaField
from wtforms.validators import DataRequired, Length, Optional
from app.accounts.forms import ArabicSelectField as AccountSelectField
from app.i18n import translated_clean_text as clean_text
from wtforms.validators import ValidationError
from wtforms.fields import SelectChoice

REQUIRED = _l("This field is required.")

class ArabicSelectField(AccountSelectField):
    def pre_validate(self, form):
        try:
            super().pre_validate(form)
        except ValidationError:
            raise ValidationError(_("Choose an option from the list.")) from None


class ArabicDateField(DateField):
    def process_formdata(self, valuelist):
        try:
            super().process_formdata(valuelist)
        except ValueError:
            raise ValueError(_l('Enter a valid date.')) from None


class RequestForm(FlaskForm):
    operation_token = HiddenField()
    revision = HiddenField()
    leave_type_id = ArabicSelectField(_l('Leave type'), validators=[DataRequired(message=REQUIRED)])
    kind = ArabicSelectField(_l('Leave duration type'), choices=[SelectChoice("full_day", _l('Full days')), SelectChoice("hourly", _l('Hourly'))])
    starts_on = ArabicDateField(_l('Start date'), validators=[DataRequired(message=_l('Enter a valid date.'))])
    ends_on = ArabicDateField(_l('End date (full-day leave)'), validators=[Optional()])
    start_time = StringField(_l('Start time'), validators=[Length(max=5, message=_l('Enter the time as HH:MM.'))])
    end_time = StringField(_l('End time'), validators=[Length(max=5, message=_l('Enter the time as HH:MM.'))])
    reason = TextAreaField(_l('Reason for leave'), validators=[Optional(), Length(max=1000, message=_l('The reason is too long.')), clean_text])
    change_reason = StringField(_l('Reason for editing'), validators=[Optional(), Length(max=1000, message=_l('The reason is too long.')), clean_text])
    confirm = BooleanField(_l('I confirm the request details'), validators=[DataRequired(message=_l('Please confirm to continue.'))])


class WithdrawForm(FlaskForm):
    revision = HiddenField(validators=[DataRequired(message=REQUIRED)])
    reason = StringField(_l('Reason for withdrawing'), validators=[DataRequired(message=REQUIRED), Length(max=1000, message=_l('The reason is too long.')), clean_text])
    confirm = BooleanField(_l('I confirm withdrawing this pending request'), validators=[DataRequired(message=_l('Please confirm to continue.'))])


class LeaveDecisionForm(FlaskForm):
    revision = HiddenField(validators=[DataRequired(message=REQUIRED)])
    decision = ArabicSelectField(_l('Decision'), choices=[SelectChoice("approved", _l('Approve')), SelectChoice("rejected", _l('Reject'))])
    reason = TextAreaField(_l('Decision reason (required for rejection)'), validators=[Optional(), Length(max=1000, message=_l('The reason is too long.')), clean_text])
    allow_negative = BooleanField(_l('I approve the resulting negative balance'))
    negative_reason = StringField(_l('Reason for allowing a negative balance'), validators=[Optional(), Length(max=1000, message=_l('The reason is too long.')), clean_text])
    confirm = BooleanField(_l('I confirm this decision'), validators=[DataRequired(message=_l('Please confirm the decision.'))])
