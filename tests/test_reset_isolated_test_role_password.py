"""Offline password-reset review. All authentication/SQL/encryption calls are fake."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest
from psycopg2 import sql
from scripts import reset_isolated_test_role_password as reset


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args,**kwargs): pytest.fail("Real authentication and database operations are forbidden")
    monkeypatch.setattr(reset.psycopg2,"connect",forbidden)
    monkeypatch.setattr(reset.getpass,"getpass",forbidden)
    monkeypatch.setattr(reset,"encrypt_password",forbidden)
    monkeypatch.setattr("config.load_dotenv",forbidden)


@pytest.fixture
def prepared(monkeypatch):
    now = datetime(2026,10,31,18,tzinfo=timezone.utc)
    data = SimpleNamespace(address="127.0.0.1/32",port=5432,database=reset.DATABASE,session_user="postgres",current_user="postgres",
        marker=reset.MARKER,owner=reset.ROLE,public_clear=True,superuser=False,createdb=False,createrole=False,
        replication=False,bypass=False,login=True,memberships=False,expiry=now+timedelta(hours=4),now=now,
        lock=True,other_sessions=0,after_expiry_change=False,commit_failure=False,close_failure=False,
        fail_query=None,query_error=None,rollback_failure=False,statements=[],mutations=[])
    class Cursor:
        statusmessage = ""
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def execute(self,statement,params=None):
            data.statements.append((statement,params))
            if isinstance(statement,sql.Composed):
                if data.fail_query == "ALTER": raise data.query_error
                data.mutations.append(statement)
                self.statusmessage = "ALTER ROLE"
            else:
                assert statement.lstrip().startswith("SELECT")
                self.last = statement
                if data.fail_query is not None and data.fail_query in statement: raise data.query_error
        def fetchone(self):
            if "inet_server_addr" in self.last:
                return (data.address,data.port,data.database,data.session_user,data.current_user,True)
            if "FROM pg_catalog.pg_database" in self.last:
                return (123,data.owner,data.marker,"synthetic-owner-acl",data.public_clear)
            if "FROM pg_catalog.pg_roles r" in self.last:
                expiry = data.expiry+timedelta(minutes=1) if data.after_expiry_change and data.mutations else data.expiry
                return (456,reset.ROLE,data.login,data.superuser,data.createdb,data.createrole,data.replication,
                    data.bypass,True,-1,expiry,True,data.memberships,data.now)
            if "pg_try_advisory_xact_lock" in self.last: return (data.lock,)
            if "pg_stat_activity" in self.last: return (data.other_sessions,)
            raise AssertionError("Unexpected synthetic query")
    class Connection:
        autocommit = False
        def __init__(self): self.commits,self.rollbacks,self.closes = 0,0,0
        def cursor(self): return Cursor()
        def commit(self):
            self.commits += 1
            if data.commit_failure: raise RuntimeError("private-driver-details")
        def rollback(self):
            self.rollbacks += 1
            if data.rollback_failure: raise reset.psycopg2.OperationalError("connection already closed; private-rollback-data")
        def close(self):
            self.closes += 1
            if data.close_failure: raise RuntimeError("private-close-details")
    connection = Connection()
    connect = Mock(return_value=connection)
    generator = Mock(return_value="offline-generated-password-do-not-report")
    encryption = Mock(return_value="SCRAM-SHA-256$offline-verifier")
    monkeypatch.setattr(reset,"private_terminal",lambda:True)
    monkeypatch.setattr(reset.os,"environ",{})
    monkeypatch.setattr("builtins.input",lambda *args:reset.ROLE)
    monkeypatch.setattr(reset.getpass,"getpass",lambda *args:"offline-admin-password-do-not-report")
    monkeypatch.setattr(reset.psycopg2,"connect",connect)
    monkeypatch.setattr(reset.secrets,"token_urlsafe",generator)
    monkeypatch.setattr(reset,"encrypt_password",encryption)
    return data,connection,connect,generator,encryption


@pytest.mark.parametrize("field,value",[("database","postgres"),("role","postgres"),("host","localhost"),("host","::1"),("port",5433)])
def test_only_exact_target_permitted(field,value):
    args = dict(database=reset.DATABASE,role=reset.ROLE,host=reset.HOST,port=reset.PORT)
    args[field] = value
    with pytest.raises(reset.ResetStopped): reset.exact_target(**args)


def test_noninteractive_entry_does_not_prompt_or_connect(monkeypatch):
    monkeypatch.setattr(reset,"private_terminal",lambda:False)
    session = reset.ResetSession()
    assert session.prepare()["failure_code"] == "VISIBLE_INTERACTIVE_PYTHON_REQUIRED"
    assert session.report["password_reset"] == "NOT_ATTEMPTED"


@pytest.mark.parametrize("field,value",[("address","10.0.0.1"),("port",5433),("database","postgres"),
    ("session_user",reset.ROLE),("current_user",reset.ROLE),("owner","postgres"),("marker","incorrect"),
    ("public_clear",False),("superuser",True),("createdb",True),("createrole",True),("replication",True),
    ("bypass",True),("memberships",True),("login",False),("lock",False),("other_sessions",1)])
def test_failed_safety_check_cannot_generate_or_change_password(prepared,field,value):
    data,c,connect,generator,encryption = prepared
    setattr(data,field,value)
    session = reset.ResetSession(); session.prepare()
    assert not session.ready and session.report["completed"] is False
    generator.assert_not_called(); encryption.assert_not_called()
    assert not data.mutations and c.commits == 0 and c.closes == 1


@pytest.mark.parametrize("expiry",["expired","missing","extended"])
def test_expiry_is_checked_not_renewed(prepared,expiry):
    data,c,connect,generator,encryption = prepared
    data.expiry = data.now-timedelta(seconds=1) if expiry == "expired" else None if expiry == "missing" else data.now+timedelta(hours=25)
    session = reset.ResetSession(); session.prepare()
    assert session.report["failure_code"] == "TEST_ROLE_EXPIRY_REJECTED"
    assert not data.mutations and c.commits == 0


def test_reset_changes_only_fixed_role_password_and_preserves_expiry(prepared,capsys):
    data,c,connect,generator,encryption = prepared
    old_expiry = data.expiry
    session = reset.ResetSession(); result = session.prepare()
    assert session.ready and result["password_reset"] == "CONFIRMED_COMPLETED" and result["tests"] == "NOT_RUN"
    assert c.commits == 1 and c.rollbacks == 0 and c.closes == 1 and data.expiry == old_expiry
    params = connect.call_args.kwargs
    assert params["host"] == params["hostaddr"] == "127.0.0.1" and params["dbname"] == reset.DATABASE
    assert params["port"] == 5432 and params["user"] == "postgres"
    generator.assert_called_once_with(48)
    encryption.assert_called_once_with("offline-generated-password-do-not-report",reset.ROLE,scope=c,algorithm="scram-sha-256")
    assert len(data.mutations) == 1
    parts = list(data.mutations[0])
    assert [p.string for p in parts if isinstance(p,sql.SQL)] == ["ALTER ROLE "," PASSWORD "]
    assert next(p for p in parts if isinstance(p,sql.Identifier)).strings == (reset.ROLE,)
    assert next(p for p in parts if isinstance(p,sql.Literal)).wrapped == "SCRAM-SHA-256$offline-verifier"
    encoded = json.dumps(result)
    assert "offline-generated" not in encoded and "offline-admin" not in encoded and "SCRAM" not in encoded
    assert not capsys.readouterr().out


def test_metadata_change_rolls_back_password_update(prepared):
    data,c,connect,generator,encryption = prepared
    data.after_expiry_change = True
    session = reset.ResetSession(); session.prepare()
    assert session.report["password_reset"] == "ROLLED_BACK" and session.report["failure_code"] == "ROLE_OR_DATABASE_METADATA_CHANGED"
    assert c.commits == 0 and c.rollbacks == 1 and not session.ready and session._new_password is None


def test_lost_commit_acknowledgement_is_not_claimed_as_success_or_rollback(prepared):
    data,c,connect,generator,encryption = prepared
    data.commit_failure = True
    session = reset.ResetSession(); session.prepare()
    assert session.report["password_reset"] == "COMMIT_OUTCOME_UNKNOWN" and not session.ready
    assert c.rollbacks == 0 and "private-driver-details" not in json.dumps(session.report)


def test_hidden_input_fallback_stops_before_connecting(prepared,monkeypatch):
    data,c,connect,generator,encryption = prepared
    def fail(*args): raise reset.getpass.GetPassWarning("do-not-use-visible-input")
    monkeypatch.setattr(reset.getpass,"getpass",fail)
    session = reset.ResetSession(); session.prepare()
    assert session.report["failure_code"] == "PRIVATE_PASSWORD_INPUT_UNAVAILABLE"
    connect.assert_not_called()


def test_pending_session_handoff_is_only_explicit_and_never_prints_password(prepared,monkeypatch):
    from scripts import leave_postgresql_reuse as reuse
    session = reset.ResetSession(); session.prepare()
    observed = []
    def fake_main(database,role,host,port):
        assert (database,role,host,port) == (reset.DATABASE,reset.ROLE,reset.HOST,reset.PORT)
        assert reuse.getpass.getpass("Existing isolated TEST ROLE password (hidden; never saved): ") == "offline-generated-password-do-not-report"
        observed.append(True)
        return 0
    mocked = Mock(side_effect=fake_main)
    monkeypatch.setattr(reuse,"main",mocked)
    mocked.assert_not_called()
    assert session.run_focused_validation() == 0 and observed == [True]
    assert session._new_password is None and not session.ready
    with pytest.raises(reset.ResetStopped): session.run_focused_validation()


class CodedOperationalError(reset.psycopg2.OperationalError):
    def __init__(self,state,message="sensitive-driver-text-must-not-be-output"):
        super().__init__(message)
        self._state = state
    @property
    def pgcode(self): return self._state


@pytest.mark.parametrize("state,category",[("28P01","AUTHENTICATION_FAILED"),("28000","AUTHORIZATION_REJECTED"),
    ("42501","PERMISSION_DENIED"),("3D000","DATABASE_NOT_FOUND"),("57P03","SERVER_NOT_READY"),
    ("53300","CONNECTION_LIMIT_REACHED"),("08006","CONNECTION_FAILURE"),("57014","QUERY_CANCELLED"),
    ("55P03","LOCK_UNAVAILABLE"),("XX000","DATABASE_ERROR")])
def test_sqlstate_classification_does_not_expose_driver_details(state,category):
    result = reset.safe_failure(CodedOperationalError(state),"admin_connect")
    assert result == {"stage":"admin_connect","category":category,"evidence":"sqlstate","sqlstate":state}


@pytest.mark.parametrize("message,category",[
    ('connection to server at "127.0.0.1", port 5432 failed: FATAL: password authentication failed for user "postgres"',"AUTHENTICATION_FAILED"),
    ('FATAL: no pg_hba.conf entry for host "private-host"',"AUTHORIZATION_REJECTED"),
    ('FATAL: database "private-database" does not exist',"DATABASE_NOT_FOUND"),
    ('FATAL: role "private-role" does not exist',"ROLE_NOT_FOUND"),
    ('FATAL: permission denied for database "private-database"',"PERMISSION_DENIED"),
    ('FATAL: the database system is starting up',"SERVER_NOT_READY"),
    ('connection to server failed: Connection refused',"CONNECTION_REFUSED"),
    ('connection to server failed: timeout expired',"CONNECTION_TIMEOUT"),
    ('could not translate host name "private-host"',"HOST_RESOLUTION_FAILED"),
    ('unrecognized/localized private-driver-text',"CONNECTION_OR_AUTHENTICATION_UNRESOLVED")])
def test_libpq_without_sqlstate_reports_only_fixed_categories(message,category):
    result = reset.safe_failure(reset.psycopg2.OperationalError(message),"admin_connect")
    assert result["category"] == category
    assert result["evidence"] == ("none" if category.endswith("UNRESOLVED") else "driver_message_pattern")
    assert "private" not in json.dumps(result) and "postgres" not in json.dumps(result) and message not in json.dumps(result)


def test_diag_sqlstate_fallback_and_invalid_sqlstate_rejection():
    result = reset.safe_failure(SimpleNamespace(pgcode=None,diag=SimpleNamespace(sqlstate="42501")),"before_role_read")
    assert result["category"] == "PERMISSION_DENIED" and result["sqlstate"] == "42501"
    result = reset.safe_failure(SimpleNamespace(pgcode="private-credential",diag=None),"untrusted-private-stage")
    assert result == {"stage":"unknown","category":"UNCLASSIFIED_FAILURE","evidence":"none"}


@pytest.mark.parametrize("message,category",[("FATAL: password authentication failed for user postgres","AUTHENTICATION_FAILED"),
    ("timeout expired","CONNECTION_TIMEOUT"),("private-driver-details","CONNECTION_OR_AUTHENTICATION_UNRESOLVED")])
def test_connect_failure_identifies_stage_without_retry_or_mutation(prepared,message,category):
    data,c,connect,generator,encryption = prepared
    connect.side_effect = reset.psycopg2.OperationalError(message)
    session = reset.ResetSession(); result = session.prepare()
    assert result["failure_stage"] == result["stage"] == "admin_connect"
    assert result["diagnostic"]["category"] == category
    assert result["password_reset"] == "NOT_ATTEMPTED" and result["checks"] == {} and result["tests"] == "NOT_RUN"
    assert connect.call_count == 1 and not data.mutations and c.commits == 0
    generator.assert_not_called(); encryption.assert_not_called()
    assert "offline-admin" not in json.dumps(result) and "private-driver" not in json.dumps(result)


@pytest.mark.parametrize("query,stage",[("inet_server_addr","before_identity_read"),
    ("FROM pg_catalog.pg_database","before_database_read"),("FROM pg_catalog.pg_roles r","before_role_read")])
def test_metadata_connection_loss_reports_exact_query_stage(prepared,query,stage):
    data,c,connect,generator,encryption = prepared
    data.fail_query,data.query_error = query,reset.psycopg2.OperationalError("server closed the connection unexpectedly; private-data")
    session = reset.ResetSession(); result = session.prepare()
    assert result["failure_stage"] == stage and result["diagnostic"]["category"] == "CONNECTION_LOST"
    assert result["password_reset"] == "NOT_ATTEMPTED" and not data.mutations and c.commits == 0
    assert c.rollbacks == 1 and c.closes == 1
    generator.assert_not_called()


def test_permission_failure_at_alter_is_separate_and_rolled_back(prepared):
    data,c,connect,generator,encryption = prepared
    data.fail_query,data.query_error = "ALTER",CodedOperationalError("42501")
    session = reset.ResetSession(); result = session.prepare()
    assert result["failure_stage"] == "alter_test_role_password" and result["diagnostic"]["category"] == "PERMISSION_DENIED"
    assert result["sqlstate"] == "42501" and result["password_reset"] == "ROLLED_BACK"
    assert c.commits == 0 and c.rollbacks == 1 and not session.ready


def test_cleanup_diagnostics_cannot_replace_original_failure(prepared):
    data,c,connect,generator,encryption = prepared
    data.fail_query,data.query_error = "FROM pg_catalog.pg_roles r",CodedOperationalError("42501")
    data.rollback_failure = data.close_failure = True
    session = reset.ResetSession(); result = session.prepare()
    assert result["failure_stage"] == "before_role_read" and result["sqlstate"] == "42501"
    assert result["diagnostic"]["category"] == "PERMISSION_DENIED" and result["error_type"] == "CodedOperationalError"
    assert result["cleanup_diagnostics"]["rollback"]["category"] == "CONNECTION_LOST"
    assert result["cleanup_diagnostics"]["admin_close"]["stage"] == "admin_close"
    assert "private" not in json.dumps(result) and not data.mutations


def test_close_only_failure_has_own_stage_without_claiming_reset_rollback(prepared):
    data,c,connect,generator,encryption = prepared
    data.close_failure = True
    session = reset.ResetSession(); result = session.prepare()
    assert result["password_reset"] == "CONFIRMED_COMPLETED" and result["completed"] is False
    assert result["failure_stage"] == "admin_close" and result["failure_code"] == "ADMIN_CONNECTION_CLOSE_FAILED"
    assert not session.ready


def test_commit_connection_loss_keeps_uncertain_state(prepared,monkeypatch):
    data,c,connect,generator,encryption = prepared
    monkeypatch.setattr(c,"commit",Mock(side_effect=reset.psycopg2.OperationalError("server closed the connection unexpectedly")))
    session = reset.ResetSession(); result = session.prepare()
    assert result["failure_stage"] == "commit" and result["diagnostic"]["category"] == "CONNECTION_LOST"
    assert result["password_reset"] == "COMMIT_OUTCOME_UNKNOWN" and c.rollbacks == 0 and not session.ready
