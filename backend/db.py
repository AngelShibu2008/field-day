import logging
from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings

_settings = get_settings()


def normalize_url(url: str) -> str:
    """Railway/Heroku-style `postgres://` or `postgresql://` → SQLAlchemy + psycopg 3 driver."""
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


DATABASE_URL = normalize_url(_settings.database_url)
IS_SQLITE = DATABASE_URL.startswith("sqlite")
_connect_args = {"check_same_thread": False} if IS_SQLITE else {}

engine = create_engine(DATABASE_URL, connect_args=_connect_args, pool_pre_ping=not IS_SQLITE)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_schema(bind=None) -> list[str]:
    """Additive migration: add columns that exist in the models but not in the database.

    `create_all` creates missing tables but never alters existing ones, and the local SQLite
    file already holds user data. New columns must therefore be nullable or have a
    `server_default`. Alembic replaces this in Phase 5. Returns the statements it ran.
    """
    from sqlalchemy import inspect, text

    bind = bind or engine
    inspector = inspect(bind)
    existing_tables = set(inspector.get_table_names())
    statements: list[str] = []
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in have:
                continue
            if not column.nullable and column.server_default is None:
                raise RuntimeError(f"Cannot add NOT NULL column {table.name}.{column.name} without a default")
            ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {column.type.compile(bind.dialect)}'
            if column.server_default is not None:
                arg = column.server_default.arg
                text_arg = arg if isinstance(arg, str) else str(getattr(arg, "text", arg))
                is_number = text_arg.replace(".", "", 1).lstrip("-").isdigit()
                # PostgreSQL won't cast an integer literal to BOOLEAN; a quoted literal works for
                # every column type there. SQLite keeps bare numbers.
                bare = is_number and bind.dialect.name == "sqlite"
                quoted = text_arg if bare or text_arg.startswith("'") or not isinstance(arg, str) else "'" + text_arg.replace("'", "''") + "'"
                ddl += f" DEFAULT {quoted}"
            statements.append(ddl)
    if statements:
        from sqlalchemy.engine import Engine

        if isinstance(bind, Engine):
            with bind.begin() as conn:
                for ddl in statements:
                    conn.execute(text(ddl))
        else:  # a Connection already inside a transaction (e.g. Alembic)
            for ddl in statements:
                bind.execute(text(ddl))
    return statements


def init_db() -> None:
    from . import models  # noqa: F401  (registers tables)

    Base.metadata.create_all(engine)
    for ddl in ensure_schema():
        logging.getLogger(__name__).info("Schema migration: %s", ddl)
