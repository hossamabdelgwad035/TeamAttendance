"""One narrowly scoped retained-baseline verification. Never provisions or migrates."""
import getpass
import os
from pathlib import Path
import re
import sys
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid
import warnings
from contextlib import ExitStack

import sqlalchemy as sa
from sqlalchemy.engine import Engine, URL
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BindParameter, BinaryExpression, BooleanClauseList
from app import create_app, models as m
from app.extensions import db
from app.local_maintenance import PREFIX, verify_local_target
from app.local_postgres import snapshot, verify_disposable
from app.leave.services import policy, snapshot as request_snapshot
from app.attendance.rules import retention
from scripts.leave_validation_receipts import ReceiptStore, ReceiptError, SessionLifecycle, digest

DATABASE = "teamattendance_test_60ef2737f0494773"
ROLE = "teamattendance_test_role_60ef2737f0494773"
HOST, PORT = "127.0.0.1", 5432
UTC = timezone.utc
NOW = datetime(2030,1,1,5,tzinfo=UTC)
COUNTS = {"users":3,"schedule_rules":1,"workdays":2,"leave_types":2,"leave_years":1,
    "leave_accounts":1,"leave_ledger_entries":1,"leave_requests":1,"leave_segments":2,
    "notifications":1,"audit_logs":1}


class ReuseError(RuntimeError):
    def __init__(self,code):
        super().__init__("Retained isolated test verification stopped; details suppressed.")
        self.code = code


def require(condition,code):
    if condition is not True: raise ReuseError(code)


def target(database,role,host,port):
    require((database,role,host,port) == (DATABASE,ROLE,HOST,PORT),"EXACT_REUSE_TARGET_REQUIRED")


def login_identity(connection):
    row = connection.execute(sa.text("SELECT session_user, current_user")).one()
    require(tuple(row) == (ROLE,ROLE),"DIRECT_TEST_ROLE_REQUIRED")


def fingerprints(connection):
    """Hash on the server: credential hashes/row contents never leave PostgreSQL here."""
    return {table.name:{str(row[0]):row[1] for row in connection.exec_driver_sql(
        "SELECT id, encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') FROM \"team_attendance\".\""+table.name+'" t')}
        for table in db.metadata.tables.values()}


def verify_protected(before,after,inserted):
    require(set(before) == set(after),"BASELINE_TABLE_SET_CHANGED")
    for name,rows in before.items():
        require(all(after[name].get(key) == digest for key,digest in rows.items()),"PROTECTED_BASELINE_CHANGED")
        require(set(after[name])-set(rows) <= inserted.get(name,set()),"UNREGISTERED_TEST_ROWS")


def expected_snapshot(day):
    start = datetime.combine(day,time(8),UTC)
    return {"work_date":day.isoformat(),"kind":"normal","revision":1,"working":True,
        "start":start.isoformat(),"end":(start+timedelta(hours=6)).isoformat(),
        "scheduled_minutes":360,"timezone":"Africa/Cairo","grace_minutes":15}


def baseline_rows(connection):
    rows = {}
    for table in db.metadata.tables.values():
        count = connection.scalar(sa.select(sa.func.count()).select_from(table))
        require(count == COUNTS.get(table.name,0),"RETAINED_BASELINE_COUNTS_REJECTED")
        if count:
            columns = [c for c in table.columns if table.name != "users" or c.name != "password_hash"]
            if table.name == "users":
                columns.append(table.c.password_hash.like("scrypt:%").label("credential_shape_valid"))
            rows[table.name] = [dict(row) for row in connection.execute(sa.select(*columns)).mappings()]
    return rows


def receipt_root():
    """Stable private local location, outside the project and disposable TEMP reports."""
    parent = Path(os.environ.get("LOCALAPPDATA") or Path.home()/".local"/"state")
    return parent/"TeamAttendance"/"validation-receipts"/DATABASE


def catalog_fingerprint(catalog):
    return digest({k: catalog[k] for k in ("relations", "functions", "triggers", "constraints", "permissions")})


