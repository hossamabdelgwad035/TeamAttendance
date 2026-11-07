"""Offline reuse safeguards: no real authentication, SQL, migrations or provisioning."""
import ast
import importlib.util
from copy import deepcopy
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList, Grouping
from app import models as m
from scripts import leave_postgresql_reuse as reuse
from scripts import validate_leave_postgresql as runner


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args,**kwargs): pytest.fail("No database or credential operations permitted")
    monkeypatch.setattr(reuse.sa,"create_engine",forbidden)
    monkeypatch.setattr(reuse.getpass,"getpass",forbidden)
    monkeypatch.setattr(runner.foundation,"provision",forbidden)
    monkeypatch.setattr(runner.foundation,"migration",forbidden)
    monkeypatch.setattr(runner.foundation.psycopg2,"connect",forbidden)
    monkeypatch.setattr("config.load_dotenv",forbidden)


@pytest.fixture
def rows():
    key = uuid.uuid4
    users = [dict(id=key(),role=role,status="active",display_name="Synthetic "+role,session_version=1,
        must_change_password=False,credential_shape_valid=True,created_at=reuse.NOW-timedelta(days=10000))
        for role in ("team_leader","director","employee")]
    for u in users: u["email_normalized"] = u["id"].hex+"@example.invalid"
    leader,employee = users[0]["id"],users[2]["id"]
    types = [dict(id=key(),code="synthetic_"+name,name="Synthetic "+name,is_active=True,deducts_balance=True,
        is_sick=medical,is_annual=not medical,requires_medical_document=medical,created_by_id=leader)
        for name,medical in (("annual",False),("medical",True))]
    year = dict(id=key(),code="synthetic2030",starts_on=date(2030,1,1),ends_on=date(2030,12,31),status="open",
        reason="Synthetic validation year",created_by_id=leader,closed_at=None,ledger_retain_until=None)
    rule = dict(id=key(),effective_from=date(2000,1,1),start_local=time(10),end_local=time(16),timezone_name="Africa/Cairo",
        grace_minutes=15,created_by_id=leader,reason="Synthetic schedule")
    request = dict(id=key(),requester_id=employee,leave_type_id=types[0]["id"],kind="full_day",status="pending",revision=1,
        reason="Synthetic leave",submitted_at=reuse.NOW,updated_at=reuse.NOW,attendance_review_required=False,
        retain_until=reuse.retention(date(2030,1,7),6))
    for name in ("reviewed_by_id","reviewed_at","decision_reason","late_submission_approved_by_id","late_submission_reason",
        "late_submission_approved_at","negative_balance_approved_by_id","negative_balance_reason","negative_balance_approved_at"):
        request[name] = None
    days,segments = [],[]
    for offset in range(2):
        day = date(2030,1,6+offset)
        start = reuse.datetime.combine(day,time(8),reuse.UTC)
        days.append(dict(id=key(),work_date=day,schedule_rule_id=rule["id"],kind="normal",is_working_day=True,holiday_id=None,
            start_local=time(10),end_local=time(16),starts_at=start,ends_at=start+timedelta(hours=6),scheduled_minutes=360,
            revision=1,history=[],changed_by_id=leader,reason="من الجدول المعتمد"))
        segments.append(dict(id=key(),request_id=request["id"],user_id=employee,kind="full_day",status="pending",
            workday_id=days[-1]["id"],work_date=day,leave_year_id=year["id"],starts_at=start,ends_at=start+timedelta(hours=6),
            day_quantity=Decimal(1),duration_minutes=360,schedule_snapshot=reuse.expected_snapshot(day)))
    request["policy_snapshot"] = {**reuse.policy(SimpleNamespace(**types[0])),"current_segment_ids":[str(s["id"]) for s in segments]}
    account = dict(id=key(),user_id=employee,leave_type_id=types[0]["id"],leave_year_id=year["id"],
        final_balance_days=None,summarized_at=None,ledger_retain_until=None)
    entry = dict(account_id=account["id"],entry_type="grant",days_delta=Decimal(20),actor_id=leader,
        reason="Synthetic fixture only",effective_at=reuse.NOW)
    for name in ("leave_segment_id","adjustment_id","cancellation_segment_id","impact_review_id","reverses_entry_id"): entry[name] = None
    notice = dict(recipient_id=leader,event_key="leave_submitted:"+str(request["id"]),notification_type="leave_submitted",
        entity_type="leave_requests",entity_id=request["id"],safe_payload={"status":"pending"},created_at=reuse.NOW,
        expires_at=reuse.NOW+timedelta(days=30),read_at=None,broadcast_at=None,delivery_attempts=0)
    audit = dict(actor_id=employee,actor_role_snapshot="employee",action="leave_request_created",entity_type="leave_requests",
        entity_id=request["id"],reason="Synthetic leave",old_values=None,
        new_values=reuse.request_snapshot(SimpleNamespace(**request,segments=[SimpleNamespace(**s) for s in segments])))
    return {"users":users,"leave_types":types,"leave_years":[year],"schedule_rules":[rule],"workdays":days,
        "leave_segments":segments,"leave_requests":[request],"leave_accounts":[account],"leave_ledger_entries":[entry],
        "notifications":[notice],"audit_logs":[audit]}


