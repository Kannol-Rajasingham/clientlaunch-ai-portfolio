import os
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import psycopg
from psycopg import sql
from sqlalchemy import URL

from app.integrations.database import DATABASE_CONNECT_OPTIONS

DATABASE = "clientlaunch_ci"
ADMIN = "clientlaunch_ci_admin"
MIGRATOR = "clientlaunch_migrator"
RUNTIME = "clientlaunch_runtime"
API_ROLES = ("anon", "authenticated", "service_role")
PASSWORDS = {
    ADMIN: "clientlaunch-ci-admin-only",
    MIGRATOR: "clientlaunch-ci-migrator-only",
    RUNTIME: "clientlaunch-ci-runtime-only",
}
PROTECTED_SCHEMAS = ("auth", "storage", "extensions", "public", "clientlaunch_langgraph")
# API and concurrency worker threads in a test use the same case database.
_database_name = DATABASE


def disposable_port() -> int:
    port = os.getenv("CLIENTLAUNCH_CI_POSTGRES_PORT", "")
    if (
        os.getenv("CLIENTLAUNCH_CI_DISPOSABLE") != "1"
        or not port.isascii()
        or not port.isdecimal()
        or len(port) > 5
        or not 1024 <= int(port) <= 65535
        or int(port) == 5432
    ):
        raise ValueError("Enable the disposable test target and supply its nondefault loopback port.")
    return int(port)


def disposable_url(role: str) -> URL:
    return URL.create(
        "postgresql+psycopg", username=role, password=PASSWORDS[role], host="127.0.0.1",
        port=disposable_port(), database=_database_name,
        query={"hostaddr": "127.0.0.1", "sslmode": "disable", "options": ""},
    )


def connect_disposable(role: str) -> psycopg.Connection:
    url = disposable_url(role)
    return psycopg.connect(
        **url.translate_connect_args(username="user", database="dbname"),
        **url.query,
        **DATABASE_CONNECT_OPTIONS,
    )


@contextmanager
def disposable_case() -> Iterator[str]:
    """Clone the provisioned loopback template and discard the case database after use."""
    global _database_name
    if _database_name != DATABASE:
        raise RuntimeError("A disposable test case is already active.")
    case_name = f"{DATABASE}_{uuid4().hex}"
    case_identifier = sql.Identifier(case_name)
    with connect_disposable(ADMIN) as template:
        template.autocommit = True
        template.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(case_identifier, sql.Identifier(DATABASE)))
        _database_name = case_name
        try:
            yield case_name
        finally:
            _database_name = DATABASE
            template.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(case_identifier))


def provision_disposable(connection: psycopg.Connection) -> None:
    if connection.info.hostaddr != "127.0.0.1" or connection.info.port != disposable_port():
        raise ValueError("Connected endpoint is not the explicitly enabled loopback service.")
    connection.execute("SET LOCAL search_path TO pg_catalog")
    identity = connection.execute(
        "SELECT current_database(), session_user, current_user, inet_server_addr()::text, "
        "current_setting('server_version_num')::int / 10000, "
        "(SELECT default_version FROM pg_available_extensions WHERE name = 'vector'), "
        "to_regnamespace('clientlaunch') IS NULL"
    ).fetchone()
    # The runner connects through a Docker port, so the server address is its container IP.
    if identity is None or identity[:3] != (DATABASE, ADMIN, ADMIN) or (
        identity[3] is None or identity[4:] != (17, "0.8.2", True)
    ):
        raise ValueError("Connected server is not the fresh disposable PostgreSQL 17/pgvector 0.8.2 target.")

    for role in (MIGRATOR, RUNTIME):
        connection.execute(sql.SQL(
            "CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
            "NOBYPASSRLS PASSWORD {}"
        ).format(sql.Identifier(role), sql.Literal(PASSWORDS[role])))
    for role in API_ROLES:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
    connection.execute("CREATE SCHEMA clientlaunch AUTHORIZATION clientlaunch_migrator")
    connection.execute("REVOKE ALL ON SCHEMA clientlaunch FROM PUBLIC, anon, authenticated, service_role")
    connection.execute("GRANT USAGE ON SCHEMA clientlaunch TO clientlaunch_runtime")
    connection.execute("ALTER ROLE clientlaunch_migrator SET search_path TO clientlaunch, public")
    for schema in PROTECTED_SCHEMAS:
        if schema != "public":
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        connection.execute(sql.SQL("CREATE TABLE {} (id integer PRIMARY KEY)").format(
            sql.Identifier(schema, "ci_parent"),
        ))
    connection.execute("CREATE EXTENSION vector WITH SCHEMA extensions VERSION '0.8.2'")
    connection.execute("GRANT USAGE ON SCHEMA extensions TO clientlaunch_migrator, clientlaunch_runtime")
