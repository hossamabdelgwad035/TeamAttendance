"""Strict isolation checks for disposable local PostgreSQL validation only."""
import hashlib
import ipaddress
import json

import sqlalchemy as sa
from sqlalchemy.engine import make_url

MARKER = "TeamAttendance disposable test database"
ROLE_PREFIX = "teamattendance_test_role_"
DB_PREFIX = "teamattendance_test_"
SCHEMA = "team_attendance"


def _verification_error(code, message, **checks):
    """Keep RuntimeError semantics and attach only fixed codes and booleans."""
    error = RuntimeError(message)
    error.verification_diagnostics = {
        "failure_code": code,
        "checks": {name: bool(outcome) for name, outcome in checks.items()},
    }
    return error


def normalize_loopback_address(value):
    """Accept only the exact IPv4 host, optionally with its /32 prefix."""
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.ip_interface(value)
    except ValueError:
        return None
    if (address.version != 4 or address.network.prefixlen != 32
            or address.ip != ipaddress.IPv4Address("127.0.0.1")
            or value not in ("127.0.0.1", "127.0.0.1/32")):
        return None
    return str(address.ip)


def validate_test_url(value):
    try:
        url = make_url(value)
        if (url.drivername != "postgresql+psycopg2" or url.host != "127.0.0.1"
                or not url.database or not url.database.startswith(DB_PREFIX)
                or not url.username or not url.username.startswith(ROLE_PREFIX)
                or set(url.query) - {"sslmode"}):
            raise ValueError
        return url
    except Exception:
        raise _verification_error(
            "TEST_URL_REJECTED",
            "An isolated loopback PostgreSQL test URL and dedicated role are required; details suppressed.",
            test_url_accepted=False,
        ) from None


def verify_identity(connection, url):
    row = connection.execute(sa.text("""
        SELECT current_database() AS database_name, inet_server_addr()::text AS address,
               inet_server_port() AS port, current_user AS login_role,
               owner.rolname AS owner_role, shobj_description(d.oid, 'pg_database') AS marker,
               owner.rolsuper, owner.rolcreatedb, owner.rolcreaterole,
               owner.rolreplication, owner.rolbypassrls,
               EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = owner.oid) AS memberships
        FROM pg_database d JOIN pg_roles owner ON owner.oid = d.datdba
        WHERE d.datname = current_database()
    """)).mappings().one()
    if (normalize_loopback_address(row["address"]) != "127.0.0.1" or row["port"] != (url.port or 5432)
            or row["database_name"] != url.database
            or not row["database_name"].startswith(DB_PREFIX)
            or row["marker"] != MARKER
            or row["owner_role"] != url.username or row["login_role"] != url.username
            or not row["owner_role"].startswith(ROLE_PREFIX)
            or any(row[k] for k in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls", "memberships"))):
        raise _verification_error(
            "DISPOSABLE_IDENTITY_REJECTED",
            "Disposable database identity, marker, ownership, or role privilege check failed.",
            address_matches=normalize_loopback_address(row["address"]) == "127.0.0.1",
            port_matches=row["port"] == (url.port or 5432),
            database_matches=row["database_name"] == url.database,
            database_prefix_matches=isinstance(row["database_name"], str) and row["database_name"].startswith(DB_PREFIX),
            marker_matches=row["marker"] == MARKER,
            owner_matches=row["owner_role"] == url.username,
            login_matches=row["login_role"] == url.username,
            owner_prefix_matches=isinstance(row["owner_role"], str) and row["owner_role"].startswith(ROLE_PREFIX),
            not_superuser=not row["rolsuper"],
            cannot_create_database=not row["rolcreatedb"],
            cannot_create_role=not row["rolcreaterole"],
            cannot_replicate=not row["rolreplication"],
            cannot_bypass_rls=not row["rolbypassrls"],
            no_role_memberships=not row["memberships"],
        )


def snapshot(connection, url, lock_tables=False):
    """Hash test rows only after identity and namespace checks; never expose them."""
    verify_identity(connection, url)
    from app import models
    from app.extensions import db
    allowed = {t.name for t in db.metadata.tables.values()} | {"alembic_version"}
    relations = connection.execute(sa.text("""
        SELECT n.nspname, c.relname, c.relkind
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        ORDER BY 1,2,3
    """)).all()
    for schema, name, kind in relations:
        if schema != SCHEMA:
            raise _verification_error(
                "RELATION_OUTSIDE_APPLICATION_SCHEMA",
                "Unexpected user objects outside the application schema; stopping.",
                relation_schema_allowed=False,
            )
        if kind in ("r", "p", "v", "m", "f", "S") and (kind != "r" or name not in allowed):
            raise _verification_error(
                "APPLICATION_RELATION_REJECTED",
                "Unexpected application relation; stopping.",
                relation_is_ordinary_table=kind == "r", relation_name_allowed=name in allowed,
            )
    functions = connection.execute(sa.text("""
        SELECT n.nspname, p.proname, pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        ORDER BY 1,2
    """)).all()
    guards = {"enforce_single_leader", "reject_historical_update", "guard_retention_delete", "guard_ledger_sources"}
    if any(schema != SCHEMA or name not in guards for schema, name, _ in functions):
        raise _verification_error(
            "USER_FUNCTION_REJECTED", "Unexpected user functions; stopping.",
            function_schemas_allowed=all(schema == SCHEMA for schema, _, _ in functions),
            function_names_allowed=all(name in guards for _, name, _ in functions),
        )
    table_names = sorted(name for schema, name, kind in relations if kind == "r")
    if lock_tables:
        for name in table_names:
            connection.exec_driver_sql(f'LOCK TABLE "{SCHEMA}"."{name}" IN ACCESS EXCLUSIVE MODE')
    fingerprints = {}
    for name in table_names:
        rows = connection.exec_driver_sql(f'SELECT * FROM "{SCHEMA}"."{name}"').mappings().all()
        serialized = sorted(json.dumps(dict(row), sort_keys=True, default=str) for row in rows)
        fingerprints[name] = hashlib.sha256(json.dumps(serialized).encode()).hexdigest()
    catalog = connection.execute(sa.text("""
        SELECT n.nspname, c.relname, c.relkind, coalesce(pg_get_indexdef(c.oid), '')
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'team_attendance' ORDER BY 1,2,3
    """)).all()
    triggers = connection.execute(sa.text("""
        SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid)
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'team_attendance' AND NOT t.tgisinternal ORDER BY 1,2
    """)).all()
    return {"relations": [tuple(r) for r in catalog], "functions": [tuple(r) for r in functions],
            "triggers": [tuple(r) for r in triggers], "rows": fingerprints}


def verify_disposable(connection, url, expected=None, pristine=False, lock_tables=False):
    actual = snapshot(connection, url, lock_tables=lock_tables)
    if pristine and (actual["relations"] or actual["functions"]):
        raise _verification_error(
            "DISPOSABLE_DATABASE_NOT_PRISTINE",
            "A pristine disposable database is required; existing objects were not modified.",
            no_relations=not actual["relations"], no_functions=not actual["functions"],
        )
    if expected is not None and actual != expected:
        raise _verification_error(
            "DISPOSABLE_INVENTORY_MISMATCH",
            "Database objects or rows differ from the registered test inventory; stopping.",
            inventory_matches=False,
        )
    return actual
