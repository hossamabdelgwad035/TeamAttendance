"""Reset one retained local test-role password; keep its handoff in this REPL only.

Run manually with python -B -i in a visible local terminal. No file output, dotenv,
provisioning, migrations, role expiry extension or automatic integration tests.
"""
import argparse
from datetime import datetime, timedelta
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import sys
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import encrypt_password
from app.local_postgres import MARKER, normalize_loopback_address

DATABASE = "teamattendance_test_60ef2737f0494773"
ROLE = "teamattendance_test_role_60ef2737f0494773"
HOST, PORT = "127.0.0.1", 5432
SAFE_STAGES = frozenset({"preflight","role_confirmation","admin_password_input","admin_connect","transaction_check",
    "before_identity_read","before_database_read","before_role_read","advisory_lock","session_activity",
    "generate_password","scram_verifier","alter_test_role_password","after_identity_read","after_database_read",
    "after_role_read","metadata_comparison","commit","rollback","admin_close","complete"})


class ResetStopped(RuntimeError):
    def __init__(self,code):
        super().__init__("Isolated password reset stopped; sensitive details suppressed.")
        self.code = code


def require(condition,code):
    if condition is not True: raise ResetStopped(code)


def exact_target(database,role,host,port):
    require((database,role,host,port) == (DATABASE,ROLE,HOST,PORT),"EXACT_TARGET_REQUIRED")


def private_terminal():
    return sys.stdin.isatty() and bool(sys.flags.interactive)


def safe_failure(error,stage):
    """Return fixed classifications only; never return driver text, DSN or parameters.

    libpq connection failures often have no SQLSTATE. Known driver-message patterns
    are inspected in memory only, with unknown/localized messages left unclassified.
    """
    result = {"stage":stage if stage in SAFE_STAGES else "unknown","category":"UNCLASSIFIED_FAILURE","evidence":"none"}
    state = getattr(error,"pgcode",None) or getattr(getattr(error,"diag",None),"sqlstate",None)
    if isinstance(state,str) and re.fullmatch(r"[0-9A-Z]{5}",state):
        result["sqlstate"] = state
        categories = {"28P01":"AUTHENTICATION_FAILED","28000":"AUTHORIZATION_REJECTED","42501":"PERMISSION_DENIED",
            "3D000":"DATABASE_NOT_FOUND","57P03":"SERVER_NOT_READY","53300":"CONNECTION_LIMIT_REACHED",
            "57014":"QUERY_CANCELLED","55P03":"LOCK_UNAVAILABLE"}
        result["category"] = categories.get(state,"CONNECTION_FAILURE" if state.startswith("08") else "DATABASE_ERROR")
        result["evidence"] = "sqlstate"
        return result
    if isinstance(error,ResetStopped):
        result.update(category="SAFETY_PRECONDITION_FAILED",evidence="safety_guard")
    elif isinstance(error,getpass.GetPassWarning):
        result.update(category="PRIVATE_INPUT_UNAVAILABLE",evidence="exception_type")
    elif isinstance(error,KeyboardInterrupt):
        result.update(category="USER_CANCELLED",evidence="exception_type")
    elif isinstance(error,psycopg2.OperationalError):
        result["category"] = "CONNECTION_OR_AUTHENTICATION_UNRESOLVED" if stage == "admin_connect" else "OPERATIONAL_ERROR_UNRESOLVED"
        try:
            message = str(error)
        except Exception:
            return result
        fatal = r"(?:^|\n|failed:\s*)\s*FATAL:\s*"
        patterns = [(fatal+r"password authentication failed\b","AUTHENTICATION_FAILED"),
            (fatal+r"no pg_hba\.conf entry\b","AUTHORIZATION_REJECTED"),
            (fatal+r'role\s+"[^"\r\n]*"\s+does not exist\b',"ROLE_NOT_FOUND"),
            (fatal+r'database\s+"[^"\r\n]*"\s+does not exist\b',"DATABASE_NOT_FOUND"),
            (fatal+r"permission denied for database\b","PERMISSION_DENIED"),
            (fatal+r"the database system is (?:starting up|shutting down|in recovery mode)\b","SERVER_NOT_READY")]
        if stage == "admin_connect":
            patterns += [(r"\bconnection refused\b","CONNECTION_REFUSED"),
                (r"\b(?:timeout expired|connection timed out)\b","CONNECTION_TIMEOUT"),
                (r"\b(?:could not translate host name|no such host is known)\b","HOST_RESOLUTION_FAILED")]
        else:
            patterns += [(r"\b(?:server closed the connection unexpectedly|connection not open|connection already closed)\b","CONNECTION_LOST")]
        for pattern,category in patterns:
            if re.search(pattern,message,re.I):
                result.update(category=category,evidence="driver_message_pattern")
                break
    return result


