"""Provision and verify the two approved Supabase business database logins."""

import argparse
import logging
import re
import secrets
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import psycopg
from dotenv import dotenv_values
from psycopg import errors, sql
from sqlalchemy import URL

from app.core.config import Settings
from app.integrations.database import (
    BUSINESS_DATABASE_ROLES,
    DatabaseConfigurationError,
    business_database_url,
)
from backend.scripts.database_bootstrap_inspection import ROOT_ENV, InspectionError, connection_parameters

MIGRATOR = BUSINESS_DATABASE_ROLES["migration"]
RUNTIME = BUSINESS_DATABASE_ROLES["runtime"]
ENV_FIELDS = {f"CLIENTLAUNCH_{purpose.upper()}_DATABASE_URL": purpose for purpose in BUSINESS_DATABASE_ROLES}
RESTRICTED_ATTRIBUTES = "NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
PROTECTED_SCHEMAS = ("auth", "storage", "clientlaunch_langgraph")


def connect(parameters: dict) -> psycopg.Connection:
    return psycopg.connect(**parameters, autocommit=True, prepare_threshold=None)


def verify_session(connection: psycopg.Connection, parameters: dict, role: str) -> None:
    effective = connection.info.get_parameters()
    if not connection.pgconn.ssl_in_use or any(
        effective.get(option) != parameters[option] for option in ("host", "sslmode", "sslrootcert")
    ):
        raise InspectionError("Client certificate and hostname verification failed.")
    connection.execute("SET statement_timeout = '5s'")
    connection.execute("SET lock_timeout = '3s'")
    connection.execute("SET search_path = pg_catalog")
    if connection.execute("SELECT 1, session_user, current_user, current_database()").fetchone() != (
        1, role, role, "postgres"
    ):
        raise InspectionError("The effective database or role is incorrect.")
    upstream = connection.execute(
        "SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
    ).fetchone()
    if not upstream or upstream[0] is not True:
        raise InspectionError("PostgreSQL did not report TLS on the upstream leg.")
    print(f"{role}: SELECT 1, client verify-full, and upstream TLS passed ({upstream[1]}, {upstream[2]}).")


def private_env() -> bytes:
    ignored = subprocess.run(
        ["git", "check-ignore", "--quiet", "--", ".env"], cwd=ROOT_ENV.parent, check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
    )
    if ignored.returncode or ROOT_ENV.is_symlink():
        raise InspectionError("The root .env must be an ignored local file.")
    return ROOT_ENV.read_bytes()


def save_credentials(original: bytes, values: dict[str, str]) -> None:
    if ROOT_ENV.read_bytes() != original:
        raise InspectionError("The root .env changed during preflight. Retry after reviewing the file.")
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    lines = original.splitlines(keepends=True)
    for key, value in values.items():
        line = f"{key}='{value}'".encode("utf-8")
        # The existing values were checked with dotenv before provisioning.
        empty_line = re.compile(rb"^[ \t]*(?:export[ \t]+)?" + key.encode() + rb"\s*=")
        positions = [index for index, existing in enumerate(lines) if empty_line.match(existing)]
        if len(positions) > 1:
            raise InspectionError("The root .env contains duplicate database settings.")
        if positions:
            index = positions[0]
            ending = lines[index][len(lines[index].rstrip(b"\r\n")):]
            lines[index] = line + ending
        else:
            if lines and not lines[-1].endswith(b"\n"):
                lines[-1] += newline
            lines.append(line + newline)
    with TemporaryDirectory(dir=ROOT_ENV.parent) as directory:
        staged = Path(directory) / ".env"
        staged.write_bytes(b"".join(lines))
        staged.replace(ROOT_ENV)


def role_urls(operator: dict) -> dict[str, str]:
    project_ref = operator["user"].split(".")[1]
    return {
        key: URL.create(
            "postgresql+psycopg",
            username=f"{BUSINESS_DATABASE_ROLES[purpose]}.{project_ref}",
            password=secrets.token_urlsafe(36),
            host=operator["host"],
            port=operator["port"],
            database=operator["dbname"],
            query={"sslmode": "verify-full", "sslrootcert": operator["sslrootcert"]},
        ).render_as_string(hide_password=False)
        for key, purpose in ENV_FIELDS.items()
    }


