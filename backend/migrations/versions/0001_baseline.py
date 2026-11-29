"""Baseline: adopt existing databases without losing data.

Creates any missing tables and adds any missing (nullable or defaulted) columns — the same
additive logic as `db.ensure_schema`, now recorded as a migration. Safe on an empty database, on
a database created by any earlier fieldday/Sunpocket version, and when run twice. Later schema changes are
regular Alembic revisions (`alembic revision --autogenerate`).

Revision ID: 0001_baseline
Revises:
"""

from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    from backend.db import Base, ensure_schema
    from backend import models  # noqa: F401

    bind = op.get_bind()
    Base.metadata.create_all(bind)
    ensure_schema(bind)


def downgrade() -> None:
    raise RuntimeError("The baseline can't be downgraded (it would delete user data).")
