"""Offline validation only; no application factory or database operations."""
from types import SimpleNamespace

import click
import pytest

from app.app_db_upgrade import check_target
from app.reset_user_password import ResetInput, normalize_email, require_active_user


def test_test_database_refused():
    with pytest.raises(click.ClickException):
        check_target("teamattendance_test_example", "127.0.0.1", allow_remote=True)


def test_email_normalization():
    assert normalize_email("  Leader@Example.INVALID  ") == "leader@example.invalid"


@pytest.mark.parametrize("size,valid", [(0, False), (11, False), (12, True), (128, True), (129, False)])
def test_existing_password_length_rule(size, valid):
    assert ResetInput(data={"password": "x" * size, "reason": "Test recovery"}).validate() is valid


@pytest.mark.parametrize("status", [None, "invited", "disabled", "deleted", "anonymized"])
def test_missing_or_inactive_user_refused(status):
    with pytest.raises(click.ClickException):
        require_active_user(None if status is None else SimpleNamespace(status=status))


def test_active_user_allowed():
    require_active_user(SimpleNamespace(status="active"))


@pytest.mark.parametrize("reason", ["", "x" * 1001, "invalid\nreason"])
def test_existing_reason_validation(reason):
    assert not ResetInput(data={"password": "x" * 12, "reason": reason}).validate()