@pytest.mark.parametrize("field,value",[("database","teamattendance_test_other"),("role","postgres"),("host","localhost"),
    ("host","::1"),("host","remote.invalid"),("port",5433)])
def test_exact_target_rejected_before_authentication(field,value):
    args = dict(database=reuse.DATABASE,role=reuse.ROLE,host=reuse.HOST,port=reuse.PORT)
    args[field] = value
    with pytest.raises(reuse.ReuseError,match="suppressed"): reuse.target(**args)


def test_direct_limited_login_required():
    for users in (("postgres",reuse.ROLE),(reuse.ROLE,"postgres")):
        c = SimpleNamespace(execute=lambda *args:SimpleNamespace(one=lambda:users))
        with pytest.raises(reuse.ReuseError) as error: reuse.login_identity(c)
        assert error.value.code == "DIRECT_TEST_ROLE_REQUIRED"
    reuse.login_identity(SimpleNamespace(execute=lambda *args:SimpleNamespace(one=lambda:(reuse.ROLE,reuse.ROLE))))


def test_known_baseline_accepted_without_modifying_rows(rows):
    before = deepcopy(rows)
    ids = reuse.validate_baseline(rows)
    assert ids["leader"] == rows["users"][0]["id"] and ids["year"] == rows["leave_years"][0]["id"]
    assert rows == before


@pytest.mark.parametrize("table,field,value",[("users","email_normalized","unexpected@example.invalid"),
    ("users","credential_shape_valid",False),("leave_requests","revision",2),("leave_requests","status","approved"),
    ("leave_segments","duration_minutes",60),("leave_ledger_entries","days_delta",Decimal(21)),
    ("notifications","read_at",reuse.NOW),("audit_logs","action","other"),("leave_years","status","closed")])
def test_changed_baseline_rejected(rows,table,field,value):
    rows[table][0][field] = value
    with pytest.raises(reuse.ReuseError): reuse.validate_baseline(rows)


def test_extra_rows_and_tables_rejected(rows):
    changed = deepcopy(rows); changed["users"].append(deepcopy(changed["users"][0]))
    with pytest.raises(reuse.ReuseError): reuse.validate_baseline(changed)
    changed = deepcopy(rows); changed["documents"] = [{}]
    with pytest.raises(reuse.ReuseError): reuse.validate_baseline(changed)


def test_protected_hashes_and_membership_must_remain_unchanged():
    before = {"users":{"old":"hash"}}
    reuse.verify_protected(before,{"users":{"old":"hash","new":"newhash"}},{"users":{"new"}})
    for actual in ({"users":{}},{"users":{"old":"changed"}},{"users":{"old":"hash","unknown":"hash"}}):
        with pytest.raises(reuse.ReuseError): reuse.verify_protected(before,actual,{})


def context(query,parameters):
    return SimpleNamespace(compiled=query.compile(dialect=postgresql.dialect()),compiled_parameters=parameters)


