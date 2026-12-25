from collections.abc import Iterator
from threading import Lock

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.integrations.database import business_database_url, create_pooled_database_engine


def create_runtime_engine(settings: Settings) -> Engine:
    return create_pooled_database_engine(business_database_url(settings, purpose="runtime"))


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, close_resets_only=False)


def runtime_session(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Yield one session for a request and close it, rolling back any open transaction."""
    with factory() as session:
        yield session


class RuntimeDatabase:
    """Own the app's lazy runtime pool. Callers open a fresh session per use."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = Lock()
        self._engine: Engine | None = None
        self._sessions: sessionmaker[Session] | None = None

    @property
    def engine(self) -> Engine:
        with self._lock:
            if self._engine is None:
                self._engine = create_runtime_engine(self._settings)
            return self._engine

    def session_factory(self) -> sessionmaker[Session]:
        with self._lock:
            if self._sessions is None:
                if self._engine is None:
                    self._engine = create_runtime_engine(self._settings)
                self._sessions = create_session_factory(self._engine)
            return self._sessions

    def dispose(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
                self._sessions = None
