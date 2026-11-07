"""Allow explicit transaction-local deferral of the leave request identity FK.

Revision ID: 0002_defer_leave_request_fk
Revises: 0001_foundation

Only the existing FK's deferrability changes. Its columns, target and
ON DELETE RESTRICT action are preserved; checks remain immediate by default.
"""
from alembic import op


revision = "0002_defer_leave_request_fk"
down_revision = "0001_foundation"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        'ALTER TABLE "team_attendance"."leave_segments" '
        'ALTER CONSTRAINT "fk_leave_segments_request_identity" '
        'DEFERRABLE INITIALLY IMMEDIATE'
    )


def downgrade():
    op.execute(
        'ALTER TABLE "team_attendance"."leave_segments" '
        'ALTER CONSTRAINT "fk_leave_segments_request_identity" '
        'NOT DEFERRABLE INITIALLY IMMEDIATE'
    )