def test_guard_allows_new_draft_update_but_blocks_old_and_unscoped_updates():
    old,new = uuid.uuid4(),uuid.uuid4()
    table = m.LeaveRequest.__table__
    guard = reuse.WriteGuard({table.name:{str(old):"hash"}})
    guard(None,None,"INSERT INTO t",None,context(sa.insert(table),[{"id":new}]),False)
    update = sa.update(table).where(table.c.id == sa.bindparam("pk")).values(reason="Synthetic")
    guard(None,None,"UPDATE t",None,context(update,[{"pk":new}]),False)
    with pytest.raises(reuse.ReuseError): guard(None,None,"UPDATE t",None,context(update,[{"pk":old}]),False)
    unscoped = sa.update(table).values(reason="Synthetic")
    with pytest.raises(reuse.ReuseError): guard(None,None,"UPDATE t",None,context(unscoped,[{"id":new}]),False)


@pytest.mark.parametrize("shape",["multi_and","duplicate_and","or","single_or","nested_and","grouping","missing"])
def test_compound_or_ambiguous_where_is_rejected(shape):
    table = m.LeaveRequest.__table__
    key = uuid.uuid4()
    guard = reuse.WriteGuard({table.name:{}})
    guard.inserted[table.name] = {str(key)}
    condition = table.c.id == sa.bindparam("pk")
    raw = BooleanClauseList._construct_raw
    shapes = {"multi_and":sa.and_(condition,table.c.status == "pending"),
        "duplicate_and":raw(operators.and_,[condition,condition]),
        "or":sa.or_(condition,table.c.status == "pending"),"single_or":raw(operators.or_,[condition]),
        "nested_and":raw(operators.and_,[raw(operators.and_,[condition])]),"grouping":Grouping(condition)}
    query = sa.update(table).values(reason="Synthetic")
    if shape != "missing": query = query.where(shapes[shape])
    with pytest.raises(reuse.ReuseError) as error:
        guard(None,None,"UPDATE t",None,context(query,[{"pk":key}]),False)
    assert error.value.code == "UNSCOPED_UPDATE_REJECTED"


def test_single_and_wrapper_still_rejects_baseline_even_if_registered():
    table = m.LeaveRequest.__table__
    key = uuid.uuid4()
    guard = reuse.WriteGuard({table.name:{str(key):"protected"}})
    guard.inserted[table.name] = {str(key)}
    where = BooleanClauseList._construct_raw(operators.and_,[table.c.id == sa.bindparam("pk")])
    query = sa.update(table).where(where).values(reason="Synthetic")
    with pytest.raises(reuse.ReuseError) as error: guard(None,None,"UPDATE t",None,context(query,[{"pk":key}]),False)
    assert error.value.code == "BASELINE_UPDATE_REJECTED"


@pytest.mark.parametrize("kind",["foreign_schema","non_primary_key","unbound_literal","unbound_column"])
def test_pk_table_schema_and_bound_parameter_checks_cannot_be_bypassed(kind):
    table = m.LeaveRequest.__table__
    key = uuid.uuid4()
    guard = reuse.WriteGuard({table.name:{}}); guard.inserted[table.name] = {str(key)}
    other = sa.Table(table.name,sa.MetaData(),sa.Column("id",sa.Uuid(),primary_key=True),schema="other")
    where = {"foreign_schema":other.c.id == sa.bindparam("pk"),"non_primary_key":table.c.requester_id == sa.bindparam("pk"),
        "unbound_literal":table.c.id == sa.literal_column("'not-a-bound-parameter'"),
        "unbound_column":table.c.id == table.c.requester_id}[kind]
    with pytest.raises(reuse.ReuseError) as error:
        guard(None,None,"UPDATE t",None,context(sa.update(table).where(where).values(reason="Synthetic"),[{"pk":key}]),False)
    assert error.value.code == "UNSCOPED_UPDATE_REJECTED"


def test_missing_bound_id_is_rejected():
    table = m.LeaveRequest.__table__
    guard = reuse.WriteGuard({table.name:{}})
    query = sa.update(table).where(table.c.id == sa.bindparam("pk")).values(reason="Synthetic")
    with pytest.raises(reuse.ReuseError) as error: guard(None,None,"UPDATE t",None,context(query,[{}]),False)
    assert error.value.code == "UNBOUND_WRITE_REJECTED"


