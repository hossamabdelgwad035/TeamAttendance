"""Application upgrades only; never provisions or connects to test databases."""
from alembic import context
from app.database import SCHEMA, include_name, include_object
from app.extensions import db

connection = context.config.attributes.get("application_upgrade_connection")
if connection is None or context.is_offline_mode():
    raise RuntimeError("Use the explicitly confirmed app-db-upgrade command only.")

# Alembic creates its version table before running the initial migration.
connection.exec_driver_sql('CREATE SCHEMA IF NOT EXISTS "team_attendance"')
context.configure(connection=connection, target_metadata=db.metadata,
                  include_schemas=True, include_name=include_name, include_object=include_object,
                  version_table_schema=SCHEMA, compare_type=True, render_as_batch=False)
with context.begin_transaction():
    context.run_migrations()
