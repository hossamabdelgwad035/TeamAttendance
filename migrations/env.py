"""Schema-scoped migrations. No dotenv, application factory, or remote connections.

Online execution is deliberately restricted to explicitly opted-in disposable
PostgreSQL databases on loopback. Production execution is not enabled here.
"""
import os
from alembic import context
from sqlalchemy import create_engine, pool
from app.local_postgres import validate_test_url, verify_disposable
from app import models
from app.database import SCHEMA, include_name, include_object
from app.extensions import db

config = context.config
target_metadata = db.metadata


def local_test_url():
    if os.environ.get("TEAMATTENDANCE_MIGRATION_MODE") != "local-test":
        raise RuntimeError("Online migrations are disabled; only explicit local-test mode is allowed.")
    return validate_test_url(os.environ.get("TEAMATTENDANCE_TEST_DATABASE_URL", ""))


def options():
    return dict(
        target_metadata=target_metadata, include_schemas=True,
        include_name=include_name, include_object=include_object,
        version_table_schema=SCHEMA, compare_type=True, render_as_batch=False,
    )


def run_offline():
    context.configure(dialect_name="postgresql", literal_binds=True,
                      dialect_opts={"paramstyle": "named"}, **options())
    with context.begin_transaction():
        # Alembic creates its version table before the initial revision runs.
        context.execute('CREATE SCHEMA IF NOT EXISTS "team_attendance"')
        context.run_migrations()


def run_online():
    url = local_test_url()
    engine = create_engine(url, poolclass=pool.NullPool,
                           connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            with connection.begin():
                expected = config.attributes.get("validation_inventory")
                verify_disposable(connection, url, expected=expected,
                                  pristine=expected is None, lock_tables=expected is not None)
                connection.exec_driver_sql('CREATE SCHEMA IF NOT EXISTS "team_attendance"')
                context.configure(connection=connection, **options())
                with context.begin_transaction():
                    context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