def metadata(cursor,progress=None):
    """Read only non-secret role/database metadata. Never select rolpassword."""
    if progress is not None: progress("identity_read")
    cursor.execute("""SELECT pg_catalog.inet_server_addr()::text,pg_catalog.inet_server_port(),
        current_database(),session_user,current_user,
        (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname=current_user)""")
    identity = cursor.fetchone()
    require(identity is not None and normalize_loopback_address(identity[0]) == HOST
        and tuple(identity[1:]) == (PORT,DATABASE,"postgres","postgres",True),"LOCAL_ADMIN_IDENTITY_REJECTED")
    if progress is not None: progress("database_read")
    cursor.execute("""SELECT d.oid,pg_catalog.pg_get_userbyid(d.datdba),
        pg_catalog.shobj_description(d.oid,'pg_database'),d.datacl::text,
        NOT EXISTS(SELECT 1 FROM pg_catalog.aclexplode(coalesce(d.datacl,pg_catalog.acldefault('d',d.datdba))) a
            WHERE a.grantee=0)
        FROM pg_catalog.pg_database d WHERE d.datname=current_database()""")
    database = cursor.fetchone()
    require(database is not None and database[1] == ROLE and database[2] == MARKER and database[4] is True,
        "DATABASE_ISOLATION_REJECTED")
    if progress is not None: progress("role_read")
    cursor.execute("""SELECT r.oid,r.rolname,r.rolcanlogin,r.rolsuper,r.rolcreatedb,r.rolcreaterole,
        r.rolreplication,r.rolbypassrls,r.rolinherit,r.rolconnlimit,r.rolvaliduntil,r.rolconfig IS NULL,
        EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid OR m.roleid=r.oid),
        pg_catalog.clock_timestamp()
        FROM pg_catalog.pg_roles r WHERE r.rolname=%s""",(ROLE,))
    role = cursor.fetchone()
    require(role is not None and role[1] == ROLE and role[2] is True
        and all(role[i] is False for i in (3,4,5,6,7)) and role[8] is True and role[9] == -1
        and role[11] is True and role[12] is False,"TEST_ROLE_PERMISSIONS_REJECTED")
    expiry,now = role[10],role[13]
    require(isinstance(expiry,datetime) and isinstance(now,datetime) and expiry.tzinfo is not None
        and now < expiry <= now+timedelta(hours=24),"TEST_ROLE_EXPIRY_REJECTED")
    return {"database":tuple(database),"role":tuple(role[:13])}


