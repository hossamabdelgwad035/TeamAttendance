"""Common PostgreSQL-compatible columns; no connections or settings imports."""
import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.database import SCHEMA
from app.extensions import db

JSON = sa.JSON().with_variant(JSONB(), "postgresql")
DAYS = sa.Numeric(12, 4)


def timestamp(nullable=False, default=False):
    return db.Column(
        sa.DateTime(timezone=True), nullable=nullable,
        **({"server_default": sa.func.now()} if default else {}),
    )


def reference(table, nullable=False, **kwargs):
    return db.Column(
        sa.Uuid(as_uuid=True),
        sa.ForeignKey(f"{SCHEMA}.{table}.id", ondelete="RESTRICT"),
        nullable=nullable, **kwargs,
    )


class Entity:
    id = db.Column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    created_at = timestamp(default=True)


class Operation:
    operation_id = db.Column(sa.Uuid(as_uuid=True), nullable=False, unique=True)


def choice(column, values, name):
    allowed = ", ".join(repr(value) for value in values)
    return sa.CheckConstraint(f"{column} IN ({allowed})", name=name)


def reason_required(column="reason"):
    return sa.CheckConstraint(f"length(trim({column})) > 0", name=f"{column}_not_blank")
