"""Engine and session factory for the local SQLite database."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from core.paths import ROOT, data_dir

__all__ = ["ROOT", "db_path", "get_engine", "make_engine", "session_scope"]


def db_path() -> Path:
    """The SQLite database inside the configured data folder (core.paths)."""
    return data_dir() / "finanzas.db"


def make_engine(path: Path | None = None) -> Engine:
    path = path or db_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent == data_dir():
        path.parent.chmod(0o700)
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    @event.listens_for(engine, "first_connect")
    def _restrict_permissions(*_):
        # Owner-only access; the disk itself is protected by FileVault.
        if path.exists():
            path.chmod(0o600)

    return engine


_engine: Engine | None = None
_Session: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    global _engine, _Session
    if _engine is None:
        _engine = make_engine()
        _Session = sessionmaker(_engine, expire_on_commit=False)
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    get_engine()
    assert _Session is not None
    with _Session() as session, session.begin():
        yield session
