"""Inspect only database catalogs on the approved Supabase development project."""

import argparse
import json
import os
import re
import ssl
from getpass import getpass
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from dotenv import dotenv_values
from psycopg.rows import dict_row

from app.core.config import Settings
from app.integrations.database import DATABASE_CONNECT_OPTIONS, database_url

ROOT_ENV = Path(__file__).resolve().parents[2] / ".env"
KNOWN_SCHEMAS = {
    "(global)", "auth", "clientlaunch", "clientlaunch_langgraph", "extensions",
    "graphql", "graphql_public", "information_schema", "net", "pg_catalog",
    "pg_toast", "pgbouncer", "public", "realtime", "storage", "supabase_functions",
    "supabase_migrations", "vault",
}
KNOWN_ROLES = {
    "PUBLIC", "anon", "authenticated", "authenticator", "dashboard_user",
    "pg_database_owner", "pg_read_all_data", "pg_write_all_data", "postgres",
    "service_role", "supabase_admin", "supabase_auth_admin", "supabase_storage_admin",
    "supabase_replication_admin", "supabase_read_only_user",
}
KNOWN_CHECKPOINTS = {
    "checkpoint_blobs", "checkpoint_migrations", "checkpoint_writes", "checkpoints",
}

QUERIES = {
    "server": """
        SELECT current_setting('server_version') AS postgres,
               current_database() = 'postgres' AS expected_database,
               current_setting('transaction_read_only') AS read_only,
               current_setting('statement_timeout') AS statement_timeout,
               current_setting('max_connections')::int AS max_connections,
               current_setting('superuser_reserved_connections')::int AS reserved_superuser,
               current_setting('reserved_connections', true) AS reserved_connections,
               d.datconnlimit AS database_connection_limit,
               has_database_privilege(current_database(), 'CREATE') AS can_create_schema,
               has_database_privilege(current_database(), 'TEMP') AS can_create_temp
        FROM pg_database d WHERE d.datname = current_database()
    """,
    "pooler_to_postgres": """
        SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()
    """,
    "pgvector": """
        SELECT e.extversion AS version, n.nspname AS schema
        FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE e.extname = 'vector'
    """,
    "schemas": """
        SELECT nspname AS schema FROM pg_namespace
        WHERE nspname !~ '^pg_(temp|toast_temp)_[0-9]+$' ORDER BY 1
    """,
    "checkpoint_objects": """
        SELECT c.relname AS object, c.relkind AS kind,
               has_table_privilege(c.oid, 'SELECT') AS can_read,
               has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE') AS can_do_any_dml
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'clientlaunch_langgraph' AND c.relkind IN ('r', 'p')
        ORDER BY 1
    """,
    "effective_role": """
        SELECT rolname, current_user = session_user AS same_as_session_login,
               rolcanlogin, rolinherit, rolsuper, rolcreaterole, rolcreatedb,
               rolreplication, rolbypassrls, rolconnlimit
        FROM pg_roles WHERE rolname = current_user
    """,
    "reachable_roles": """
        WITH RECURSIVE reachable(oid) AS (
            SELECT oid FROM pg_roles WHERE rolname = current_user
            UNION
            SELECT m.roleid FROM pg_auth_members m JOIN reachable r ON r.oid = m.member
        )
        SELECT p.rolname AS role, pg_has_role(p.oid, 'USAGE') AS inherited,
               pg_has_role(p.oid, 'SET') AS can_set_role,
               bool_or(m.admin_option) AS direct_admin_option
        FROM reachable r JOIN pg_roles p USING (oid)
        LEFT JOIN pg_auth_members m ON m.roleid = p.oid AND m.member = (
            SELECT oid FROM pg_roles WHERE rolname = current_user
        )
        WHERE p.rolname <> current_user
        GROUP BY p.oid, p.rolname ORDER BY 1
    """,
    "schema_acl": """
        SELECT n.nspname AS schema, pg_get_userbyid(n.nspowner) AS owner,
               CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee,
               a.privilege_type AS privilege, a.is_grantable,
               has_schema_privilege(n.oid, 'USAGE') AS current_usage,
               has_schema_privilege(n.oid, 'USAGE WITH GRANT OPTION') AS current_can_grant_usage,
               has_schema_privilege(n.oid, 'CREATE') AS current_create
        FROM pg_namespace n
        CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
        WHERE n.nspname IN ('auth', 'storage', 'public', 'extensions',
                            'clientlaunch', 'clientlaunch_langgraph')
        ORDER BY 1, 3, 4
    """,
    "app_schema_api_privileges": """
        SELECT n.nspname AS schema, r.rolname AS role,
               has_schema_privilege(r.oid, n.oid, 'USAGE') AS usage,
               has_schema_privilege(r.oid, n.oid, 'CREATE') AS can_create
        FROM pg_namespace n CROSS JOIN pg_roles r
        WHERE n.nspname IN ('clientlaunch', 'clientlaunch_langgraph')
          AND r.rolname IN ('anon', 'authenticated', 'service_role')
        ORDER BY 1, 2
    """,
    "database_acl": """
        SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee,
               a.privilege_type AS privilege, a.is_grantable
        FROM pg_database d
        CROSS JOIN LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
        WHERE d.datname = current_database() ORDER BY 1, 2
    """,
    "default_acl": """
        SELECT pg_get_userbyid(d.defaclrole) AS creator, coalesce(n.nspname, '(global)') AS schema,
               d.defaclobjtype AS object_type,
               CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee,
               a.privilege_type AS privilege, a.is_grantable
        FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
        LEFT JOIN LATERAL aclexplode(d.defaclacl) a ON true
        WHERE d.defaclnamespace = 0 OR n.nspname IN ('clientlaunch', 'clientlaunch_langgraph', 'public')
        ORDER BY 1, 2, 3, 4, 5
    """,
    "public_object_acl": """
        SELECT n.nspname AS schema, c.relkind AS kind, a.privilege_type AS privilege,
               a.grantee = 0 AS from_public, count(*) AS object_count
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE n.nspname IN ('auth', 'storage', 'public', 'extensions',
                            'clientlaunch', 'clientlaunch_langgraph')
          AND (a.grantee = 0 OR n.nspname = 'clientlaunch'
               AND pg_get_userbyid(a.grantee) IN ('anon', 'authenticated', 'service_role'))
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4
    """,
    "public_security_definer_functions": """
        SELECT n.nspname AS schema, count(*) AS object_count
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
        WHERE p.prosecdef AND a.grantee = 0 AND a.privilege_type = 'EXECUTE'
          AND n.nspname IN ('auth', 'storage', 'public', 'extensions',
                            'clientlaunch', 'clientlaunch_langgraph')
        GROUP BY 1 ORDER BY 1
    """,
    "auth_pk": """
        SELECT pg_get_userbyid(c.relowner) AS owner,
               k.conkey = ARRAY[a.attnum] AS primary_key_on_id,
               format_type(a.atttypid, a.atttypmod) AS id_type,
               has_schema_privilege(n.oid, 'USAGE') AS auth_usage,
               has_column_privilege(c.oid, a.attnum, 'REFERENCES') AS id_references,
               has_column_privilege(c.oid, a.attnum, 'REFERENCES WITH GRANT OPTION')
                   AS can_grant_id_references
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'id' AND NOT a.attisdropped
        LEFT JOIN pg_constraint k ON k.conrelid = c.oid AND k.contype = 'p'
        WHERE n.nspname = 'auth' AND c.relname = 'users'
    """,
}


