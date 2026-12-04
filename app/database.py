"""Database engine/session setup with SQLite WAL mode."""
from __future__ import annotations

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.engine import Engine

from . import config

config.ensure_dirs()

engine = create_engine(
    config.DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
    future=True,
)


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):  # noqa: ANN001
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


class Base(DeclarativeBase):
    pass


def get_db():
    """FastAPI dependency yielding a scoped session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create all tables (lightweight migration for SQLite)."""
    from . import models  # noqa: F401  (ensure models imported)

    Base.metadata.create_all(bind=engine)
    _run_lightweight_migrations()


def _run_lightweight_migrations() -> None:
    """Add columns that were introduced after the initial schema.

    SQLite doesn't support most ALTER operations, but ADD COLUMN is safe and
    idempotent when guarded by a PRAGMA check.
    """
    from sqlalchemy import text

    with engine.begin() as conn:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(teams)").fetchall()}
        if "level" not in cols:
            conn.exec_driver_sql("ALTER TABLE teams ADD COLUMN level VARCHAR(80)")

    _drop_global_team_name_unique()


def _drop_global_team_name_unique() -> None:
    """Team names used to be unique app-wide; now they are unique per
    tournament. SQLite cannot drop a UNIQUE constraint, so rebuild the table
    (create new -> copy -> drop old -> rename), as the SQLite docs describe."""
    from sqlalchemy.schema import CreateTable

    from . import models

    raw = engine.raw_connection()
    try:
        con = raw.driver_connection
        indexes = con.execute("PRAGMA index_list(teams)").fetchall()
        has_unique_name = any(
            row[2] and [c[2] for c in con.execute(f"PRAGMA index_info('{row[1]}')")] == ["name"]
            for row in indexes
        )
        if not has_unique_name:
            return
        old_cols = [r[1] for r in con.execute("PRAGMA table_info(teams)")]
        new_cols = [c.name for c in models.Team.__table__.columns]
        cols = ", ".join(c for c in new_cols if c in old_cols)
        ddl = str(CreateTable(models.Team.__table__).compile(engine)).replace(
            "CREATE TABLE teams ", "CREATE TABLE teams__rebuild ", 1)

        con.isolation_level = None  # manual transaction control
        con.execute("PRAGMA foreign_keys=OFF")
        try:
            con.execute("BEGIN")
            con.execute(ddl)
            con.execute(f"INSERT INTO teams__rebuild ({cols}) SELECT {cols} FROM teams")
            con.execute("DROP TABLE teams")
            con.execute("ALTER TABLE teams__rebuild RENAME TO teams")
            problems = con.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise RuntimeError(f"teams rebuild broke foreign keys: {problems[:5]}")
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.execute("PRAGMA foreign_keys=ON")
    finally:
        raw.close()
