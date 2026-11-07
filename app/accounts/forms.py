"""Allowlisted account forms using the existing Flask-WTF CSRF setup."""
from flask_babel import gettext, lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import BooleanField, HiddenField, PasswordField, SelectField, StringField, TextAreaField
from wtforms.fields import SelectChoice
from wtforms.validators import DataRequired, EqualTo, Length, Regexp, ValidationError

REQUIRED = _l('This field is required.')


def clean_text(form, field):
    if any(ord(char) < 32 or ord(char) == 127 for char in field.data):
        raise ValidationError(gettext('Enter text without control characters.'))


def email_parts(form, field):
    local, _, domain = field.data.partition("@")
    if (len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local
            or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                   for label in domain.split("."))):
        raise ValidationError(gettext('Enter a valid email address.'))


class ArabicSelectField(SelectField):
    def pre_validate(self, form):
        try:
            super().pre_validate(form)
        except ValidationError:
            raise ValidationError(_l('Choose an option from the list.')) from None


class ConfirmForm(FlaskForm):
    reason = TextAreaField(_l('Reason'), validators=[DataRequired(message=REQUIRED), Length(max=1000, message=_l('The reason is too long.')), clean_text])
    confirm = BooleanField(_l('I confirm'), validators=[DataRequired(message=_l('Please confirm the action.'))])


class ProfileForm(ConfirmForm):
    display_name = StringField(_l('Name'), filters=[lambda value: value.strip() if value else value],
                              validators=[DataRequired(message=REQUIRED), Length(min=2, max=120, message=_l('The name must be 2 to 120 characters.')), clean_text])
    email = StringField(_l('Email'), filters=[lambda value: value.strip().lower() if value else value],
                        validators=[DataRequired(message=REQUIRED), Length(max=254, message=_l('The email address is too long.')),
                                    Regexp(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}$",
                                           message=_l('Enter a valid email address.')), email_parts])


class CreateForm(ProfileForm):
    password = PasswordField(_l('Temporary password (the employee changes it at first login)'), validators=[DataRequired(message=REQUIRED),
                                                           Length(min=12, max=128, message=_l('The password must be 12 to 128 characters.'))])
    password_confirmation = PasswordField(_l('Confirm temporary password'), validators=[
        DataRequired(message=REQUIRED), EqualTo("password", message=_l('The passwords do not match.')),
    ])


class RoleRequestForm(ConfirmForm):
    # Team-leader appointments have their own director-only workflow.
    new_role = ArabicSelectField(_l('New role'), choices=[SelectChoice("director", _l('Director'))])


class DecisionForm(ConfirmForm):
    decision = ArabicSelectField(_l('Decision'), choices=[SelectChoice("approved", _l('Approve')), SelectChoice("rejected", _l('Reject'))])


class ReplacementForm(ConfirmForm):
    expected_leader_id = HiddenField(validators=[DataRequired(message=REQUIRED)])
    candidate_id = ArabicSelectField(_l('New team leader'), choices=[])