def registered_baseline_rows(connection, baseline):
    """Select ONLY immutable original IDs; callers must first verify the full receipt inventory.

    The original exact-count reader remains unchanged for first enrollment.
    Every subsequent row outside these IDs must have a reconciled ownership receipt.
    """
    rows = {}
    for table in db.metadata.tables.values():
        keys = [uuid.UUID(key) for key in baseline[table.name]]
        require(len(keys) == COUNTS.get(table.name,0), "RETAINED_BASELINE_COUNTS_REJECTED")
        if keys:
            columns = [c for c in table.columns if table.name != "users" or c.name != "password_hash"]
            if table.name == "users":
                columns.append(table.c.password_hash.like("scrypt:%").label("credential_shape_valid"))
            rows[table.name] = [dict(row) for row in connection.execute(
                sa.select(*columns).where(table.c.id.in_(keys))).mappings()]
    return rows


def enroll_or_reconcile(store, connection, actual, catalog):
    """Never enroll additions from old unregistered runs, even if they look synthetic."""
    fingerprint = catalog_fingerprint(catalog)
    if store.new:
        ids = validate_baseline(baseline_rows(connection))
        require(all(len(actual[t]) == COUNTS.get(t,0) for t in actual), "RETAINED_BASELINE_COUNTS_REJECTED")
        store.initialize(actual, fingerprint)
    else:
        store.reconcile(actual, fingerprint)
        ids = validate_baseline(registered_baseline_rows(connection, store.state["baseline"]))
    require(actual == store.expected(), "RETAINED_RECEIPT_INVENTORY_REJECTED")
    return ids


