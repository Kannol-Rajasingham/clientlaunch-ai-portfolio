import re
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import ArgumentError

from app.core.config import Settings

DATABASE_CONNECT_OPTIONS = {"connect_timeout": 8, "gssencmode": "disable"}
BUSINESS_DATABASE_ROLES = {"migration": "clientlaunch_migrator", "runtime": "clientlaunch_runtime"}


class DatabaseConfigurationError(ValueError):
    """The database settings are missing or invalid."""


def database_url(settings: Settings) -> URL:
    return _database_url(settings.database_url, "CLIENTLAUNCH_DATABASE_URL")


def _database_url(value: SecretStr | None, setting_name: str) -> URL:
    if value is None or not value.get_secret_value().strip():
        raise DatabaseConfigurationError(f"Set {setting_name} in the root .env.")
    try:
        url = make_url(value.get_secret_value().strip())
    except (ArgumentError, ValueError):
        raise DatabaseConfigurationError(f"{setting_name} must be a PostgreSQL URL.") from None

    if url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"} or not url.host:
        raise DatabaseConfigurationError(f"{setting_name} must use PostgreSQL with Psycopg 3.")
    if {"host", "hostaddr", "port", "service"} & url.query.keys():
        raise DatabaseConfigurationError("Put the database host and port in the URL authority.")

    sslmode = url.query.get("sslmode", "require")
    if sslmode not in ("require", "verify-ca", "verify-full"):
        raise DatabaseConfigurationError("Database sslmode must be require, verify-ca, or verify-full.")
    return url.set(drivername="postgresql+psycopg", port=url.port or 5432).update_query_dict(
        {"sslmode": sslmode}
    )


def business_database_url(settings: Settings, *, purpose: Literal["migration", "runtime"]) -> URL:
    setting_name = f"CLIENTLAUNCH_{purpose.upper()}_DATABASE_URL"
    url = _database_url(getattr(settings, f"{purpose}_database_url"), setting_name)
    role = BUSINESS_DATABASE_ROLES[purpose]
    if (
        not re.fullmatch(rf"{role}\.[a-z0-9]{{20}}", url.username or "")
        or not url.password
        or not re.fullmatch(r"[a-z0-9-]+\.pooler\.supabase\.com", url.host or "")
        or url.port != 5432
        or url.database != "postgres"
    ):
        raise DatabaseConfigurationError(f"{setting_name} must use its assigned shared session-pooler login.")
    ca_file = url.query.get("sslrootcert")
    if (
        url.query.keys() != {"sslmode", "sslrootcert"}
        or url.query["sslmode"] != "verify-full"
        or not isinstance(ca_file, str)
        or not Path(ca_file).is_absolute()
        or not Path(ca_file).is_file()
    ):
        raise DatabaseConfigurationError(f"{setting_name} requires verify-full and an existing absolute CA file.")
    return url


def create_database_engine(settings: Settings) -> Engine:
    return create_pooled_database_engine(database_url(settings))


def create_pooled_database_engine(url: URL) -> Engine:
    return create_engine(
        url,
        connect_args=DATABASE_CONNECT_OPTIONS.copy(),
        pool_size=2,
        max_overflow=0,
        pool_timeout=8,
        pool_recycle=300,
        pool_pre_ping=True,
        hide_parameters=True,
    )
