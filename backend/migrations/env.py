from pathlib import Path
from typing import Any

from alembic import context
from alembic.util import CommandError
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.db.base import BUSINESS_SCHEMA
from app.db.models import Base
from app.integrations.database import (
    BUSINESS_DATABASE_ROLES,
    DATABASE_CONNECT_OPTIONS,
    DatabaseConfigurationError,
)
from backend.migrations.scope import VERSION_TABLE, migration_url, schema_filters

ROOT_ENV = Path(__file__).resolve().parents[2] / ".env"
SET_LOCAL_SEARCH_PATH = "SET LOCAL search_path TO pg_catalog"


def configure(**options: Any) -> None:
    context.configure(
        target_metadata=Base.metadata,
        version_table=VERSION_TABLE,
        version_table_schema=BUSINESS_SCHEMA,
        include_schemas=True,
        include_name=schema_filters(Base.metadata),
        **options,
    )


def run_offline() -> None:
    # An empty history has no SQL. Alembic can otherwise emit a version-table drop.
    if not context.script.get_heads():
        context.script.get_revisions(context.get_starting_revision_argument())
        context.script.get_revisions(context.get_revision_argument())
        return
    configure(dialect_name="postgresql", literal_binds=True)
    with context.begin_transaction():
        context.execute(SET_LOCAL_SEARCH_PATH)
        context.run_migrations()


def run_online() -> None:
    arguments = context.get_x_argument(as_dictionary=True)
    try:
        url = migration_url(Settings(_env_file=ROOT_ENV), target=arguments.get("target"))
    except DatabaseConfigurationError as error:
        raise CommandError(str(error)) from None

    allow_writes = arguments.get("apply") == "true"
    engine = create_engine(url, connect_args=DATABASE_CONNECT_OPTIONS.copy(), poolclass=NullPool, hide_parameters=True)

    @event.listens_for(engine, "connect", insert=True)
    def set_initial_search_path(dbapi_connection, _record):
        # SQLAlchemy caches current_schema() when it initializes the PostgreSQL dialect.
        autocommit = dbapi_connection.autocommit
        dbapi_connection.autocommit = True
        try:
            with dbapi_connection.cursor() as cursor:
                cursor.execute("SET SESSION search_path TO pg_catalog")
        finally:
            dbapi_connection.autocommit = autocommit

    try:
        with engine.begin() as connection:
            if not allow_writes:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql(SET_LOCAL_SEARCH_PATH)
            identity = connection.exec_driver_sql(
                "SELECT current_database(), session_user, current_user, current_schema(), "
                "(SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = %s)",
                (BUSINESS_SCHEMA,),
            ).one()
            role = BUSINESS_DATABASE_ROLES["migration"]
            if identity != (url.database, role, role, "pg_catalog", role):
                raise CommandError("Database identity or clientlaunch schema ownership did not match.")
            if connection.dialect.default_schema_name != "pg_catalog":
                raise CommandError("The PostgreSQL reflection default schema is not pg_catalog.")

            # Alembic 1.20.1 can create the version table before comparing metadata.
            # Set the opt-out on read-only sessions and preserve Alembic's defaults for other sessions.
            read_only_options = {} if allow_writes else {"dont_mutate": True}
            configure(connection=connection, **read_only_options)
            print_output = context.config.print_stdout

            def print_without_connection(message: str, *args: Any) -> None:
                if message == "Current revision(s) for %s:":
                    print_output("Current revision(s) for the verified database:")
                else:
                    print_output(message, *args)

            context.config.print_stdout = print_without_connection
            try:
                with context.begin_transaction():
                    context.run_migrations()
            finally:
                context.config.print_stdout = print_output
    except SQLAlchemyError as error:
        sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
        if sqlstate == "25006" and not allow_writes:
            raise CommandError("Migration is read-only. Hosted writes require approval and -x apply=true.") from None
        detail = f" (SQLSTATE {sqlstate})" if sqlstate else ""
        raise CommandError(f"Database migration command failed{detail}.") from None
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