class InspectionError(Exception):
    """A locally generated, credential-free diagnostic error."""


def connection_parameters(project_ref: str | None, ca_file: Path) -> dict:
    # Use only the root .env. Inherited environment settings must not select a different project.
    config = dotenv_values(ROOT_ENV, interpolate=False)
    url = database_url(Settings(_env_file=None, database_url=config.get("CLIENTLAUNCH_DATABASE_URL")))
    origin = urlsplit(config.get("CLIENTLAUNCH_SUPABASE_URL") or "")
    if project_ref is None:
        project_ref = origin.netloc.removesuffix(".supabase.co")
    if not re.fullmatch(r"[a-z0-9]{20}", project_ref):
        raise InspectionError("The dashboard project reference has an unexpected format.")
    if (
        origin.scheme != "https"
        or origin.netloc != f"{project_ref}.supabase.co"
        or origin.path not in ("", "/")
        or origin.query
        or origin.fragment
        or not re.fullmatch(r"[a-z0-9-]+[.]pooler[.]supabase[.]com", url.host or "")
        or url.port != 5432
        or url.database != "postgres"
        or not re.fullmatch(rf"[a-z_][a-z0-9_]*[.]{project_ref}", url.username or "")
        or not url.password
    ):
        raise InspectionError("The root configuration does not match the approved session-pooler target.")
    if any(name.upper().startswith("PG") for name in os.environ):
        raise InspectionError("Run without PG-prefixed environment settings that can override libpq defaults.")
    # Validate the local file as a CA bundle before handing it to libpq.
    certificate = str(ca_file.resolve(strict=True))
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=certificate)
    return {
        **url.translate_connect_args(username="user", database="dbname"),
        **DATABASE_CONNECT_OPTIONS,
        "sslmode": "verify-full",
        "sslrootcert": certificate,
        "application_name": "clientlaunch_bootstrap_inspection",
    }