def validate_baseline(rows):
    """Accept exactly the failed single-test recipe, not arbitrary nonempty test data."""
    require(set(rows) == set(COUNTS),"RETAINED_BASELINE_TABLES_REJECTED")
    require(all(len(rows[k]) == v for k,v in COUNTS.items()),"RETAINED_BASELINE_COUNTS_REJECTED")
    users = {r["role"]:r for r in rows["users"]}
    require(set(users) == {"employee","team_leader","director"},"SYNTHETIC_USERS_REJECTED")
    for role,u in users.items():
        require(u["status"] == "active" and u["display_name"] == "Synthetic "+role
            and u["email_normalized"] == u["id"].hex+"@example.invalid"
            and u["session_version"] == 1 and u["must_change_password"] is False
            and u["credential_shape_valid"] is True and u["created_at"] == NOW-timedelta(days=10000)
            and all(u.get(k) is None for k in ("password_changed_at","disabled_at","deleted_at","recoverable_until","anonymized_at","created_by_id")),
            "SYNTHETIC_USERS_REJECTED")
    leader,employee = users["team_leader"]["id"],users["employee"]["id"]
    types = {r["code"]:r for r in rows["leave_types"]}
    require(set(types) == {"synthetic_annual","synthetic_medical"},"SYNTHETIC_TYPES_REJECTED")
    for code,t in types.items():
        medical = code == "synthetic_medical"
        require(t["name"] == ("Synthetic medical" if medical else "Synthetic annual")
            and t["is_active"] is True and t["deducts_balance"] is True and t["is_sick"] == medical
            and t["requires_medical_document"] == medical and t["is_annual"] != medical
            and t["created_by_id"] == leader,"SYNTHETIC_TYPES_REJECTED")
    annual = types["synthetic_annual"]
    year,rule,account,entry,request,notice,audit = (rows[k][0] for k in
        ("leave_years","schedule_rules","leave_accounts","leave_ledger_entries","leave_requests","notifications","audit_logs"))
    require((year["code"],year["starts_on"],year["ends_on"],year["status"],year["reason"],year["created_by_id"])
        == ("synthetic2030",date(2030,1,1),date(2030,12,31),"open","Synthetic validation year",leader)
        and year["closed_at"] is None and year["ledger_retain_until"] is None,"SYNTHETIC_YEAR_REJECTED")
    require((rule["effective_from"],rule["start_local"],rule["end_local"],rule["timezone_name"],rule["grace_minutes"],
        rule["created_by_id"],rule["reason"]) == (date(2000,1,1),time(10),time(16),"Africa/Cairo",15,leader,"Synthetic schedule"),
        "SYNTHETIC_SCHEDULE_REJECTED")
    days = sorted(rows["workdays"],key=lambda r:r["work_date"])
    segments = sorted(rows["leave_segments"],key=lambda r:r["work_date"])
    require([r["work_date"] for r in days] == [date(2030,1,6),date(2030,1,7)],"SYNTHETIC_DATES_REJECTED")
    for day,segment in zip(days,segments):
        start = datetime.combine(day["work_date"],time(8),UTC)
        require(day["kind"] == "normal" and day["is_working_day"] is True and day["schedule_rule_id"] == rule["id"]
            and day["holiday_id"] is None and day["start_local"] == time(10) and day["end_local"] == time(16)
            and day["starts_at"] == start and day["ends_at"] == start+timedelta(hours=6)
            and day["scheduled_minutes"] == 360 and day["revision"] == 1 and day["history"] == []
            and day["changed_by_id"] == leader and day["reason"] == "من الجدول المعتمد","SYNTHETIC_WORKDAYS_REJECTED")
        require(segment["request_id"] == request["id"] and segment["user_id"] == employee
            and segment["kind"] == "full_day" and segment["status"] == "pending"
            and segment["workday_id"] == day["id"] and segment["work_date"] == day["work_date"]
            and segment["leave_year_id"] == year["id"] and segment["starts_at"] == start
            and segment["ends_at"] == start+timedelta(hours=6) and segment["day_quantity"] == 1
            and segment["duration_minutes"] == 360 and segment["schedule_snapshot"] == expected_snapshot(day["work_date"]),
            "SYNTHETIC_SEGMENTS_REJECTED")
    expected_policy = {**policy(SimpleNamespace(**annual)),"current_segment_ids":[str(s["id"]) for s in segments]}
    require(request["requester_id"] == employee and request["leave_type_id"] == annual["id"]
        and request["kind"] == "full_day" and request["status"] == "pending" and request["revision"] == 1
        and request["reason"] == "Synthetic leave" and request["policy_snapshot"] == expected_policy
        and request["submitted_at"] == NOW and request["updated_at"] == NOW and request["attendance_review_required"] is False
        and request["retain_until"] == retention(date(2030,1,7),6)
        and all(request[k] is None for k in ("reviewed_by_id","reviewed_at","decision_reason","late_submission_approved_by_id",
            "late_submission_reason","late_submission_approved_at","negative_balance_approved_by_id",
            "negative_balance_reason","negative_balance_approved_at")),"SYNTHETIC_REQUEST_REJECTED")
    require(account["user_id"] == employee and account["leave_type_id"] == annual["id"] and account["leave_year_id"] == year["id"]
        and all(account[k] is None for k in ("final_balance_days","summarized_at","ledger_retain_until")),"SYNTHETIC_ACCOUNT_REJECTED")
    require(entry["account_id"] == account["id"] and entry["entry_type"] == "grant" and entry["days_delta"] == 20
        and entry["actor_id"] == leader and entry["reason"] == "Synthetic fixture only" and entry["effective_at"] == NOW
        and all(entry[k] is None for k in ("leave_segment_id","adjustment_id","cancellation_segment_id","impact_review_id","reverses_entry_id")),
        "SYNTHETIC_LEDGER_REJECTED")
    require(notice["recipient_id"] == leader and notice["event_key"] == "leave_submitted:"+str(request["id"])
        and notice["notification_type"] == "leave_submitted" and notice["entity_type"] == "leave_requests"
        and notice["entity_id"] == request["id"] and notice["safe_payload"] == {"status":"pending"}
        and notice["created_at"] == NOW and notice["expires_at"] == NOW+timedelta(days=30)
        and notice["read_at"] is None and notice["broadcast_at"] is None and notice["delivery_attempts"] == 0,
        "SYNTHETIC_NOTIFICATION_REJECTED")
    original = SimpleNamespace(**{**request,"segments":[SimpleNamespace(**{**s,"day_quantity":Decimal(1),
        "starts_at":s["starts_at"].astimezone(UTC),"ends_at":s["ends_at"].astimezone(UTC)}) for s in segments]})
    require(audit["actor_id"] == employee and audit["actor_role_snapshot"] == "employee"
        and audit["action"] == "leave_request_created" and audit["entity_type"] == "leave_requests"
        and audit["entity_id"] == request["id"] and audit["reason"] == "Synthetic leave"
        and audit["old_values"] is None and audit["new_values"] == request_snapshot(original),"SYNTHETIC_AUDIT_REJECTED")
    return {"leader":leader,"director":users["director"]["id"],"type":annual["id"],
        "medical":types["synthetic_medical"]["id"],"year":year["id"]}


