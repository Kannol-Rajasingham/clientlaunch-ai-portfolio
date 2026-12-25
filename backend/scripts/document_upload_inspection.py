"""Read-only development checks for the authenticated upload diagnostic."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from psycopg import Connection, sql
from psycopg.rows import dict_row

from app.core.config import Settings
from app.integrations.database import DATABASE_CONNECT_OPTIONS, business_database_url
from app.integrations.document_storage import BUCKET
from app.pdf_parser import MAX_INPUT_BYTES
from backend.scripts import database_bootstrap as bootstrap
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts.provision_manager import ManagerError
from backend.scripts.seed_nexora import development_url, run_seed
from backend.scripts.verify_business import NEXORA_ID

REVISION = "e4b7d9a2c6f0"
ORIGINAL_COUNTS = {"organizations": 1, "profiles": 1, "clients": 5, "employees": 20,
                   "skills": 25, "employee_skills": 80}
PROTECTED = ["auth", "storage", "extensions", "public", "clientlaunch_langgraph", "clientlaunch"]
INSERT_COLUMNS = {
    "documents": {"id", "organization_id", "kind", "title", "created_by"},
    "document_versions": {"id", "organization_id", "document_id", "kind", "version_no",
                          "bucket", "object_key", "sha256", "byte_size"},
}
UPDATE_COLUMNS = {"status", "processing_token", "page_count", "error_code", "updated_at"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ManagerError(message)


@dataclass(frozen=True)
class Inventory:
    counts: tuple[int, int, int]
    documents: list[dict]
    versions: list[dict]
    objects: list[dict]

    def summary(self) -> dict[str, int]:
        counts = dict(zip(("documents", "versions", "objects"), self.counts, strict=True))
        if len(self.versions) == counts["versions"]:
            counts["parsed_versions"] = sum(row["status"] == "parsed" for row in self.versions)
        return counts


def operator_parameters(target: str, settings: Settings) -> dict:
    runtime = business_database_url(settings, purpose="runtime")
    operator = bootstrap.connection_parameters(target, Path(str(runtime.query["sslrootcert"])))
    require(runtime.host == operator["host"] and operator["user"] == f"postgres.{target}",
            "The runtime and read-only inspection logins do not match the verified development target.")
    return operator


def verify_runtime_tls(settings: Settings) -> None:
    runtime = business_database_url(settings, purpose="runtime")
    parameters = {**runtime.translate_connect_args(username="user", database="dbname"),
                  **runtime.query, **DATABASE_CONNECT_OPTIONS}
    with bootstrap.connect(parameters) as connection, connection.transaction(force_rollback=True):
        connection.execute("SET TRANSACTION READ ONLY")
        bootstrap.verify_session(connection, parameters, bootstrap.RUNTIME)


def current_inventory(db: Connection) -> Inventory:
    # Bound inspections even if the development environment is no longer empty.
    with db.transaction(force_rollback=True), db.cursor(row_factory=dict_row) as cursor:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        counts = tuple(db.execute("""
            SELECT (SELECT count(*) FROM clientlaunch.documents),
                   (SELECT count(*) FROM clientlaunch.document_versions),
                   (SELECT count(*) FROM storage.objects WHERE bucket_id = %s)
        """, (BUCKET,)).fetchone())
        documents = cursor.execute("SELECT * FROM clientlaunch.documents ORDER BY id LIMIT 2").fetchall()
        versions = cursor.execute("""
            SELECT * FROM clientlaunch.document_versions ORDER BY version_no, id LIMIT 3
        """).fetchall()
        objects = cursor.execute("""
            SELECT id, name, created_at FROM storage.objects
            WHERE bucket_id = %s ORDER BY name LIMIT 3
        """, (BUCKET,)).fetchall()
    return Inventory(counts, documents, versions, objects)


def check_permissions(db: Connection) -> None:
    bootstrap.check_privileges(db)
    readable = set(ORIGINAL_COUNTS) | set(INSERT_COLUMNS)
    tables = db.execute("""
        SELECT c.relname, pg_get_userbyid(c.relowner), c.relacl::text,
               has_table_privilege('clientlaunch_runtime',c.oid,'SELECT'),
               has_table_privilege('clientlaunch_runtime',c.oid,
                   'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN,SELECT WITH GRANT OPTION')
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='clientlaunch' AND c.relkind IN ('r','p','v','m','f')
    """).fetchall()
    require({row[0] for row in tables} == readable | {"alembic_version"} and
            all(owner == bootstrap.MIGRATOR and allowed == (name in readable) and not other
                for name, owner, _, allowed, other in tables), "Business ownership or runtime table grants changed.")
    extra = db.execute("""
        SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='clientlaunch' AND (
            EXISTS (SELECT 1 FROM aclexplode(c.relacl) a
                    WHERE a.grantee IN (0,'anon'::regrole,'authenticated'::regrole,'service_role'::regrole))
            OR EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname IN ('anon','authenticated','service_role')
                       AND c.relkind IN ('r','p','v','m','f') AND
                       (has_table_privilege(r.oid,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
                        OR has_any_column_privilege(r.oid,c.oid,'SELECT,INSERT,UPDATE,REFERENCES')))
        )
    """).fetchone()[0]
    require(extra == 0, "PUBLIC or Data API roles have unexpected business grants.")
    column_grants = db.execute("""
        SELECT c.relname, a.attname, g.privilege_type, g.is_grantable, g.grantee
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
        CROSS JOIN LATERAL aclexplode(a.attacl) g
        WHERE n.nspname='clientlaunch'
    """).fetchall()
    expected = {(table, column, "INSERT") for table, columns in INSERT_COLUMNS.items() for column in columns}
    expected |= {("document_versions", column, "UPDATE") for column in UPDATE_COLUMNS}
    runtime_oid = db.execute("SELECT 'clientlaunch_runtime'::regrole::oid").fetchone()[0]
    require({row[:3] for row in column_grants} == expected and len(column_grants) == len(expected) and
            all(not grantable and grantee == runtime_oid for _, _, _, grantable, grantee in column_grants),
            "Business column grants differ from the reviewed upload permissions.")


def snapshot(db: Connection) -> str:
    with db.transaction(force_rollback=True):
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        require(db.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == [(REVISION,)],
                f"Expected the sole Alembic revision {REVISION}.")
        check_permissions(db)
        bucket = db.execute("""
            SELECT id,name,public,file_size_limit,allowed_mime_types FROM storage.buckets
            WHERE id=%s OR name=%s
        """, (BUCKET, BUCKET)).fetchall()
        require(bucket == [(BUCKET, BUCKET, False, MAX_INPUT_BYTES, ["application/pdf"])],
                "The exact Storage bucket is missing or its private PDF configuration differs.")
        policies = db.execute("""
            SELECT n.nspname,c.relname,c.relrowsecurity,p.polname,p.polcmd,p.polpermissive,p.polroles,
                   pg_get_expr(p.polqual,p.polrelid),pg_get_expr(p.polwithcheck,p.polrelid),
                   EXISTS (SELECT 1 FROM unnest(p.polroles) AS target(oid) CROSS JOIN pg_roles r
                           WHERE r.rolname IN ('anon','authenticated') AND
                           CASE WHEN target.oid=0 THEN true ELSE pg_has_role(r.oid,target.oid,'USAGE') END)
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_policy p ON p.polrelid=c.oid
            WHERE n.nspname='storage' AND c.relkind IN ('r','p') ORDER BY c.relname,p.polname
        """).fetchall()
        require({row[1] for row in policies if row[2]} >= {"buckets", "objects"} and
                not any(row[5] and row[-1] for row in policies), "Storage RLS or browser policy scope differs.")
        bypass = db.execute("""
            SELECT EXISTS (
                SELECT 1 FROM pg_roles r WHERE r.rolname IN ('anon','authenticated')
                AND (r.rolsuper OR r.rolbypassrls OR EXISTS (
                    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='storage' AND c.relname IN ('buckets','objects')
                      AND pg_has_role(r.oid,c.relowner,'USAGE')
                ))
            )
        """).fetchone()[0]
        require(not bypass, "A browser or anonymous role can bypass Storage RLS.")
        records = []
        for table, count in ORIGINAL_COUNTS.items():
            actual, digest = db.execute(sql.SQL("""
                SELECT count(*), encode(sha256(convert_to(coalesce(string_agg(payload, E'\n' ORDER BY payload),''),
                                                           'UTF8')), 'hex')
                FROM (SELECT to_jsonb(r)::text AS payload FROM {} AS r) AS records
            """).format(sql.Identifier("clientlaunch", table))).fetchone()
            require(actual == count, f"The original {table} record count changed.")
            records.append(digest)
        catalogs = db.execute("""
            SELECT
              (SELECT array_agg(ROW(n.oid,n.nspname,n.nspowner,n.nspacl)::text ORDER BY n.oid)
                 FROM pg_namespace n WHERE n.nspname=ANY(%(schemas)s)),
              (SELECT array_agg(ROW(c.oid,c.relname,c.relowner,c.relacl,c.relrowsecurity)::text ORDER BY c.oid)
                 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=ANY(%(schemas)s)),
              (SELECT array_agg(ROW(p.oid,p.proname,p.proowner,p.proacl)::text ORDER BY p.oid)
                 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname=ANY(%(schemas)s)),
              (SELECT array_agg(ROW(a.attrelid,a.attnum,a.attacl)::text ORDER BY a.attrelid,a.attnum)
                 FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
                 JOIN pg_namespace n ON n.oid=c.relnamespace
                 WHERE n.nspname=ANY(%(schemas)s) AND a.attacl IS NOT NULL),
              (SELECT array_agg(ROW(d.defaclrole,d.defaclnamespace,d.defaclobjtype,d.defaclacl)::text ORDER BY d.oid)
                 FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid=d.defaclnamespace
                 WHERE d.defaclnamespace=0 OR n.nspname=ANY(%(schemas)s))
        """, {"schemas": PROTECTED}).fetchone()
        return sha256(repr((records, catalogs, policies)).encode()).hexdigest()


def check_fixtures(target: str, db: Connection) -> tuple:
    plans = run_seed(development_url(target), NEXORA, apply=False)
    require(sum(plan.existing for plan in plans) == 131 and
            all(not plan.missing and not plan.conflicts for plan in plans), "The Nexora fixture preview did not match.")
    profiles = db.execute("""
        SELECT auth_user_id,id,organization_id,display_name FROM clientlaunch.profiles
        WHERE role='manager' AND is_active AND auth_user_id IS NOT NULL
    """).fetchall()
    require(len(profiles) == 1 and profiles[0][2] == NEXORA_ID and profiles[0][3] == "Alex Morgan",
            "The expected permanent Nexora manager was not found.")
    return profiles[0]
