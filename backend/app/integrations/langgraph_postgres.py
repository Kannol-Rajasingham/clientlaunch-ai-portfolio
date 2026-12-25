from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.rows import dict_row

from app.core.config import Settings
from app.integrations.database import (
    DATABASE_CONNECT_OPTIONS,
    DatabaseConfigurationError,
    database_url,
)

CHECKPOINT_SCHEMA = "clientlaunch_langgraph"


@contextmanager
def open_postgres_checkpointer(
    settings: Settings, *, setup: bool = False
) -> Iterator[PostgresSaver]:
    """Open one TLS session for the saver. Run DDL only on explicit setup."""
    url = database_url(settings)
    if not (url.host or "").endswith(".pooler.supabase.com") or url.port != 5432:
        raise DatabaseConfigurationError("Use the Supabase shared session pooler on port 5432.")
    params = url.translate_connect_args(username="user", database="dbname")
    params.update(url.query)
    params.update(DATABASE_CONNECT_OPTIONS)
    with psycopg.connect(
        **params, autocommit=True, row_factory=dict_row, prepare_threshold=None
    ) as connection:
        if not connection.pgconn.ssl_in_use:
            raise DatabaseConfigurationError("The checkpoint connection must use TLS.")
        schema = sql.Identifier(CHECKPOINT_SCHEMA)
        if setup:
            connection.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
        # The saver creates unqualified tables in the current schema during setup.
        # Put our schema first so DDL targets it, with pg_catalog as the only fallback.
        connection.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(schema))
        row = connection.execute("SELECT pg_catalog.current_schema() AS schema").fetchone()
        if row is None or row["schema"] != CHECKPOINT_SCHEMA:
            raise DatabaseConfigurationError("The dedicated LangGraph schema is missing or inaccessible.")
        saver = PostgresSaver(connection)
        if setup:
            saver.setup()
        yield saver