class WriteGuard:
    """Permit only focused-test inserts and updates to its own newly inserted drafts."""
    def __init__(self,protected):
        self.protected = protected
        self.inserted = {}

    def __call__(self,connection,cursor,statement,parameters,context,executemany):
        text = statement.lstrip().upper()
        if text.startswith(("SELECT ","SHOW ")):
            require(not re.search(r"(?i);\s*\S",statement),"MULTI_STATEMENT_REJECTED")
            return
        if re.fullmatch(r'SET CONSTRAINTS "team_attendance"\."fk_leave_segments_request_identity" (DEFERRED|IMMEDIATE)',statement.strip()): return
        compiled = getattr(context,"compiled",None)
        query = getattr(compiled,"statement",None)
        table = getattr(query,"table",None)
        require(table is not None and table.schema == "team_attendance","REUSE_SQL_REJECTED")
        allowed = {"users","leave_accounts","leave_ledger_entries","leave_requests","leave_segments","notifications","audit_logs"}
        require(table.name in allowed,"REUSE_TABLE_WRITE_REJECTED")
        rows = getattr(context,"compiled_parameters",None)
        require(isinstance(rows,list) and bool(rows),"UNBOUND_WRITE_REJECTED")
        if getattr(query,"is_insert",False):
            for row in rows:
                key = str(row.get("id"))
                require(isinstance(row.get("id"),uuid.UUID) and key not in self.protected[table.name],"BASELINE_INSERT_REJECTED")
                self.inserted.setdefault(table.name,set()).add(key)
            return
        require(getattr(query,"is_update",False) and table.name in {"leave_requests","leave_segments"},"BASELINE_UPDATE_REJECTED")
        where = query.whereclause
        # ORM persistence retains an AND container even for its single PK clause.
        # Unwrap exactly that one layer; no OR, multiple clauses or nested wrappers.
        if isinstance(where,BooleanClauseList) and where.operator is operators.and_ and len(where.clauses) == 1:
            where = where.clauses[0]
        require(isinstance(where,BinaryExpression) and where.operator is operators.eq
            and isinstance(where.right,BindParameter) and getattr(where.left,"name",None) == "id"
            and getattr(where.left,"primary_key",False) is True
            and getattr(getattr(where.left,"table",None),"name",None) == table.name
            and getattr(getattr(where.left,"table",None),"schema",None) == table.schema
            and where.left.compare(table.c.id),"UNSCOPED_UPDATE_REJECTED")
        key_name = compiled.bind_names.get(where.right)
        require(isinstance(key_name,str) and bool(key_name),"UNBOUND_WRITE_REJECTED")
        for row in rows:
            require(key_name in row,"UNBOUND_WRITE_REJECTED")
            key = str(row[key_name])
            require(key in self.inserted.get(table.name,set()) and key not in self.protected[table.name],"BASELINE_UPDATE_REJECTED")


def unit_expression(expression):
    """Parse only this small CHECK grammar, preserving AND/OR grouping and bounds."""
    expression = re.sub(r"::(?:text|numeric|integer)\b","",expression,flags=re.I)
    matches = list(re.finditer(r"'[a-z_]+'|[a-z_]+|\d+|>=|=|[(),\[\]]",expression,re.I))
    offset = 0
    for match in matches:
        require(not expression[offset:match.start()].strip(),"UNIT_CHECK_DEFINITION_REJECTED")
        offset = match.end()
    require(not expression[offset:].strip(),"UNIT_CHECK_DEFINITION_REJECTED")
    tokens = [m.group().lower() for m in matches]
    position = 0
    def peek(): return tokens[position] if position<len(tokens) else None
    def take(expected=None):
        nonlocal position
        value = peek()
        require(value is not None and (expected is None or expected == value),"UNIT_CHECK_DEFINITION_REJECTED")
        position += 1
        return value
    def combine(op,values):
        flattened = []
        for value in values:
            flattened.extend(value[1] if isinstance(value,tuple) and value[0] == op else [value])
        return flattened[0] if len(flattened) == 1 else (op,tuple(flattened))
    def atom():
        if peek() == "(":
            take("("); result = disjunction(); take(")")
            return result
        value = take()
        require(value not in {"and","or",",", ")", "]"},"UNIT_CHECK_DEFINITION_REJECTED")
        return value
    def comparison():
        left = atom()
        if peek() not in {"=",">=","in"}: return left
        op = take()
        if op == "in" or (op == "=" and peek() == "any"):
            array = op == "="
            if array: take("any"); take("("); take("array"); take("[")
            else: take("(")
            values = [atom()]
            while peek() == ",": take(","); values.append(atom())
            if array: take("]"); take(")")
            else: take(")")
            return ("in",left,tuple(values))
        return (op,left,atom())
    def conjunction():
        values = [comparison()]
        while peek() == "and": take("and"); values.append(comparison())
        return combine("and",values)
    def disjunction():
        values = [conjunction()]
        while peek() == "or": take("or"); values.append(conjunction())
        return combine("or",values)
    result = disjunction()
    require(position == len(tokens),"UNIT_CHECK_DEFINITION_REJECTED")
    return result


