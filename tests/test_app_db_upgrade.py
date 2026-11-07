"""Pure upgrade decisions only: no application settings or database connections."""
import click
import pytest

from app.app_db_upgrade import BASE, HEAD, check_target, decide_upgrade


@pytest.mark.parametrize("exists,objects,versions,result", [
    (False, set(), None, "upgrade"),
    (True, {"users", "alembic_version"}, [BASE], "upgrade"),
    (True, {"users", "alembic_version"}, [HEAD], "current"),
    (True, {"users", "alembic_version"}, ["unknown"], None),
    (True, {"users"}, None, None),
    (True, {"users", "alembic_version"}, [], None),
    (True, {"users", "alembic_version"}, [BASE, HEAD], None),
    (True, {"alembic_version"}, [BASE], None),
    (True, set(), None, None),
])
def test_state_decision(exists, objects, versions, result):
    if result is None:
        with pytest.raises(click.ClickException):
            decide_upgrade(exists, objects, versions, {"users"})
    else:
        assert decide_upgrade(exists, objects, versions, {"users"}) == result


@pytest.mark.parametrize("database,host,allowed", [
    ("teamattendance_test_example", "127.0.0.1", True),
    ("teamattendance_test_example", "example.invalid", True),
    ("application", "example.invalid", False),
    (None, "127.0.0.1", False),
])
def test_target_refusal(database, host, allowed):
    with pytest.raises(click.ClickException):
        check_target(database, host, allowed)


def test_explicit_targets():
    assert check_target("application", "localhost", False) is False
    assert check_target("application", "example.invalid", True) is True
