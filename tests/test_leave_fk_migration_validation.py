"""Offline checks of the isolated reversible-migration verifier; no real SQL."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import validate_leave_fk_migration as validation


@pytest.fixture(autouse=True)
def no_database_or_credentials(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No database, migration, credential prompt, or dotenv access is permitted")

    monkeypatch.setattr("config.load_dotenv", forbidden)
    monkeypatch.setattr(validation.foundation.psycopg2, "connect", forbidden)
    monkeypatch.setattr(validation.foundation.getpass, "getpass", forbidden)
    monkeypatch.setattr(validation.sa, "create_engine", forbidden)
    monkeypatch.setattr(validation.command, "upgrade", forbidden)
    monkeypatch.setattr(validation.command, "downgrade", forbidden)


def fk(deferrable=False):
    return dict(oid=1234, schema_name="team_attendance", table_name="leave_segments",
        name=validation.FK_NAME, kind="f", referenced_schema="team_attendance",
        referenced_table="leave_requests", local_columns=["request_id", "user_id", "kind"],
        referenced_columns=["id", "requester_id", "kind"], delete_action="r", update_action="a",
        match_type="s", validated=True, deferrable=deferrable, initially_deferred=False,
        definition="synthetic FK" + (" DEFERRABLE" if deferrable else ""),
        catalog_properties={"oid": 1234, "condeferrable": deferrable, "condeferred": False, "conenforced": True})


def catalog(deferrable=False):
    return dict(constraints=[fk(deferrable)], fk=fk(deferrable), columns=[("unchanged",)], permissions={"unchanged": []},
                relations=[], functions=[], triggers=[], row_counts={"users": 0})


def test_expected_migration_chain_is_reviewed_without_running_it():
    validation.check_chain()


@pytest.mark.parametrize("deferred", [False, True])
def test_foreign_key_expected_flags_and_columns_are_accepted(deferred):
    validation.check_fk(fk(deferred), deferred)


@pytest.mark.parametrize("field,value", [
    ("name", "other"), ("kind", "u"), ("delete_action", "c"),
    ("update_action", "c"), ("validated", False), ("initially_deferred", True),
    ("deferrable", False), ("referenced_table", "users"),
    ("local_columns", ["request_id", "kind", "user_id"]),
    ("referenced_columns", ["id"]), ("schema_name", "public"),
])
def test_any_wrong_foreign_key_property_is_rejected(field, value):
    row = fk(True)
    row[field] = value
    with pytest.raises(validation.VerificationError) as caught:
        validation.check_fk(row, True)
    assert caught.value.code == "FOREIGN_KEY_PROPERTIES_REJECTED"


def test_only_reviewed_deferral_metadata_can_change():
    before = catalog(False)
    validation.compare_catalogs(before, catalog(True))
    assert before == catalog(False)  # Normalization must not mutate the baseline.


@pytest.mark.parametrize("key", ["columns", "permissions", "relations", "functions", "triggers", "row_counts"])
def test_unrelated_catalog_or_permission_changes_stop_validation(key):
    actual = catalog(True)
    actual[key] = {"changed": True}
    with pytest.raises(validation.VerificationError) as caught:
        validation.compare_catalogs(catalog(False), actual)
    assert caught.value.code == "UNEXPECTED_" + key.upper() + "_CHANGE"


@pytest.mark.parametrize("change", ["replacement_oid", "references", "enforcement"])
def test_constraint_replacement_reference_or_enforcement_changes_are_rejected(change):
    actual = catalog(True)
    if change == "replacement_oid":
        actual["constraints"][0]["oid"] += 1
    elif change == "references":
        actual["constraints"][0]["referenced_columns"] = ["id"]
    else:
        actual["constraints"][0]["catalog_properties"]["conenforced"] = False
    with pytest.raises(validation.VerificationError) as caught:
        validation.compare_catalogs(catalog(False), actual)
    assert caught.value.code == "UNEXPECTED_CONSTRAINT_CHANGE"


@pytest.mark.parametrize("current,direction,target", [
    (validation.HEAD, "downgrade", "base"), (validation.INITIAL, "downgrade", "base"),
    (None, "upgrade", validation.HEAD), (validation.HEAD, "upgrade", "head"),
    (validation.INITIAL, "upgrade", "unreviewed"),
])
def test_unbounded_or_out_of_order_transitions_stop_before_connection(current, direction, target):
    engine = Mock()
    with pytest.raises(validation.VerificationError) as caught:
        validation.transition(engine, None, direction, target, {"version": current})
    assert caught.value.code == "MIGRATION_TRANSITION_REJECTED"
    engine.connect.assert_not_called()


@pytest.mark.parametrize("current,direction,target", [
    (None, "upgrade", validation.INITIAL), (validation.INITIAL, "upgrade", validation.HEAD),
    (validation.HEAD, "downgrade", validation.INITIAL),
])
def test_allowed_transition_rechecks_inventory_and_uses_exact_target(monkeypatch, current, direction, target):
    connection = Mock()
    manager = Mock(__enter__=Mock(return_value=connection), __exit__=Mock(return_value=False))
    engine = SimpleNamespace(connect=lambda: manager)
    expected = {"version": current, "inventory": {"synthetic": "inventory"}}
    result = {"version": target, "fk": fk(target == validation.HEAD)}
    read = Mock(side_effect=[result] if current is None else [expected, result])
    verify = Mock()
    privileges = Mock()
    operation = Mock()
    monkeypatch.setattr(validation, "read_catalog", read)
    monkeypatch.setattr(validation, "verify_disposable", verify)
    monkeypatch.setattr(validation, "verify_privileges", privileges)
    monkeypatch.setattr(validation.command, direction, operation)
    assert validation.transition(engine, None, direction, target, expected) == result
    assert operation.call_args.args[1] == target
    assert operation.call_args.args[0].attributes["validation_inventory"] == expected["inventory"]
    if current is None:
        verify.assert_called_once_with(connection, None, expected=expected["inventory"], pristine=True)
        privileges.assert_called_once_with(connection)
    else:
        assert read.call_count == 2


def test_catalog_mismatch_prevents_downgrade(monkeypatch):
    manager = Mock(__enter__=Mock(return_value=object()), __exit__=Mock(return_value=False))
    engine = SimpleNamespace(connect=lambda: manager)
    monkeypatch.setattr(validation, "read_catalog", Mock(return_value={"changed": True}))
    downgrade = Mock()
    monkeypatch.setattr(validation.command, "downgrade", downgrade)
    with pytest.raises(validation.VerificationError) as caught:
        validation.transition(engine, None, "downgrade", validation.INITIAL,
                              {"version": validation.HEAD, "inventory": {}})
    assert caught.value.code == "PRE_MIGRATION_CATALOG_CHANGED"
    downgrade.assert_not_called()


def test_cycle_is_exactly_upgrade_upgrade_bounded_downgrade_reupgrade(monkeypatch):
    states = [catalog(False), catalog(True), catalog(False), catalog(True)]
    transition = Mock(side_effect=states)
    compare = Mock()
    schema = Mock(return_value={"migration": validation.HEAD})
    monkeypatch.setattr(validation, "transition", transition)
    monkeypatch.setattr(validation, "compare_catalogs", compare)
    monkeypatch.setattr(validation.foundation, "verify_actual_schema", schema)
    report = {"checks": {}}
    validation.verification_cycle(None, None, {}, report)
    assert [(call.args[2], call.args[3]) for call in transition.call_args_list] == [
        ("upgrade", validation.INITIAL), ("upgrade", validation.HEAD),
        ("downgrade", validation.INITIAL), ("upgrade", validation.HEAD),
    ]
    assert compare.call_count == 3
    assert all(check["status"] == "PASSED" for check in report["checks"].values())
    schema.assert_called_once()


def test_noninteractive_attempt_stops_before_credentials_or_connection(monkeypatch, capsys):
    monkeypatch.setattr(validation.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert validation.main("0123456789abcdef") == 2
    assert "PRIVATE_INTERACTIVE_TERMINAL_REQUIRED" in capsys.readouterr().out