def custom_connections(operator: dict, values: dict) -> dict[str, dict]:
    settings = Settings(_env_file=None, **{
        f"{purpose}_database_url": values.get(key) for key, purpose in ENV_FIELDS.items()
    })
    connections = {}
    for purpose, role in BUSINESS_DATABASE_ROLES.items():
        url = business_database_url(settings, purpose=purpose)
        if (
            url.host != operator["host"]
            or url.username != f"{role}.{operator['user'].split('.')[1]}"
            or url.query["sslrootcert"] != operator["sslrootcert"]
        ):
            raise InspectionError("A custom login does not match the verified project endpoint and CA.")
        connections[role] = {**operator, "user": url.username, "password": url.password}
    if connections[MIGRATOR]["password"] == connections[RUNTIME]["password"]:
        raise InspectionError("The two business logins require independent passwords.")
    return connections


def provision(operator: psycopg.Connection, connections: dict, original: bytes, values: dict) -> None:
    with operator.transaction():
        collision = operator.execute(
            """SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'clientlaunch')
                      OR EXISTS (SELECT 1 FROM pg_roles
                                 WHERE rolname IN ('clientlaunch_migrator', 'clientlaunch_runtime'))"""
        ).fetchone()
        if collision != (False,):
            raise InspectionError("A proposed schema or login already exists. Provisioning stopped.")

        operator.execute("SET LOCAL createrole_self_grant = ''")
        for role, parameters in connections.items():
            role_id = sql.Identifier(role)
            # Send a SCRAM verifier to PostgreSQL instead of including plaintext in DDL.
            verifier = operator.pgconn.encrypt_password(
                parameters["password"].encode(), role.encode(), b"scram-sha-256"
            ).decode("ascii")
            operator.execute(sql.SQL("CREATE ROLE {} LOGIN {} PASSWORD {}").format(
                role_id, sql.SQL(RESTRICTED_ATTRIBUTES), sql.Literal(verifier)
            ))
        operator.execute("GRANT clientlaunch_migrator TO postgres WITH INHERIT FALSE GRANTED BY postgres")
        operator.execute("GRANT clientlaunch_migrator TO postgres WITH SET TRUE GRANTED BY postgres")
        operator.execute("CREATE SCHEMA clientlaunch AUTHORIZATION clientlaunch_migrator")
        operator.execute("SET LOCAL ROLE clientlaunch_migrator")
        operator.execute("REVOKE ALL ON SCHEMA clientlaunch FROM PUBLIC, anon, authenticated, service_role")
        operator.execute("GRANT USAGE ON SCHEMA clientlaunch TO clientlaunch_runtime")
        operator.execute("RESET ROLE")
        # PUBLIC already provides CONNECT. Avoid redundant database-level changes.
        operator.execute("REVOKE clientlaunch_migrator FROM postgres GRANTED BY postgres")
        check_privileges(operator)
        # Save before COMMIT so a lost commit acknowledgement cannot strand the credentials.
        save_credentials(original, values)
    print("Committed the two logins and the private schema. Saved both DSNs in the ignored root .env.")


