"""Database engine, session factory and declarative base."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings

_settings = get_settings()

_connect_args = {}
if _settings.database_url.startswith("sqlite"):
    _connect_args = {"check_same_thread": False}

engine = create_engine(
    _settings.database_url,
    connect_args=_connect_args,
    future=True,
)

if _settings.database_url.startswith("sqlite"):
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - sqlite
        """WAL + sane defaults so web reads and sync writes coexist.

        The default rollback journal takes a whole-database lock for writes;
        with the scheduler and the web app sharing one SQLite file, WAL plus a
        busy timeout avoids spurious "database is locked" errors.
        """
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def _migrate_sqlite() -> None:
    """Add columns introduced after the initial schema (SQLite only).

    ``create_all`` never alters existing tables, so we add missing columns
    defensively. This keeps upgrades from older databases working.
    """
    if not _settings.database_url.startswith("sqlite"):
        return
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    additions = {
        "listings": {
            "tenancy_start": "DATE",
            "available_now": "BOOLEAN DEFAULT 0",
            "let_agreed": "BOOLEAN DEFAULT 0",
            "dedupe_key": "VARCHAR(200) DEFAULT ''",
            "duplicate_of_id": "INTEGER",
        },
        "sync_source_results": {
            "login_ok": "BOOLEAN",
        },
    }
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table, columns in additions.items():
            if table not in tables:
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            for column, ddl in columns.items():
                if column not in existing:
                    conn.execute(
                        text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                    )


def _ensure_indexes() -> None:
    """Create indexes declared on the models but missing from the database.

    ``create_all`` never adds indexes to tables that already exist, so a
    column added later by ``_migrate_sqlite`` (for example ``let_agreed``)
    would otherwise be unindexed on upgraded databases.
    """
    for table in Base.metadata.sorted_tables:
        for index in table.indexes:
            index.create(bind=engine, checkfirst=True)


def init_db() -> None:
    """Create all tables and any missing indexes. Safe to call repeatedly."""
    from . import models  # noqa: F401  (register mappers)

    Base.metadata.create_all(bind=engine)
    _migrate_sqlite()
    _ensure_indexes()


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope for background jobs."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI dependency."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