class ResetSession:
    """Default object repr contains no secret. Password is never part of the report."""
    def __init__(self):
        self._new_password = None
        self.ready = False
        self._used = False
        self.report = {"database":DATABASE,"role":ROLE,"host":HOST,"port":PORT,
            "password_reset":"NOT_ATTEMPTED","completed":False,"tests":"NOT_RUN","checks":{},"stage":"preflight"}

    def prepare(self):
        administrator = None
        admin_password = None
        verifier = None
        try:
            require(private_terminal(),"VISIBLE_INTERACTIVE_PYTHON_REQUIRED")
            require(not any(key.startswith("PG") for key in os.environ.keys()),"AMBIENT_LIBPQ_SETTINGS_REJECTED")
            self.report["stage"] = "role_confirmation"
            require(input("Type the exact test ROLE name to authorize its password reset: ") == ROLE,
                "EXPLICIT_ROLE_CONFIRMATION_REJECTED")
            with warnings.catch_warnings():
                warnings.simplefilter("error",getpass.GetPassWarning)
                self.report["stage"] = "admin_password_input"
                admin_password = getpass.getpass("Local postgres password (hidden; test-role reset only): ")
            require(isinstance(admin_password,str) and bool(admin_password),"ADMIN_PASSWORD_REQUIRED")
            self.report["stage"] = "admin_connect"
            administrator = psycopg2.connect(host=HOST,hostaddr=HOST,port=PORT,dbname=DATABASE,
                user="postgres",password=admin_password,connect_timeout=5,sslmode="disable",
                options="-c search_path=pg_catalog -c statement_timeout=15000 -c lock_timeout=5000")
            admin_password = None
            self.report["stage"] = "transaction_check"
            require(administrator.autocommit is False,"TRANSACTION_REQUIRED")
            with administrator.cursor() as cursor:
                before = metadata(cursor,lambda phase:self.report.update(stage="before_"+phase))
                self.report["checks"]["identity_isolation_permissions_expiry"] = "PASSED"
                self.report["stage"] = "advisory_lock"
                cursor.execute("SELECT pg_catalog.pg_try_advisory_xact_lock(184712,6004773)")
                require(cursor.fetchone() == (True,),"RESET_OR_REUSE_ALREADY_RUNNING")
                self.report["stage"] = "session_activity"
                cursor.execute("SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE datname=current_database() AND pid<>pg_catalog.pg_backend_pid()")
                require(cursor.fetchone() == (0,),"OTHER_DATABASE_SESSIONS_REJECTED")
                self.report["checks"]["exclusive_session"] = "PASSED"
                self.report["stage"] = "generate_password"
                self._new_password = secrets.token_urlsafe(48)
                # libpq computes the SCRAM verifier client-side. Plaintext is never
                # embedded in SQL or sent as an ALTER ROLE statement parameter.
                self.report["stage"] = "scram_verifier"
                verifier = encrypt_password(self._new_password,ROLE,scope=administrator,algorithm="scram-sha-256")
                require(isinstance(verifier,str) and verifier.startswith("SCRAM-SHA-256$"),"SCRAM_VERIFIER_REQUIRED")
                self.report["password_reset"] = "NOT_COMMITTED"
                self.report["stage"] = "alter_test_role_password"
                cursor.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(ROLE),sql.Literal(verifier)))
                verifier = None
                require(cursor.statusmessage == "ALTER ROLE","PASSWORD_CHANGE_COMMAND_REJECTED")
                after = metadata(cursor,lambda phase:self.report.update(stage="after_"+phase))
                self.report["stage"] = "metadata_comparison"
                require(before == after,"ROLE_OR_DATABASE_METADATA_CHANGED")
                self.report["checks"]["permissions_expiry_ownership_unchanged"] = "PASSED"
            self.report["password_reset"] = "COMMIT_OUTCOME_UNKNOWN"
            self.report["stage"] = "commit"
            administrator.commit()
            self.report["password_reset"] = "CONFIRMED_COMPLETED"
            self.report["completed"] = True
            self.ready = True
            self.report["stage"] = "complete"
        except (Exception,KeyboardInterrupt) as error:
            self.report["failure_code"] = error.code if isinstance(error,ResetStopped) else (
                "PRIVATE_PASSWORD_INPUT_UNAVAILABLE" if isinstance(error,getpass.GetPassWarning) else
                "CANCELLED_BY_USER" if isinstance(error,KeyboardInterrupt) else "RESET_OPERATION_FAILED")
            self.report["error_type"] = type(error).__name__
            self.report["failure_stage"] = self.report["stage"]
            self.report["diagnostic"] = safe_failure(error,self.report["failure_stage"])
            if "sqlstate" in self.report["diagnostic"]: self.report["sqlstate"] = self.report["diagnostic"]["sqlstate"]
            if administrator is not None and self.report["password_reset"] != "COMMIT_OUTCOME_UNKNOWN":
                try:
                    administrator.rollback()
                    if self.report["password_reset"] == "NOT_COMMITTED": self.report["password_reset"] = "ROLLED_BACK"
                except Exception as cleanup_error:
                    self.report["rollback_failed"] = True
                    self.report.setdefault("cleanup_diagnostics",{})["rollback"] = safe_failure(cleanup_error,"rollback")
            # Retain a candidate in memory on uncertain commit; never claim that
            # a lost commit acknowledgement proves either success or rollback.
            if self.report["password_reset"] != "COMMIT_OUTCOME_UNKNOWN": self._new_password = None
        finally:
            admin_password = None
            verifier = None
            if administrator is not None:
                try: administrator.close()
                except Exception as cleanup_error:
                    self.report["admin_close_failed"] = True
                    self.report["completed"] = False
                    self.ready = False
                    self.report.setdefault("cleanup_diagnostics",{})["admin_close"] = safe_failure(cleanup_error,"admin_close")
                    if "failure_stage" not in self.report:
                        self.report["stage"] = "admin_close"
                        self.report["failure_stage"] = "admin_close"
                        self.report["failure_code"] = "ADMIN_CONNECTION_CLOSE_FAILED"
                        self.report["error_type"] = type(cleanup_error).__name__
                        self.report["diagnostic"] = self.report["cleanup_diagnostics"]["admin_close"]
        return self.report

    def run_focused_validation(self):
        """Explicit future user action only. Not called by reset or startup."""
        require(self.ready and not self._used,"CONFIRMED_UNUSED_HANDOFF_REQUIRED")
        from scripts import leave_postgresql_reuse as reuse
        self._used = True
        original = reuse.getpass.getpass
        def supply(prompt):
            require(prompt == "Existing isolated TEST ROLE password (hidden; never saved): ","UNEXPECTED_PASSWORD_CONSUMER")
            return self._new_password
        try:
            reuse.getpass.getpass = supply
            return reuse.main(DATABASE,ROLE,HOST,PORT)
        finally:
            reuse.getpass.getpass = original
            self._new_password = None
            self.ready = False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Password-only reset for one retained isolated local role")
    parser.add_argument("--database",required=True)
    parser.add_argument("--role",required=True)
    parser.add_argument("--host",required=True)
    parser.add_argument("--port",required=True,type=int)
    parser.add_argument("--prepare-reuse-session",action="store_true",required=True)
    args = parser.parse_args(argv)
    try: exact_target(args.database,args.role,args.host,args.port)
    except ResetStopped: parser.error("Only the exact approved local test database and role are permitted.")
    session = ResetSession()
    session.prepare()
    print(json.dumps(session.report,indent=2))
    if session.ready:
        print("PASSWORD RESET CONFIRMED. Keep this Python window open; the new password is in memory only.")
        print("No PostgreSQL test was started. Wait for separate approval before calling run_focused_validation().")
    return session


if __name__ == "__main__":
    reset_session = main()
    if reset_session.ready:
        run_focused_validation = reset_session.run_focused_validation