def check_privileges(operator: psycopg.Connection) -> None:
    roles = operator.execute("""
        SELECT rolname, rolcanlogin AND NOT (
                   rolinherit OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls
               ),
               NOT EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid),
               has_database_privilege(r.oid, current_database(), 'CONNECT'),
               has_database_privilege(r.oid, current_database(), 'TEMP'),
               has_database_privilege(r.oid, current_database(), 'CREATE'),
               has_schema_privilege(r.oid, 'public', 'USAGE'),
               EXISTS (SELECT 1 FROM pg_namespace n
                       WHERE n.nspname <> 'clientlaunch' AND n.nspname !~ '^pg_(temp|toast_temp)_'
                         AND has_schema_privilege(r.oid, n.oid, 'CREATE'))
        FROM pg_roles r WHERE rolname IN ('clientlaunch_migrator', 'clientlaunch_runtime')
        ORDER BY rolname
    """).fetchall()
    expected = (True, True, True, True, False, True, False)
    if roles != [(role, *expected) for role in (MIGRATOR, RUNTIME)]:
        raise InspectionError("The business login attributes, memberships or baseline privileges differ from the plan.")
    memberships = operator.execute("""
        SELECT r.rolname, count(*), bool_and(m.admin_option),
               bool_or(m.inherit_option), bool_or(m.set_option),
               bool_and(m.member = 'postgres'::regrole)
        FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
        WHERE r.rolname IN ('clientlaunch_migrator', 'clientlaunch_runtime')
        GROUP BY r.rolname ORDER BY 1
    """).fetchall()
    if [(row[0], *row[2:]) for row in memberships] != [
        (role, True, False, False, True) for role in (MIGRATOR, RUNTIME)
    ]:
        raise InspectionError("Operator membership options differ from the administrative-only plan.")
    boundaries = operator.execute("""
        SELECT n.nspowner = 'clientlaunch_migrator'::regrole,
               has_schema_privilege('clientlaunch_runtime', n.oid, 'USAGE'),
               has_schema_privilege('clientlaunch_runtime', n.oid, 'CREATE'),
               EXISTS (SELECT 1 FROM aclexplode(n.nspacl) WHERE grantee = 0),
               EXISTS (SELECT 1 FROM pg_roles r
                       WHERE r.rolname IN ('anon', 'authenticated', 'service_role')
                         AND has_schema_privilege(r.oid, n.oid, 'USAGE,CREATE')),
               EXISTS (SELECT 1 FROM pg_default_acl d WHERE d.defaclrole = n.nspowner
                         AND d.defaclnamespace IN (0, n.oid))
        FROM pg_namespace n WHERE n.nspname = 'clientlaunch'
    """).fetchone()
    if boundaries != (True, True, False, False, False, False):
        raise InspectionError("The private schema ownership, effective grants or creator defaults differ from the plan.")
    managed = operator.execute("""
        SELECT r.rolname, n.nspname, has_schema_privilege(r.oid, n.oid, 'USAGE'),
               has_schema_privilege(r.oid, n.oid, 'CREATE'),
               EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace = n.oid
                         AND c.relkind IN ('r','p','v','m','f')
                         AND (c.relowner = r.oid OR has_table_privilege(
                              r.oid, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,MAINTAIN')
                              OR has_any_column_privilege(r.oid, c.oid, 'SELECT,INSERT,UPDATE'))),
               EXISTS (SELECT 1 FROM pg_proc p WHERE p.pronamespace = n.oid AND p.prosecdef
                         AND has_function_privilege(r.oid, p.oid, 'EXECUTE'))
        FROM pg_roles r CROSS JOIN pg_namespace n
        WHERE r.rolname IN ('clientlaunch_migrator', 'clientlaunch_runtime') AND n.nspname = ANY(%s)
        ORDER BY 1, 2
    """, (list(PROTECTED_SCHEMAS),)).fetchall()
    if managed != [(role, schema, False, False, False, False)
                   for role in (MIGRATOR, RUNTIME) for schema in sorted(PROTECTED_SCHEMAS)]:
        raise InspectionError("The protected-schema privilege checks differ from the restricted plan.")
    print(f"Private schema ACLs, creator defaults and protected-schema privileges passed. "
          f"Operator administration memberships: {sum(row[1] for row in memberships)}; SET and INHERIT disabled.")


def protected_snapshot(connection: psycopg.Connection) -> tuple:
    return connection.execute("""
        SELECT (SELECT array_agg(n ORDER BY n.oid) FROM pg_namespace n WHERE n.nspname = ANY(%s)),
               (SELECT array_agg(ROW(c.oid, c.relname, c.relowner, c.relacl)::text ORDER BY c.oid)
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ANY(%s))
    """, (list(PROTECTED_SCHEMAS), list(PROTECTED_SCHEMAS))).fetchone()


def expect_denied(connection: psycopg.Connection, operation: str, statement: sql.Composable) -> None:
    try:
        with connection.transaction(force_rollback=True):
            connection.execute(statement)
    except errors.InsufficientPrivilege:
        print(f"Runtime {operation}: denied (42501).")
    else:
        raise InspectionError(f"Runtime unexpectedly succeeded at {operation}. The transaction was rolled back.")


