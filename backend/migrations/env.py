"""Alembic environment: models' metadata + DATABASE_URL from settings (or the -x url=… override)."""

from alembic import context
from sqlalchemy import create_engine

from backend import models  # noqa: F401  (registers every table on Base.metadata)
from backend.config import get_settings
from backend.db import Base

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    from backend.db import normalize_url

    return normalize_url(context.get_x_argument(as_dictionary=True).get("url") or config.get_main_option("sqlalchemy.url")
                         or get_settings().database_url)


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url())
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
