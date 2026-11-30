"""Alembic: baseline adopts empty and legacy databases without data loss; idempotent."""

import sqlalchemy as sa

from backend.migrate import upgrade


def test_baseline_on_empty_database(tmp_path):
    url = f"sqlite:///{tmp_path}/fresh.db"
    upgrade(url)
    eng = sa.create_engine(url)
    tables = set(sa.inspect(eng).get_table_names())
    assert {"users", "plans", "goals", "availability_exceptions", "alembic_version", "radar_frames"} <= tables
    with eng.connect() as c:
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0003_google_signin"
    upgrade(url)  # running again is a no-op


def test_baseline_on_legacy_database_keeps_rows(tmp_path):
    url = f"sqlite:///{tmp_path}/legacy.db"
    eng = sa.create_engine(url)
    with eng.begin() as c:  # an early-version table without newer columns
        c.execute(sa.text("CREATE TABLE goals (id INTEGER PRIMARY KEY, user_id INTEGER, activity VARCHAR(64), "
                          "duration_minutes INTEGER, sessions_per_week INTEGER, separate_days BOOLEAN, min_gap_minutes INTEGER, "
                          "active BOOLEAN, created_at DATETIME)"))
        c.execute(sa.text("INSERT INTO goals (user_id, activity, duration_minutes, sessions_per_week, separate_days, "
                          "min_gap_minutes, active) VALUES (1, 'run', 30, 3, 1, 0, 1)"))
    upgrade(url)
    cols = {c["name"] for c in sa.inspect(eng).get_columns("goals")}
    assert {"priority", "location_id", "label", "prep_minutes"} <= cols
    with eng.connect() as c:
        row = c.execute(sa.text("SELECT activity, priority, prep_minutes FROM goals")).one()
    assert tuple(row) == ("run", 2, 0)


def test_display_name_migration_on_database_at_baseline(tmp_path):
    """A database migrated before display_name existed gets the column and keeps its users."""
    url = f"sqlite:///{tmp_path}/v1.db"
    eng = sa.create_engine(url)
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY, auth_subject VARCHAR(255) UNIQUE, "
                          "email VARCHAR(255), timezone VARCHAR(64), created_at DATETIME, password_hash VARCHAR(255), "
                          "token_version INTEGER DEFAULT 0)"))
        c.execute(sa.text("INSERT INTO users (auth_subject, email, timezone) VALUES ('a@example.com', 'a@example.com', 'UTC')"))
        c.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        c.execute(sa.text("INSERT INTO alembic_version VALUES ('0001_baseline')"))
    upgrade(url)
    assert "display_name" in {c["name"] for c in sa.inspect(eng).get_columns("users")}
    with eng.connect() as c:
        assert c.execute(sa.text("SELECT email, display_name FROM users")).one() == ("a@example.com", None)
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0003_google_signin"