def verify_table(migrator: psycopg.Connection, runtime: psycopg.Connection) -> None:
    name = f"bootstrap_probe_{secrets.token_hex(12)}"
    table = sql.Identifier("clientlaunch", name)
    try:
        with migrator.transaction():
            migrator.execute(sql.SQL("CREATE TABLE {} (sample integer PRIMARY KEY)").format(table))
            migrator.execute(sql.SQL("INSERT INTO {} VALUES (1)").format(table))
    except psycopg.OperationalError:
        print(f"Diagnostic creation could not be confirmed for clientlaunch.{name}.")
        raise
    try:
        expect_denied(runtime, "SELECT before grant", sql.SQL("SELECT sample FROM {}").format(table))
        migrator.execute(sql.SQL("GRANT SELECT ON {} TO clientlaunch_runtime").format(table))
        if runtime.execute(sql.SQL("SELECT sample FROM {}").format(table)).fetchall() != [(1,)]:
            raise InspectionError("Runtime could not read the expected diagnostic value.")
        print("Migrator CREATE, INSERT and GRANT passed. Runtime SELECT after grant passed.")
        for operation, statement in (
            ("INSERT", "INSERT INTO {} VALUES (2)"),
            ("UPDATE", "UPDATE {} SET sample = 2"),
            ("DELETE", "DELETE FROM {}"),
            ("TRUNCATE", "TRUNCATE {}"),
            ("ALTER TABLE", "ALTER TABLE {} ADD COLUMN denied integer"),
            ("DROP TABLE", "DROP TABLE {}"),
        ):
            expect_denied(runtime, operation, sql.SQL(statement).format(table))
        expect_denied(runtime, "permanent CREATE TABLE", sql.SQL("CREATE TABLE {} (id integer)").format(
            sql.Identifier("clientlaunch", f"{name}_denied")
        ))
        for role in (MIGRATOR, "postgres"):
            expect_denied(runtime, f"SET ROLE {role}", sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
    finally:
        try:
            migrator.execute(sql.SQL("DROP TABLE {} RESTRICT").format(table))
            if migrator.execute("SELECT to_regclass(%s) IS NULL", (f"clientlaunch.{name}",)).fetchone() != (True,):
                raise InspectionError("Diagnostic table is still present.")
        except Exception:
            print(f"Cleanup unverified for clientlaunch.{name}.")
            raise
        print("Migrator DROP passed. Diagnostic object cleanup verified.")


def verify_data_api(config: dict) -> None:
    key = config.get("CLIENTLAUNCH_SUPABASE_PUBLISHABLE_KEY")
    if not key:
        raise InspectionError("A publishable key is required to verify Data API schema exposure.")
    origin = config["CLIENTLAUNCH_SUPABASE_URL"].rstrip("/")
    with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
        for schema in ("clientlaunch", "clientlaunch_langgraph"):
            response = client.get(
                f"{origin}/rest/v1/bootstrap_schema_probe",
                headers={"apikey": key, "Accept-Profile": schema},
            )
            if response.status_code != 406 or response.json().get("code") != "PGRST106":
                raise InspectionError("The Data API did not confirm exclusion of both private schemas.")
    print("Data API rejected both private schemas (HTTP 406, PGRST106).")


def run_bootstrap(ca_file: Path, *, verify_existing: bool) -> None:
    original = private_env()
    config = dotenv_values(ROOT_ENV, interpolate=False)
    operator_params = connection_parameters(None, ca_file)
    values = config if verify_existing else role_urls(operator_params)
    connections = custom_connections(operator_params, values)
    if not config.get("CLIENTLAUNCH_SUPABASE_PUBLISHABLE_KEY"):
        raise InspectionError("The root .env needs its publishable key for the exposure check.")
    with connect(operator_params) as operator:
        verify_session(operator, operator_params, "postgres")
        baseline = protected_snapshot(operator)
        if verify_existing:
            check_privileges(operator)
        else:
            if any(config.get(key) for key in ENV_FIELDS):
                raise InspectionError("Business database settings already exist. Review them before provisioning.")
            provision(operator, connections, original, values)
        try:
            with connect(connections[MIGRATOR]) as migrator:
                verify_session(migrator, connections[MIGRATOR], MIGRATOR)
                with connect(connections[RUNTIME]) as runtime:
                    verify_session(runtime, connections[RUNTIME], RUNTIME)
                    verify_table(migrator, runtime)
            verify_data_api(config)
        finally:
            if protected_snapshot(operator) != baseline:
                raise InspectionError("Protected schema or relation inventories changed during verification.")
            print("Protected schema and relation inventories, ownership and ACLs matched the preflight.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--provision-approved-dev", action="store_true")
    mode.add_argument("--verify-existing", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        run_bootstrap(args.ca_file, verify_existing=args.verify_existing)
    except (InspectionError, DatabaseConfigurationError) as error:
        print(error)
        return 1
    except Exception as error:
        state = getattr(error, "sqlstate", None)
        code = f", SQLSTATE {state}" if state and re.fullmatch(r"[A-Z0-9]{5}", state) else ""
        print(f"Bootstrap stopped ({type(error).__name__}{code}). Review the last confirmed step.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