@pytest.mark.parametrize("code",["UNSCOPED_UPDATE_REJECTED","BASELINE_UPDATE_REJECTED","private-unapproved-value"])
def test_error_report_adds_only_allowlisted_guard_codes(code):
    result = runner.Results()
    error = reuse.ReuseError(code)
    hook = result.pytest_runtest_makereport(SimpleNamespace(name="test_known_guard"),SimpleNamespace(excinfo=SimpleNamespace(value=error)))
    next(hook)
    with pytest.raises(StopIteration): hook.send(SimpleNamespace(get_result=lambda:SimpleNamespace(failed=True,when="call")))
    record = result.error_codes[0]
    if code.startswith("private"):
        assert "guard_failure_code" not in record and code not in repr(record)
    else: assert record["guard_failure_code"] == code
    assert record["exception_type"] == "ReuseError" and record["sqlstate"] is None


@pytest.mark.parametrize("sql",["DELETE FROM x","DROP SCHEMA x","CREATE ROLE x","ALTER ROLE x","SET ROLE x",
    "TRUNCATE x","UPDATE x SET a=1","SELECT 1;DELETE FROM x"])
def test_guard_blocks_destructive_ddl_role_and_raw_write_sql(sql):
    with pytest.raises(reuse.ReuseError): reuse.WriteGuard({})(None,None,sql,None,SimpleNamespace(compiled=None),False)


def test_only_specific_constraint_deferral_is_allowed():
    guard = reuse.WriteGuard({})
    for mode in ("DEFERRED","IMMEDIATE"):
        guard(None,None,'SET CONSTRAINTS "team_attendance"."fk_leave_segments_request_identity" '+mode,None,None,False)
    with pytest.raises(reuse.ReuseError): guard(None,None,"SET CONSTRAINTS ALL DEFERRED",None,SimpleNamespace(compiled=None),False)


def test_unit_parser_preserves_approved_semantics_and_grouping():
    model = next(c for c in m.LeaveSegment.__table__.constraints if str(c.name) == "ck_leave_segments_day_or_hourly_units")
    expression = "((((kind)::text = 'full_day'::text) AND (day_quantity = (1)::numeric) AND (duration_minutes = ANY (ARRAY[360,480]))) OR (((kind)::text = 'hourly'::text) AND (day_quantity = (0)::numeric) AND (duration_minutes >= 60)))"
    assert reuse.unit_expression(expression) == reuse.unit_expression(str(model.sqltext))
    assert reuse.unit_expression(expression.replace(">= 60",">= 61")) != reuse.unit_expression(str(model.sqltext))
    assert reuse.unit_expression("kind='full_day' AND (day_quantity=1 OR duration_minutes=360)") != reuse.unit_expression("(kind='full_day' AND day_quantity=1) OR duration_minutes=360")


def test_reuse_source_has_no_resource_or_migration_mutation_calls():
    tree = ast.parse(Path(reuse.__file__).read_text(encoding="utf8"))
    forbidden = {"provision","migration","upgrade","downgrade","drop","drop_all","delete","unlink","rmtree","reset_empty_schema"}
    assert not any(isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr in forbidden for n in ast.walk(tree))


def test_no_terminal_stops_before_password_and_database(monkeypatch):
    monkeypatch.setattr(reuse.sys,"stdin",SimpleNamespace(isatty=lambda:False))
    assert reuse.main(reuse.DATABASE,reuse.ROLE,reuse.HOST,reuse.PORT) == 2


@pytest.mark.parametrize("password",["",None])
def test_missing_password_stops_without_connecting_or_persisting(monkeypatch,password):
    reports = []
    monkeypatch.setattr(reuse.sys,"stdin",SimpleNamespace(isatty=lambda:True))
    monkeypatch.setattr(reuse.os,"environ",{})
    monkeypatch.setattr("builtins.input",lambda *args:reuse.DATABASE)
    monkeypatch.setattr(reuse.getpass,"getpass",lambda *args:password)
    monkeypatch.setattr(runner.foundation,"finalize_report",lambda report,*args:reports.append(deepcopy(report)))
    assert reuse.main(reuse.DATABASE,reuse.ROLE,reuse.HOST,reuse.PORT) == 1
    assert reports[0]["failure_code"] == "TEST_ROLE_PASSWORD_REQUIRED"
    assert reports[0]["completed"] is False and reports[0]["operations"]["migrations"] == "NOT_RUN"


