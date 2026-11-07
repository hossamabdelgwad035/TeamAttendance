"""Arabic forms with the application's existing CSRF protection."""
from flask_babel import gettext as _, lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import PasswordField, StringField, SubmitField
from wtforms.validators import DataRequired, EqualTo, Length


class LoginForm(FlaskForm):
    email = StringField(_l('Email'), validators=[
        DataRequired(message=_l('This field is required.')), Length(max=254, message=_l('The email address is too long.')),
    ])
    password = PasswordField(_l('Password'), validators=[
        DataRequired(message=_l('This field is required.')), Length(max=1024, message=_l('The password is too long.')),
    ])
    submit = SubmitField(_l('Sign in'))


class PasswordChangeForm(FlaskForm):
    current_password = PasswordField(_l('Current password'), validators=[
        DataRequired(message=_l('This field is required.')), Length(max=1024, message=_l('The password is too long.')),
    ])
    new_password = PasswordField(_l('New password'), validators=[
        DataRequired(message=_l('This field is required.')), Length(min=12, max=128, message=_l('Use 12 to 128 characters.')),
    ])
    confirm_password = PasswordField(_l('Confirm password'), validators=[
        DataRequired(message=_l('This field is required.')), EqualTo("new_password", message=_l('The passwords do not match.')),
    ])
    submit = SubmitField(_l('Save password'))