def sanitized_rows(rows: list[dict], aliases: dict) -> list[dict]:
    fields = {
        "schema": (KNOWN_SCHEMAS, "schema"), "owner": (KNOWN_ROLES, "role"),
        "creator": (KNOWN_ROLES, "role"), "grantee": (KNOWN_ROLES, "role"),
        "rolname": (KNOWN_ROLES, "role"), "role": (KNOWN_ROLES, "role"),
        "object": (KNOWN_CHECKPOINTS, "object"),
        "id_type": ({"uuid"}, "type"),
    }
    for row in rows:
        for field, (known, kind) in fields.items():
            value = row.get(field)
            if value is not None and value not in known:
                key = kind, value
                row[field] = aliases.setdefault(key, f"<other {kind} {len(aliases) + 1}>")
    return rows


def inspect_database(params: dict) -> None:
    with psycopg.connect(**params, row_factory=dict_row, prepare_threshold=None) as connection:
        effective = connection.info.get_parameters()
        if (
            not connection.pgconn.ssl_in_use
            or effective.get("sslmode") != "verify-full"
            or effective.get("sslrootcert") != params["sslrootcert"]
            or effective.get("host") != params["host"]
        ):
            raise InspectionError("The effective client TLS settings did not match the verified TLS request.")
        connection.read_only = True
        connection.execute("SET LOCAL statement_timeout = '5s'")
        connection.execute("SET LOCAL search_path = pg_catalog")
        row = connection.execute("SELECT 1 AS result").fetchone()
        server = connection.execute(QUERIES["server"]).fetchone()
        if (
            row != {"result": 1}
            or not server
            or not server["expected_database"]
            or server["read_only"] != "on"
            or server["statement_timeout"] != "5s"
        ):
            raise InspectionError("The read-only session checks failed.")
        print("Project references matched. Client verify-full TLS and SELECT 1 passed.")
        aliases = {}
        for name, query in QUERIES.items():
            rows = [server] if name == "server" else connection.execute(query).fetchall()
            print(f"{name} {json.dumps(sanitized_rows(rows, aliases))}")
        connection.rollback()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", type=Path, required=True)
    parser.add_argument(
        "--confirm-root-env-target", action="store_true",
        help="Use only when the root .env was confirmed to point to the approved project.",
    )
    args = parser.parse_args()
    try:
        project_ref = None
        if not args.confirm_root_env_target:
            project_ref = getpass("Approved dashboard project reference (hidden): ").strip()
        inspect_database(connection_parameters(project_ref, args.ca_file))
    except InspectionError as error:
        print(error)
        return 1
    except Exception as error:
        # Library errors may include the host, user, certificate path or a connection string.
        message = str(error).lower()
        category = type(error).__name__
        for marker, label in (
            ("certificate", "certificate validation or loading"),
            ("timeout", "timeout"),
            ("could not translate host", "DNS resolution"),
            ("password authentication failed", "database authentication"),
        ):
            if marker in message:
                category = label
                break
        state = getattr(error, "sqlstate", None)
        suffix = f" SQLSTATE {state}." if state and re.fullmatch(r"[0-9A-Z]{5}", state) else ""
        print(f"Inspection failed ({category}).{suffix}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
