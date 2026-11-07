"""Database namespace and migration boundaries shared without loading settings."""
from sqlalchemy import MetaData

SCHEMA = "team_attendance"
NAMING_CONVENTION = {
    "pk": "pk_%(table_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
}


def model_metadata():
    return MetaData(schema=SCHEMA, naming_convention=NAMING_CONVENTION)


def include_name(name, type_, parent_names):
    if type_ == "schema":
        return name == SCHEMA
    if type_ == "table":
        return parent_names.get("schema_name") == SCHEMA and name != "alembic_version"
    return True


def include_object(obj, name, type_, reflected, compare_to):
    table = obj if type_ == "table" else getattr(obj, "table", None)
    return table is None or (table.schema == SCHEMA and table.name != "alembic_version")
