"""Sign in with Google: users.google_sub and the google_signin_flows table.

Revision ID: 0003_google_signin
Revises: 0002_display_name
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_google_signin"
down_revision = "0002_display_name"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The baseline builds tables from the current models, so a fresh database already has these.
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "google_sub" not in {c["name"] for c in insp.get_columns("users")}:
        op.add_column("users", sa.Column("google_sub", sa.String(255), nullable=True))
    if "ix_users_google_sub" not in {i["name"] for i in insp.get_indexes("users")}:
        op.create_index("ix_users_google_sub", "users", ["google_sub"], unique=True)
    if "google_signin_flows" not in insp.get_table_names():
        op.create_table(
            "google_signin_flows",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("state_hash", sa.String(64), nullable=False),
            sa.Column("browser_hash", sa.String(64), nullable=False),
            sa.Column("client_hash", sa.String(64), nullable=False),
            sa.Column("nonce", sa.String(64), nullable=False),
            sa.Column("code_verifier_enc", sa.Text, nullable=False),
            sa.Column("timezone", sa.String(64)),
            sa.Column("expires_at", sa.Integer, nullable=False),
            sa.Column("callback_used", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("result", sa.String(16)),
            sa.Column("result_code_hash", sa.String(64)),
            sa.Column("result_expires_at", sa.Integer),
            sa.Column("result_used", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("google_sub", sa.String(255)),
            sa.Column("google_email", sa.String(255)),
            sa.Column("google_name", sa.String(120)),
        )
        op.create_index("ix_google_signin_flows_state_hash", "google_signin_flows", ["state_hash"], unique=True)
        op.create_index("ix_google_signin_flows_result_code_hash", "google_signin_flows", ["result_code_hash"], unique=True)


def downgrade() -> None:
    op.drop_table("google_signin_flows")
    op.drop_index("ix_users_google_sub", "users")
    op.drop_column("users", "google_sub")
