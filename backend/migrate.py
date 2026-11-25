"""Apply database migrations:  python -m backend.migrate  [--url sqlite:///path.db]

Production should run this before starting the server. Local development keeps working without it
(the app still creates tables and adds columns at startup)."""

import argparse
from pathlib import Path

from alembic import command
from alembic.config import Config

HERE = Path(__file__).resolve().parent


def config(url: str | None = None) -> Config:
    cfg = Config(str(HERE / "migrations" / "alembic.ini"))
    cfg.set_main_option("script_location", str(HERE / "migrations"))
    if url:
        cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def upgrade(url: str | None = None) -> None:
    command.upgrade(config(url), "head")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=None)
    upgrade(ap.parse_args().url)
    print("Database is at the latest migration.")
