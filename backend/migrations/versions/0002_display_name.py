"""Add users.display_name (the name entered at sign-up).

Revision ID: 0002_display_name
Revises: 0001_baseline
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_display_name"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The baseline builds tables from the current models, so a fresh database already has it.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}
    if "display_name" not in columns:
        op.add_column("users", sa.Column("display_name", sa.String(120), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "display_name")