@pytest.mark.parametrize("failure",["identity","locked","other_sessions","schema","baseline"])
def test_preflight_failure_cannot_reach_application_or_test_writes(monkeypatch,tmp_path,failure):
    reports = []
    monkeypatch.setattr(reuse.sys,"stdin",SimpleNamespace(isatty=lambda:True))
    monkeypatch.setattr(reuse.os,"environ",{})
    monkeypatch.setattr("builtins.input",lambda *args:reuse.DATABASE)
    monkeypatch.setattr(reuse.getpass,"getpass",lambda *args:"offline-placeholder-not-a-real-password")
    control = SimpleNamespace(close=Mock(),scalar=Mock(side_effect=[failure != "locked",1 if failure == "other_sessions" else 0]))
    engine = SimpleNamespace(connect=Mock(return_value=control))
    monkeypatch.setattr(reuse.sa,"create_engine",lambda *args,**kwargs:engine)
    monkeypatch.setattr(reuse.sa.event,"listen",Mock())
    monkeypatch.setattr(reuse.sa.event,"remove",Mock())
    def identity(c):
        if failure == "identity": raise reuse.ReuseError("DIRECT_TEST_ROLE_REQUIRED")
    def schema(*args):
        if failure == "schema": raise reuse.ReuseError("MIGRATION_HEAD_REJECTED")
        return {"migration":"0002_defer_leave_request_fk"}
    monkeypatch.setattr(reuse,"login_identity",identity)
    monkeypatch.setattr(reuse,"verify_disposable",Mock())
    monkeypatch.setattr(runner,"verify_privileges",Mock())
    monkeypatch.setattr(reuse,"verify_schema",schema)
    monkeypatch.setattr(reuse,"baseline_rows",lambda *args:{})
    monkeypatch.setattr(reuse,"fingerprints",lambda *args:{})
    monkeypatch.setattr(reuse,"catalog_state",lambda *args:{k:[] for k in
        ("relations","functions","triggers","constraints","permissions")})
    monkeypatch.setattr(reuse,"receipt_root",lambda:tmp_path/"receipts")
    application = Mock(side_effect=AssertionError("Application/fixtures must not start"))
    tests = Mock(side_effect=AssertionError("Tests must not start"))
    monkeypatch.setattr(reuse,"create_app",application)
    monkeypatch.setattr(runner,"integration_suite",tests)
    monkeypatch.setattr(runner.foundation,"finalize_report",lambda report,*args:reports.append(deepcopy(report)))
    assert reuse.main(reuse.DATABASE,reuse.ROLE,reuse.HOST,reuse.PORT) == 1
    application.assert_not_called(); tests.assert_not_called()
    assert reports[0]["completed"] is False and "offline-placeholder" not in repr(reports[0])
    assert reports[0]["operations"] == {"provision":"NOT_RUN","migrations":"NOT_RUN","cleanup":"NOT_RUN"}


def test_reuse_fixture_does_not_reseed_or_claim_resource_creation(monkeypatch):
    path = Path(__file__).with_name("test_leave_postgresql.py")
    spec = importlib.util.spec_from_file_location("offline_reuse_fixture",path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    connection = SimpleNamespace(__enter__=lambda self:self,__exit__=lambda *args:None)
    class ReadConnection:
        def __enter__(self): return connection
        def __exit__(self,*args): pass
    engine = SimpleNamespace(connect=lambda:ReadConnection())
    url = SimpleNamespace(host=reuse.HOST,port=reuse.PORT,database=reuse.DATABASE,username=reuse.ROLE)
    ids = {name:uuid.uuid4() for name in ("leader","director","type","medical","year")}
    receipt = {"mode":"verified_existing_focused","test":runner.FOCUSED_TEST,"app":object(),"engine":engine,
        "url":url,"inventory":{},"ids":ids,"run_id":str(uuid.uuid4()),"lifecycle":SimpleNamespace(assert_active=Mock())}
    monkeypatch.setattr(runner,"RUN_CONTEXT",receipt)
    monkeypatch.setattr(reuse,"login_identity",Mock())
    monkeypatch.setattr(module,"verify_disposable",Mock())
    monkeypatch.setattr(runner,"verify_privileges",Mock())
    result = module.leave_database.__wrapped__()
    assert result.ids == ids and result.engine is engine
    receipt["lifecycle"].assert_active.assert_called_once_with(receipt["run_id"])
    assert "resource_status" not in receipt