def catalog_state(connection,url):
    result = snapshot(connection,url)
    result["constraints"] = [tuple(row) for row in connection.execute(sa.text("""SELECT c.conname,c.contype,
        c.convalidated,pg_get_constraintdef(c.oid) FROM pg_constraint c
        JOIN pg_namespace n ON n.oid=c.connamespace WHERE n.nspname='team_attendance' ORDER BY c.conname,c.conrelid"""))]
    result["permissions"] = [tuple(row) for row in connection.execute(sa.text("""
        SELECT 'database',datname,datdba,datacl::text FROM pg_database WHERE datname=current_database()
        UNION ALL SELECT 'schema',nspname,nspowner,nspacl::text FROM pg_namespace WHERE nspname='team_attendance'
        UNION ALL SELECT 'relation',c.relname,c.relowner,c.relacl::text FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='team_attendance' ORDER BY 1,2"""))]
    return result


def verify_schema(engine,connection,url,foundation):
    result = foundation.verify_actual_schema(engine,url)
    require(result["migration"] == "0002_defer_leave_request_fk","MIGRATION_HEAD_REJECTED")
    inspector = sa.inspect(connection)
    for table in db.metadata.tables.values():
        require({c["name"] for c in inspector.get_check_constraints(table.name,schema="team_attendance")}
            == {str(c.name) for c in table.constraints if isinstance(c,sa.CheckConstraint)},"CHECK_NAMES_REJECTED")
    flags = connection.execute(sa.text("""SELECT condeferrable,condeferred,confdeltype,confupdtype,convalidated
        FROM pg_constraint WHERE conrelid='team_attendance.leave_segments'::regclass
        AND conname='fk_leave_segments_request_identity'""")).one()
    require(tuple(flags) == (True,False,"r","a",True),"IDENTITY_CONSTRAINT_REJECTED")
    fk = next((f for f in inspector.get_foreign_keys("leave_segments",schema="team_attendance")
        if f["name"] == "fk_leave_segments_request_identity"),{})
    require(fk.get("constrained_columns") == ["request_id","user_id","kind"]
        and fk.get("referred_schema") == "team_attendance" and fk.get("referred_table") == "leave_requests"
        and fk.get("referred_columns") == ["id","requester_id","kind"],"IDENTITY_CONSTRAINT_REJECTED")
    require(connection.scalar(sa.text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='team_attendance'")) == ROLE,
        "SCHEMA_OWNER_REJECTED")
    require(connection.scalar(sa.text("""SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='team_attendance' AND pg_get_userbyid(c.relowner)<>:role"""),{"role":ROLE}) == 0,
        "APPLICATION_OBJECT_OWNER_REJECTED")
    definition = connection.scalar(sa.text("""SELECT pg_get_expr(conbin,conrelid) FROM pg_constraint
        WHERE conrelid='team_attendance.leave_segments'::regclass AND conname='ck_leave_segments_day_or_hourly_units'"""))
    expected = next(c for c in m.LeaveSegment.__table__.constraints if str(c.name) == "ck_leave_segments_day_or_hourly_units")
    require(isinstance(definition,str) and unit_expression(definition) == unit_expression(str(expected.sqltext)),"UNIT_CHECK_DEFINITION_REJECTED")
    return result


def main(database,role,host,port):
    from scripts import validate_leave_postgresql as runner
    target(database,role,host,port)
    if not sys.stdin.isatty():
        print("STOP: PRIVATE_INTERACTIVE_TERMINAL_REQUIRED; no connection attempted.")
        return 2
    report = {"mode":"reuse_existing_focused_only","database":DATABASE,"role":ROLE,"host":HOST,"port":PORT,
        "scope":runner.FOCUSED_TEST,"stage":"preflight","completed":False,
        "operations":{k:"NOT_RUN" for k in ("provision","migrations","cleanup")},"checks":{},
        "run_id":str(uuid.uuid4())}
    path = Path(tempfile.gettempdir())/("TeamAttendance-leave-reuse-"+uuid.uuid4().hex+".json")
    engine,control,app,connect_guard,write_guard = None,None,None,None,None
    environment = {}
    before,catalog = None,None
    resources = ExitStack()
    receipts,lifecycle,run_id = None,None,None
    try:
        require(not any(k.startswith("PG") and v for k,v in os.environ.items()),"AMBIENT_LIBPQ_SETTINGS_REJECTED")
        require(input("Type the exact retained database name to confirm reuse: ") == DATABASE,"CONFIRMATION_REJECTED")
        with warnings.catch_warnings():
            warnings.simplefilter("error",getpass.GetPassWarning)
            password = getpass.getpass("Existing isolated TEST ROLE password (hidden; never saved): ")
        require(isinstance(password,str) and bool(password),"TEST_ROLE_PASSWORD_REQUIRED")
        url = URL.create("postgresql+psycopg2",username=ROLE,password=password,host=HOST,port=PORT,database=DATABASE,query={"sslmode":"disable"})
        password = None
        connect_guard = runner.guard_connection(DATABASE,ROLE)
        sa.event.listen(Engine,"do_connect",connect_guard)
        engine = sa.create_engine(url,hide_parameters=True,connect_args={"hostaddr":HOST,"connect_timeout":5})
        sa.event.listen(engine,"do_connect",runner.timeout_parameters)
        control = engine.connect()
        login_identity(control)
        verify_disposable(control,url)
        runner.verify_privileges(control)
        require(control.scalar(sa.text("SELECT pg_try_advisory_xact_lock(184712,6004773)")) is True,"REUSE_ALREADY_RUNNING")
        require(control.scalar(sa.text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()")) == 0,
            "OTHER_DATABASE_SESSIONS_REJECTED")
        report["checks"]["identity_privileges_exclusive_run"] = "PASSED"
        report["objects"] = verify_schema(engine,control,url,runner.foundation)
        report["checks"]["schema_head_constraints"] = "PASSED"
        before = fingerprints(control)
        catalog = catalog_state(control,url)
        receipts = resources.enter_context(ReceiptStore(receipt_root(),
            {"database":DATABASE,"role":ROLE,"host":HOST,"port":PORT},before))
        ids = enroll_or_reconcile(receipts,control,before,catalog)
        run_id = receipts.start(report["run_id"])
        report["checks"]["durable_receipts_reconciled"] = "PASSED"
        report["checks"]["retained_synthetic_baseline"] = "PASSED"
        settings = {PREFIX+"DATABASE":DATABASE,PREFIX+"ROLE":ROLE,PREFIX+"PASSWORD":url.password,
            PREFIX+"APPROVED_DATABASE":DATABASE,"PYTEST_DISABLE_PLUGIN_AUTOLOAD":"1","PYTEST_ADDOPTS":"","PYTEST_PLUGINS":""}
        environment = {k:os.environ.get(k) for k in settings}
        os.environ.update(settings)
        app = create_app(local_maintenance=True)
        with app.app_context():
            db.engine.hide_parameters = True
            sa.event.listen(db.engine,"do_connect",runner.timeout_parameters)
            verify_local_target()
            login_identity(db.session.connection())
            runner.verify_privileges(db.session.connection())
            db.session.rollback()
        # Install before any fixture writes; reject DDL/deletion and baseline UPDATEs.
        write_guard = WriteGuard(before)
        sa.event.listen(Engine,"before_cursor_execute",write_guard)
        with app.app_context():
            lifecycle = SessionLifecycle(receipts,run_id,db.engine,write_guard,fingerprints)
            resources.enter_context(lifecycle.installed())
        verify_protected(before,fingerprints(control),{})
        runner.RUN_CONTEXT = {"mode":"verified_existing_focused","app":app,"engine":engine,"url":url,
            "inventory":{k:catalog[k] for k in ("relations","functions","triggers","rows")},"ids":ids,
            "protected":before,"test":runner.FOCUSED_TEST,"run_id":run_id,"lifecycle":lifecycle}
        report["stage"] = "focused_test"
        report["tests"] = runner.integration_suite(runner.FOCUSED_TEST)
        report["completed"] = True
    except Exception as error:
        report["error_type"] = type(error).__name__
        if isinstance(error,ReuseError): report["failure_code"] = error.code
        elif isinstance(error,ReceiptError): report["failure_code"] = error.code
        elif isinstance(error,runner.foundation.ValidationFailure): report["tests"] = error.result
        diagnostic = runner.foundation.safe_verification_diagnostics(error)
        if diagnostic: report["verification_diagnostics"] = diagnostic
        sqlstate = getattr(getattr(error,"orig",None),"pgcode",None)
        if isinstance(sqlstate,str) and re.fullmatch(r"[A-Z0-9]{5}",sqlstate): report["sqlstate"] = sqlstate
        if isinstance(error,getpass.GetPassWarning): report["failure_code"] = "PRIVATE_PASSWORD_INPUT_UNAVAILABLE"
        print("STOP: sanitized failure; no retry or resource changes attempted.")
    finally:
        runner.RUN_CONTEXT = None
        if control is not None and before is not None and write_guard is not None:
            try:
                login_identity(control)
                verify_disposable(control,url)
                runner.verify_privileges(control)
                verify_protected(before,fingerprints(control),write_guard.inserted)
                after_catalog = catalog_state(control,url)
                require(all(after_catalog[k] == catalog[k] for k in ("relations","functions","triggers","constraints","permissions")),"SCHEMA_INVENTORY_CHANGED")
                verify_schema(engine,control,url,runner.foundation)
                report["checks"]["protected_baseline_unchanged"] = "PASSED"
            except Exception as error:
                report["completed"] = False
                report["checks"]["protected_baseline_unchanged"] = "FAILED"
                report.setdefault("failure_code",error.code if isinstance(error,ReuseError) else "FINAL_VERIFICATION_FAILED")
        if app is not None:
            try:
                with app.app_context():
                    db.session.remove(); db.engine.dispose()
            except Exception:
                report["application_disposal_failed"],report["completed"] = True,False
        if receipts is not None and run_id is not None and control is not None:
            try:
                # Only read the database: resolve pending COMMIT outcomes, never repair rows.
                login_identity(control)
                verify_disposable(control,url)
                runner.verify_privileges(control)
                receipts.finish(run_id,fingerprints(control),catalog_fingerprint(catalog_state(control,url)),
                                report["completed"])
                report["checks"]["durable_receipt_finalized"] = "PASSED"
            except Exception as error:
                report["completed"] = False
                report["checks"]["durable_receipt_finalized"] = "FAILED"
                report.setdefault("failure_code",error.code if isinstance(error,ReceiptError) else "RECEIPT_FINALIZATION_FAILED")
        try:
            resources.close()
        except Exception:
            report["receipt_close_failed"],report["completed"] = True,False
        if control is not None:
            try: control.close()  # Read-only control transaction releases its advisory lock.
            except Exception:
                report["control_close_failed"],report["completed"] = True,False
        # The shared finalizer clears this process-only URL even though reuse does
        # not consume it. Preserve any inherited value without logging or using it.
        previous_test_url = os.environ.get("TEAMATTENDANCE_TEST_DATABASE_URL")
        runner.foundation.finalize_report(report,path,engine)
        if previous_test_url is not None: os.environ["TEAMATTENDANCE_TEST_DATABASE_URL"] = previous_test_url
        if write_guard is not None: sa.event.remove(Engine,"before_cursor_execute",write_guard)
        if connect_guard is not None: sa.event.remove(Engine,"do_connect",connect_guard)
        for key,previous in environment.items():
            if previous is None: os.environ.pop(key,None)
            else: os.environ[key] = previous
    return 0 if report["completed"] else 1
