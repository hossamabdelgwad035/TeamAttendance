"""Durable receipt regressions: synthetic dictionaries and private SQLite memory only."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session

from scripts import leave_validation_receipts as receipts
from scripts import leave_postgresql_reuse as reuse
from test_leave_postgresql_reuse import rows

TARGET = {"host": reuse.HOST, "port": reuse.PORT, "database": reuse.DATABASE, "role": reuse.ROLE}
CATALOG = receipts.digest("synthetic catalog")
TABLES = ["audit_logs", "leave_requests", "leave_segments"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No external resources, authentication or dotenv permitted")
    def memory_only(dialect, record, args, params):
        if dialect.name != "sqlite" or tuple(args) != (":memory:",):
            forbidden()
    monkeypatch.setattr("psycopg2.connect", forbidden)
    monkeypatch.setattr("config.load_dotenv", forbidden)
    monkeypatch.setattr(reuse.getpass, "getpass", forbidden)
    sa.event.listen(Engine, "do_connect", memory_only)
    try:
        yield
    finally:
        sa.event.remove(Engine, "do_connect", memory_only)


def empty():
    return {table: {} for table in TABLES}


def add_row(state, table="leave_requests", key=None, value="synthetic"):
    result = deepcopy(state)
    key = key or str(uuid.uuid4())
    result[table][key] = receipts.digest(value)
    return result, key


def registry(state, baseline):
    return {table: set(state[table])-set(baseline[table]) for table in state}


@pytest.fixture
def baseline():
    return add_row(empty())[0]


def store_at(path):
    return receipts.ReceiptStore(path, TARGET, TABLES)


def test_successful_and_repeated_runs_protect_every_previous_record(tmp_path, baseline):
    path = tmp_path/"receipts"
    with store_at(path) as store:
        store.initialize(baseline, CATALOG)
        first = store.start()
        after, key = add_row(baseline)
        store.prepare(first, after, registry(after, baseline))
        assert store.state["runs"][-1]["transactions"][-1]["status"] == "intent"
        assert store.state["runs"][-1]["owned"] == empty()
        store.confirm(first)
        store.finish(first, after, CATALOG, True)
    with store_at(path) as store:
        store.reconcile(after, CATALOG)
        assert store.expected() == after
        second = store.start()
        assert second != first
        newest, second_key = add_row(after)
        current = registry(newest, after)
        assert key not in current["leave_requests"] and second_key in current["leave_requests"]
        store.prepare(second, newest, current)
        store.confirm(second)
        store.finish(second, newest, CATALOG, True)
        assert store.state["baseline"] == baseline
        assert [r["status"] for r in store.state["runs"]] == ["passed", "passed"]


@pytest.mark.parametrize("committed", [False, True])
def test_restart_reconciles_interruption_before_or_immediately_after_commit(tmp_path, baseline, committed):
    path = tmp_path/"receipts"
    with store_at(path) as store:
        store.initialize(baseline, CATALOG)
        run = store.start()
        after, _ = add_row(baseline)
        store.prepare(run, after, registry(after, baseline))
        # No confirmation: simulate loss of process before or after DB COMMIT.
    actual = after if committed else baseline
    original = deepcopy(actual)
    with store_at(path) as store:
        store.reconcile(actual, CATALOG)
        assert actual == original
        assert store.expected() == actual
        run = store.state["runs"][-1]
        assert run["status"] == "interrupted"
        assert run["transactions"][-1]["status"] == (
            "recovered_committed" if committed else "recovered_not_committed")
        assert store.start() != run["id"]


def test_crash_before_intent_does_not_adopt_any_addition(tmp_path, baseline):
    path = tmp_path/"receipts"
    with store_at(path) as store:
        store.initialize(baseline, CATALOG)
        store.start()
    with store_at(path) as store:
        extra, _ = add_row(baseline)
        with pytest.raises(receipts.ReceiptError, match="suppressed") as error:
            store.reconcile(extra, CATALOG)
        assert error.value.code == "RECEIPT_DATABASE_MISMATCH"
        store.reconcile(baseline, CATALOG)


@pytest.mark.parametrize("problem", ["extra", "missing", "fingerprint", "catalog", "partial"])
def test_pending_recovery_is_exact_and_fail_closed(tmp_path, baseline, problem):
    path = tmp_path/"receipts"
    with store_at(path) as store:
        store.initialize(baseline, CATALOG)
        run = store.start()
        after, key = add_row(baseline)
        after, second = add_row(after, "leave_segments")
        store.prepare(run, after, registry(after, baseline))
    actual = deepcopy(after)
    catalog = CATALOG
    if problem == "extra": actual, _ = add_row(actual)
    elif problem == "missing": actual["leave_requests"].pop(next(iter(baseline["leave_requests"])))
    elif problem == "fingerprint": actual["leave_requests"][key] = receipts.digest("changed")
    elif problem == "catalog": catalog = receipts.digest("changed catalog")
    else: actual["leave_segments"].pop(second)
    original_file = (path/"state.json").read_bytes()
    with store_at(path) as store:
        with pytest.raises(receipts.ReceiptError): store.reconcile(actual, catalog)
    assert (path/"state.json").read_bytes() == original_file


def test_confirmed_missing_row_is_not_treated_as_rollback(tmp_path, baseline):
    with store_at(tmp_path/"receipts") as store:
        store.initialize(baseline, CATALOG)
        run = store.start()
        after, _ = add_row(baseline)
        store.prepare(run, after, registry(after, baseline))
        store.confirm(run)
        with pytest.raises(receipts.ReceiptError): store.reconcile(baseline, CATALOG)


@pytest.mark.parametrize("outcome",["before","after","partial"])
def test_recovery_of_pending_update_preserves_earlier_commits(tmp_path,baseline,outcome):
    path = tmp_path/"receipts"
    with store_at(path) as store:
        store.initialize(baseline,CATALOG)
        run = store.start()
        committed,key = add_row(baseline)
        committed,segment = add_row(committed,"leave_segments")
        inserted = registry(committed,baseline)
        store.prepare(run,committed,inserted); store.confirm(run)
        after = deepcopy(committed)
        after["leave_requests"][key] = receipts.digest("hourly parent")
        after["leave_segments"][segment] = receipts.digest("hourly child")
        store.prepare(run,after,inserted)
    actual = deepcopy(committed if outcome == "before" else after)
    if outcome == "partial": actual["leave_segments"][segment] = committed["leave_segments"][segment]
    with store_at(path) as store:
        if outcome == "partial":
            with pytest.raises(receipts.ReceiptError): store.reconcile(actual,CATALOG)
        else:
            store.reconcile(actual,CATALOG)
            assert store.expected() == actual and store.state["baseline"] == baseline


@pytest.mark.parametrize("change", ["protected", "unregistered", "previous_run", "removed_own"])
def test_transaction_intents_cannot_weaken_write_ownership(tmp_path, baseline, change):
    with store_at(tmp_path/"receipts") as store:
        store.initialize(baseline, CATALOG)
        run = store.start()
        after, key = add_row(baseline)
        store.prepare(run, after, registry(after, baseline))
        store.confirm(run)
        if change == "previous_run":
            store.finish(run, after, CATALOG, True)
            run = store.start()
        actual = deepcopy(after)
        inserted = registry(after, baseline)
        if change == "protected": actual["leave_requests"][next(iter(baseline["leave_requests"]))] = receipts.digest("bad")
        elif change == "unregistered": actual, _ = add_row(actual)
        elif change == "previous_run": actual["leave_requests"][key] = receipts.digest("bad")
        elif change == "removed_own": actual["leave_requests"].pop(key)
        with pytest.raises(receipts.ReceiptError): store.prepare(run, actual, inserted)


def test_immutable_owned_rows_cannot_be_changed_even_in_the_same_run(tmp_path,baseline):
    with store_at(tmp_path/"receipts") as store:
        store.initialize(baseline,CATALOG)
        run = store.start()
        after,key = add_row(baseline,"audit_logs")
        inserted = registry(after,baseline)
        store.prepare(run,after,inserted); store.confirm(run)
        changed = deepcopy(after); changed["audit_logs"][key] = receipts.digest("changed")
        with pytest.raises(receipts.ReceiptError) as error: store.prepare(run,changed,inserted)
        assert error.value.code == "RECEIPT_IMMUTABLE_ROW_CHANGED"


@pytest.mark.parametrize("contents", [None, b"{", b'{"state":{},"sha256":"bad"}',
    b'{"state":{},"state":{},"sha256":"bad"}'])
def test_missing_or_corrupted_receipt_never_reinitializes(tmp_path, contents):
    path = tmp_path/"receipts"
    path.mkdir()
    (path/"lifecycle.lock").write_bytes(b"0")
    if contents is not None: (path/"state.json").write_bytes(contents)
    with pytest.raises(receipts.ReceiptError) as error:
        with store_at(path): pytest.fail("corrupt state accepted")
    assert error.value.code == ("RECEIPT_MISSING" if contents is None else "RECEIPT_CORRUPT")


def test_missing_existing_lock_is_not_recreated(tmp_path,baseline):
    path = tmp_path/"receipts"
    with store_at(path) as store: store.initialize(baseline,CATALOG)
    (path/"lifecycle.lock").unlink()
    with pytest.raises(receipts.ReceiptError) as error:
        with store_at(path): pytest.fail("missing lock accepted")
    assert error.value.code == "RECEIPT_LOCK_MISSING" and not (path/"lifecycle.lock").exists()


@pytest.mark.parametrize("change",["missing","corrupt","replaced"])
def test_state_loss_or_change_during_active_run_prevents_next_intent(tmp_path,baseline,change):
    with store_at(tmp_path/"receipts") as store:
        store.initialize(baseline,CATALOG)
        old_bytes = (store.root/"state.json").read_bytes()
        run = store.start()
        path = store.root/"state.json"
        if change == "missing": path.unlink()
        elif change == "corrupt": path.write_bytes(b"{")
        else: path.write_bytes(old_bytes)
        actual,_ = add_row(baseline)
        with pytest.raises(receipts.ReceiptError): store.prepare(run,actual,registry(actual,baseline))
        assert store.poisoned
        if change == "missing": assert not path.exists()


def test_receipt_lock_covers_whole_run_and_is_released_on_close(tmp_path, baseline):
    path = tmp_path/"receipts"
    with store_at(path) as store:
        store.initialize(baseline, CATALOG)
        with pytest.raises(receipts.ReceiptError) as error:
            with store_at(path): pytest.fail("concurrent writer accepted")
        assert error.value.code == "RECEIPT_LOCKED"
    with store_at(path) as store:
        assert store.expected() == baseline


def test_atomic_write_flushes_before_replace_and_retains_old_state_on_replace_failure(tmp_path, baseline, monkeypatch):
    with store_at(tmp_path/"receipts") as store:
        store.initialize(baseline, CATALOG)
        path = store.root/"state.json"
        before = path.read_bytes()
        original_sync = receipts.os.fsync
        calls = []
        def sync(fd):
            calls.append("fsync"); return original_sync(fd)
        def fail_replace(*args):
            assert calls and calls[-1] == "fsync"
            raise OSError("synthetic filesystem failure")
        monkeypatch.setattr(receipts.os, "fsync", sync)
        monkeypatch.setattr(receipts.os, "replace", fail_replace)
        with pytest.raises(receipts.ReceiptError) as error: store.start()
        assert error.value.code == "RECEIPT_WRITE_UNCERTAIN"
        assert store.poisoned and path.read_bytes() == before
        with pytest.raises(receipts.ReceiptError): store.start()


def test_receipt_schema_rejects_secrets_unknown_fields_and_wrong_target(tmp_path, baseline):
    path = tmp_path/"receipts"
    with store_at(path) as store:
        store.initialize(baseline, CATALOG)
        state = deepcopy(store.state)
    for mutation in (lambda s:s.update(password="synthetic-secret"),
                     lambda s:s["target"].update(role="postgres")):
        changed = deepcopy(state); mutation(changed)
        (path/"state.json").write_text(json.dumps({"state":changed,"sha256":receipts.digest(changed)}))
        with pytest.raises(receipts.ReceiptError):
            with store_at(path): pytest.fail("invalid state accepted")


def test_credential_fields_cannot_be_supplied_as_receipt_target(tmp_path):
    with pytest.raises(receipts.ReceiptError):
        receipts.ReceiptStore(tmp_path/"receipts",{**TARGET,"password":"synthetic-never-persisted"},TABLES)
    assert not (tmp_path/"receipts").exists()


def test_failure_diagnostics_never_expose_unknown_error_values():
    error = receipts.ReceiptError("synthetic-sensitive-unapproved-value")
    assert error.code == "RECEIPT_FAILURE" and "sensitive" not in str(error)


def test_pytest_receipt_diagnostic_survives_in_sanitized_report():
    from scripts import validate_leave_postgresql as runner
    result = runner.Results()
    error = receipts.ReceiptError("RECEIPT_WRITE_UNCERTAIN")
    hook = result.pytest_runtest_makereport(SimpleNamespace(name="test_synthetic_receipt"),
        SimpleNamespace(excinfo=SimpleNamespace(value=error)))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda:SimpleNamespace(failed=True,when="call")))
    assert result.error_codes[0]["receipt_failure_code"] == "RECEIPT_WRITE_UNCERTAIN"


def test_empty_or_reused_run_ids_are_not_silently_accepted(tmp_path,baseline):
    with store_at(tmp_path/"receipts") as store:
        store.initialize(baseline,CATALOG)
        with pytest.raises(receipts.ReceiptError): store.start("not-a-run-id")
        run = store.start()
        store.finish(run,baseline,CATALOG,False)
        with pytest.raises(receipts.ReceiptError): store.start(run)


def test_no_automatic_enrollment_of_extra_historical_synthetic_rows(tmp_path, rows, monkeypatch):
    tables = sorted(set(rows))
    actual = {t:{str(uuid.uuid4()):receipts.digest(t)} for t in tables}
    original = deepcopy(rows)
    rows["users"].append(deepcopy(rows["users"][0]))
    monkeypatch.setattr(reuse, "baseline_rows", lambda c: rows)
    catalog = {k:[] for k in ("relations","functions","triggers","constraints","permissions")}
    with receipts.ReceiptStore(tmp_path/"receipts",TARGET,tables) as store:
        with pytest.raises(reuse.ReuseError): reuse.enroll_or_reconcile(store,object(),actual,catalog)
        assert store.state is None and not (store.root/"state.json").exists()
    assert len(rows["users"]) == len(original["users"])+1


def test_first_enrollment_and_later_full_inventory_reconciliation_keep_original_baseline_checks(tmp_path,rows,monkeypatch):
    tables = sorted(t.name for t in reuse.db.metadata.tables.values())
    baseline = {t:{} for t in tables}
    for table,items in rows.items():
        for row in items:
            # Some fixture records omit their unused PK; supply a synthetic one only here.
            row.setdefault("id",uuid.uuid4())
            baseline[table][str(row["id"])] = receipts.digest([table,str(row["id"])])
    catalog = {k:[] for k in ("relations","functions","triggers","constraints","permissions")}
    monkeypatch.setattr(reuse,"baseline_rows",lambda c:deepcopy(rows))
    path = tmp_path/"receipts"
    with receipts.ReceiptStore(path,TARGET,tables) as store:
        ids = reuse.enroll_or_reconcile(store,object(),baseline,catalog)
        run = store.start()
        actual = deepcopy(baseline)
        new = str(uuid.uuid4()); actual["users"][new] = receipts.digest("synthetic new user")
        store.prepare(run,actual,{"users":{new}}); store.confirm(run)
        store.finish(run,actual,reuse.catalog_fingerprint(catalog),True)
    monkeypatch.setattr(reuse,"baseline_rows",lambda *a:pytest.fail("whole database must not be re-enrolled"))
    monkeypatch.setattr(reuse,"registered_baseline_rows",lambda c,b:deepcopy(rows))
    with receipts.ReceiptStore(path,TARGET,tables) as store:
        assert reuse.enroll_or_reconcile(store,object(),actual,catalog) == ids
        assert store.state["baseline"] == baseline and store.expected() == actual
        altered = deepcopy(rows); altered["users"][0]["status"] = "disabled"
        monkeypatch.setattr(reuse,"registered_baseline_rows",lambda *a:altered)
        with pytest.raises(reuse.ReuseError): reuse.enroll_or_reconcile(store,object(),actual,catalog)


def test_reuse_runner_wires_durable_lifecycle_for_two_successive_runs(tmp_path,rows,monkeypatch):
    from scripts import validate_leave_postgresql as runner
    tables = sorted(t.name for t in reuse.db.metadata.tables.values())
    actual = {t:{} for t in tables}
    for table,items in rows.items():
        for row in items:
            row.setdefault("id",uuid.uuid4())
            actual[table][str(row["id"])] = receipts.digest([table,str(row["id"])])
    original = deepcopy(actual)
    catalog = {k:[] for k in ("relations","functions","triggers","constraints","permissions","rows")}
    path = tmp_path/"receipts"
    reports,prior_ids = [],[]
    app_engine = SimpleNamespace(dispose=Mock(),hide_parameters=True)
    control = SimpleNamespace(engine=app_engine,scalar=Mock(),close=Mock())
    engine = SimpleNamespace(connect=lambda:control)
    session = SimpleNamespace(connection=lambda:control,rollback=Mock(),remove=Mock())
    monkeypatch.setattr(reuse,"db",SimpleNamespace(engine=app_engine,session=session))
    monkeypatch.setattr(reuse.sys,"stdin",SimpleNamespace(isatty=lambda:True))
    monkeypatch.setattr(reuse.os,"environ",{})
    monkeypatch.setattr("builtins.input",lambda *a:reuse.DATABASE)
    monkeypatch.setattr(reuse.getpass,"getpass",lambda *a:"offline-placeholder-only")
    monkeypatch.setattr(reuse.sa,"create_engine",lambda *a,**k:engine)
    monkeypatch.setattr(reuse.sa.event,"listen",Mock())
    monkeypatch.setattr(reuse.sa.event,"remove",Mock())
    monkeypatch.setattr(reuse,"login_identity",Mock())
    monkeypatch.setattr(reuse,"verify_disposable",Mock())
    monkeypatch.setattr(runner,"verify_privileges",Mock())
    monkeypatch.setattr(reuse,"verify_schema",lambda *a:{"migration":"0002_defer_leave_request_fk"})
    monkeypatch.setattr(reuse,"fingerprints",lambda *a:deepcopy(actual))
    monkeypatch.setattr(reuse,"catalog_state",lambda *a:deepcopy(catalog))
    monkeypatch.setattr(reuse,"baseline_rows",lambda *a:deepcopy(rows))
    monkeypatch.setattr(reuse,"registered_baseline_rows",lambda *a:deepcopy(rows))
    monkeypatch.setattr(reuse,"receipt_root",lambda:path)
    monkeypatch.setattr(reuse,"create_app",lambda **k:SimpleNamespace(app_context=lambda:nullcontext()))
    monkeypatch.setattr(reuse,"verify_local_target",Mock())
    monkeypatch.setattr(runner.foundation,"finalize_report",lambda report,*a:reports.append(deepcopy(report)))
    def suite(focused):
        assert focused == runner.FOCUSED_TEST
        ctx = runner.RUN_CONTEXT
        life = ctx["lifecycle"]
        life.assert_active(ctx["run_id"])
        assert life.guard.inserted == {}
        for key in prior_ids:
            assert key in life.guard.protected["users"]
        key = str(uuid.uuid4()); prior_ids.append(key)
        actual["users"][key] = receipts.digest("new synthetic user")
        life.guard.inserted["users"] = {key}
        fake_session = SimpleNamespace(get_bind=lambda:app_engine,in_nested_transaction=lambda:False,
                                       flush=Mock(),connection=lambda:control)
        life.before_commit(fake_session)
        life.engine_commit(control)
        life.after_commit(fake_session)
        return {"passed":1,"collected":1,"skipped":0,"exit_code":0}
    monkeypatch.setattr(runner,"integration_suite",suite)
    for _ in range(2):
        control.scalar.side_effect = [True,0]
        assert reuse.main(reuse.DATABASE,reuse.ROLE,reuse.HOST,reuse.PORT) == 0
    assert len({r["run_id"] for r in reports}) == 2
    assert all(r["checks"]["protected_baseline_unchanged"] == "PASSED"
               and r["checks"]["durable_receipt_finalized"] == "PASSED" for r in reports)
    assert "offline-placeholder" not in repr(reports) and "offline-placeholder" not in (path/"state.json").read_text()
    with receipts.ReceiptStore(path,TARGET,tables) as store:
        assert store.state["baseline"] == original and store.expected() == actual


class Base(DeclarativeBase): pass


class Draft(Base):
    __tablename__ = "leave_requests"
    __table_args__ = {"schema":"team_attendance"}
    id = sa.Column(sa.Uuid(), primary_key=True)
    reason = sa.Column(sa.String(), nullable=False)


@contextmanager
def orm_system(path):
    engine = sa.create_engine("sqlite:///:memory:",execution_options={"schema_translate_map":{"team_attendance":None}})
    Base.metadata.create_all(engine)
    old = uuid.uuid4()
    with engine.begin() as c: c.execute(sa.insert(Draft).values(id=old,reason="protected synthetic baseline"))
    def fingerprints(connection):
        return {"leave_requests":{str(row.id):receipts.digest([str(row.id),row.reason])
                                  for row in connection.execute(sa.select(Draft.id,Draft.reason))}}
    try:
        yield SimpleNamespace(engine=engine,old=old,fingerprint=fingerprints,path=path)
    finally:
        engine.dispose()


@contextmanager
def tracked(s):
    with receipts.ReceiptStore(s.path,TARGET,["leave_requests"]) as store:
        with s.engine.connect() as c: before = s.fingerprint(c)
        if store.new: store.initialize(before,CATALOG)
        else: store.reconcile(before,CATALOG)
        run_id = store.start()
        guard = reuse.WriteGuard(before)
        lifecycle = receipts.SessionLifecycle(store,run_id,s.engine,guard,s.fingerprint)
        sa.event.listen(s.engine,"before_cursor_execute",guard)
        try:
            with lifecycle.installed():
                yield store,run_id,guard,lifecycle
        finally:
            sa.event.remove(s.engine,"before_cursor_execute",guard)


def test_real_orm_commit_intents_confirmations_and_repeated_runs(tmp_path):
    with orm_system(tmp_path/"receipts") as s:
        previous = None
        for number in range(2):
            with tracked(s) as (store,run,guard,lifecycle):
                with Session(s.engine) as session:
                    current = uuid.uuid4()
                    session.add(Draft(id=current,reason="synthetic new")); session.commit()
                    assert store.state["runs"][-1]["transactions"][-1]["status"] == "confirmed"
                    session.get(Draft,current).reason = "synthetic changed"; session.commit()
                    assert set(guard.inserted["leave_requests"]) == {str(current)}
                    if previous is not None:
                        session.get(Draft,previous).reason = "must not change"
                        with pytest.raises(reuse.ReuseError): session.flush()
                        session.rollback()
                with s.engine.connect() as c: actual = s.fingerprint(c)
                store.finish(run,actual,CATALOG,True)
                assert len(actual["leave_requests"]) == number+2
                assert str(s.old) in store.state["baseline"]["leave_requests"]
                previous = current


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_real_orm_interruption_reconciles_without_database_repair(tmp_path, stage):
    with orm_system(tmp_path/"receipts") as s:
        if stage == "after_commit":
            def interrupted(session):
                if session.get_bind() is s.engine: raise RuntimeError("synthetic interrupted acknowledgement")
            sa.event.listen(Session,"after_commit",interrupted)
        try:
            with tracked(s) as (store,run,guard,lifecycle):
                if stage == "before_commit":
                    def interrupted(session):
                        if session.get_bind() is s.engine: raise RuntimeError("synthetic interruption before driver COMMIT")
                    # Registered after the journal hook: intent is durable, driver
                    # COMMIT has not started, and the real transaction stays active.
                    sa.event.listen(Session,"before_commit",interrupted)
                try:
                    with Session(s.engine) as session:
                        session.add(Draft(id=uuid.uuid4(),reason="synthetic"))
                        with pytest.raises(RuntimeError): session.commit()
                finally:
                    if stage == "before_commit": sa.event.remove(Session,"before_commit",interrupted)
                assert store.state["runs"][-1]["transactions"][-1]["status"] == "intent"
        finally:
            if stage == "after_commit": sa.event.remove(Session,"after_commit",interrupted)
        with s.engine.connect() as c: actual = s.fingerprint(c)
        with receipts.ReceiptStore(s.path,TARGET,["leave_requests"]) as store:
            store.reconcile(actual,CATALOG)
            assert store.expected() == actual
            assert store.state["runs"][-1]["transactions"][-1]["status"] == (
                "recovered_committed" if stage == "after_commit" else "recovered_not_committed")
        with s.engine.connect() as c: assert s.fingerprint(c) == actual


def test_unjournaled_core_commit_is_rejected(tmp_path):
    with orm_system(tmp_path/"receipts") as s:
        with tracked(s):
            with s.engine.connect() as connection:
                connection.begin()
                with pytest.raises(receipts.ReceiptError) as error: connection.commit()
                assert error.value.code == "RECEIPT_UNJOURNALED_COMMIT"


def test_commit_permission_is_bound_to_exact_connection(tmp_path):
    with orm_system(tmp_path/"receipts") as s:
        with tracked(s) as (store,run,guard,lifecycle):
            lifecycle.commit_ready = True
            lifecycle.session = object()
            lifecycle.connection = object()
            with pytest.raises(receipts.ReceiptError): lifecycle.engine_commit(SimpleNamespace(engine=s.engine))


def test_untracked_engine_cannot_bypass_receipts_with_core_commit(tmp_path):
    with orm_system(tmp_path/"receipts") as s:
        other = sa.create_engine("sqlite:///:memory:")
        try:
            with tracked(s):
                with other.connect() as c:
                    c.begin()
                    with pytest.raises(receipts.ReceiptError): c.commit()
        finally: other.dispose()


def test_intent_write_failure_prevents_real_orm_commit(tmp_path,monkeypatch):
    with orm_system(tmp_path/"receipts") as s:
        with tracked(s) as (store,run,guard,lifecycle):
            def failure(*args): raise OSError("synthetic failed replacement")
            monkeypatch.setattr(receipts.os,"replace",failure)
            with Session(s.engine) as session:
                session.add(Draft(id=uuid.uuid4(),reason="not committed"))
                with pytest.raises(receipts.ReceiptError): session.commit()
            with s.engine.connect() as c: assert len(s.fingerprint(c)["leave_requests"]) == 1


def test_confirmation_write_failure_leaves_recoverable_intent_after_real_commit(tmp_path,monkeypatch):
    with orm_system(tmp_path/"receipts") as s:
        with tracked(s) as (store,run,guard,lifecycle):
            def failure(*args): raise receipts.ReceiptError("RECEIPT_WRITE_UNCERTAIN")
            monkeypatch.setattr(store,"confirm",failure)
            with Session(s.engine) as session:
                session.add(Draft(id=uuid.uuid4(),reason="committed synthetic"))
                with pytest.raises(receipts.ReceiptError): session.commit()
            assert lifecycle.failed
        with s.engine.connect() as c: actual = s.fingerprint(c)
        assert len(actual["leave_requests"]) == 2
        with receipts.ReceiptStore(s.path,TARGET,["leave_requests"]) as store:
            store.reconcile(actual,CATALOG)
            assert store.state["runs"][-1]["transactions"][-1]["status"] == "recovered_committed"


def test_flask_scoped_session_is_journaled_across_fixture_style_contexts(tmp_path):
    from app import create_app
    from app.extensions import db
    app = create_app({"TESTING":True,"SECRET_KEY":"offline-receipt-test-only",
        "SQLALCHEMY_DATABASE_URI":"sqlite:///:memory:","SQLALCHEMY_ENGINE_OPTIONS":{
            "execution_options":{"schema_translate_map":{"team_attendance":None}}}})
    with app.app_context():
        engine = db.engine
        Base.metadata.create_all(engine)
        old = uuid.uuid4()
        with engine.begin() as c:
            c.execute(sa.insert(Draft).values(id=old,reason="synthetic protected"))
    def fingerprint(c):
        return {"leave_requests":{str(r.id):receipts.digest([str(r.id),r.reason])
                                  for r in c.execute(sa.select(Draft.id,Draft.reason))}}
    try:
        with receipts.ReceiptStore(tmp_path/"receipts",TARGET,["leave_requests"]) as store:
            with engine.connect() as c: baseline = fingerprint(c)
            store.initialize(baseline,CATALOG)
            run = store.start()
            guard = reuse.WriteGuard(baseline)
            life = receipts.SessionLifecycle(store,run,engine,guard,fingerprint)
            sa.event.listen(engine,"before_cursor_execute",guard)
            try:
                with life.installed():
                    key = uuid.uuid4()
                    with app.app_context():
                        db.session.add(Draft(id=key,reason="synthetic fixture")); db.session.commit()
                    with app.app_context():
                        db.session.get(Draft,key).reason = "synthetic converted"; db.session.commit()
                    assert [t["status"] for t in store.state["runs"][-1]["transactions"]] == ["confirmed","confirmed"]
                    with engine.connect() as c: store.finish(run,fingerprint(c),CATALOG,True)
            finally: sa.event.remove(engine,"before_cursor_execute",guard)
    finally:
        with app.app_context(): db.session.remove(); engine.dispose()
