from collections.abc import Callable, Mapping

from alembic.util import CommandError
from sqlalchemy import MetaData, URL

from app.core.config import Settings
from app.db.base import BUSINESS_SCHEMA
from app.integrations.database import DatabaseConfigurationError, business_database_url

VERSION_TABLE = "alembic_version"


def migration_url(settings: Settings, *, target: str | None) -> URL:
    if not target:
        raise DatabaseConfigurationError("Pass -x target=<verified Supabase project ref> for online Alembic.")
    url = business_database_url(settings, purpose="migration")
    if url.username.rsplit(".", 1)[-1] != target:
        raise DatabaseConfigurationError("The migration DSN does not match the verified project ref.")
    return url


def schema_filters(metadata: MetaData) -> Callable[[str | None, str, Mapping[str, str | None]], bool]:
    for table in metadata.tables.values():
        if table.schema != BUSINESS_SCHEMA or table.name == VERSION_TABLE:
            raise CommandError("Alembic metadata must contain only clientlaunch business tables.")

    def include_name(name: str | None, type_: str, parents: Mapping[str, str | None]) -> bool:
        if type_ == "schema":
            return name == BUSINESS_SCHEMA
        if type_ == "table":
            return (
                parents.get("schema_name") == BUSINESS_SCHEMA
                and name != VERSION_TABLE
                and parents.get("schema_qualified_table_name") in metadata.tables
            )
        return True

    return include_name
