"""Opt-in Supabase connectivity, vector, Auth, and private Storage checks."""

import argparse
import logging
import secrets
from collections.abc import Sequence
from math import isclose
from uuid import UUID, uuid4

import httpx
from pgvector.sqlalchemy import VECTOR
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError
from supabase import AuthApiError, StorageException

from app.core.config import Settings
from app.integrations.database import DatabaseConfigurationError, create_database_engine
from app.integrations.gemini import GeminiConfigurationError
from app.integrations.gemini_embeddings import create_gemini_embeddings
from app.integrations.supabase import SupabaseConfigurationError, create_supabase_client
from backend.scripts import gemini_embedding_diagnostic as gemini

OBJECT_PATH = "diagnostic.txt"
OBJECT_CONTENT = b"ClientLaunch AI synthetic private storage diagnostic.\n"
VECTOR_TYPE = VECTOR(gemini.DIMENSIONS)


class DiagnosticFailure(Exception):
    """A diagnostic condition failed with a safe, locally generated message."""


def require_session_pooler(engine: Engine) -> None:
    if not (engine.url.host or "").endswith(".pooler.supabase.com") or engine.url.port != 5432:
        raise DatabaseConfigurationError("Use the Supabase shared session pooler on port 5432.")


def check_postgres(settings: Settings) -> None:
    engine = create_database_engine(settings)
    try:
        require_session_pooler(engine)
        with engine.connect() as connection:
            if connection.execute(text("SELECT 1")).scalar_one() != 1:
                raise DiagnosticFailure("SELECT 1 returned an unexpected result.")
            if not connection.connection.driver_connection.pgconn.ssl_in_use:
                raise DiagnosticFailure("The client connection to the pooler is not using TLS.")
    finally:
        engine.dispose()
    print("SELECT 1 returned 1 over TLS through the session pooler.")


def vector_scores(
    connection: Connection,
    query: list[float],
    vectors: list[list[float]],
) -> list[tuple[int, int, float]]:
    connection.execute(
        text(
            "CREATE TEMP TABLE clientlaunch_vector_diagnostic "
            "(passage_id integer PRIMARY KEY, embedding vector(768) NOT NULL) ON COMMIT DROP"
        )
    )
    connection.execute(
        text(
            "INSERT INTO pg_temp.clientlaunch_vector_diagnostic (passage_id, embedding) "
            "VALUES (:passage_id, CAST(:embedding AS vector))"
        ).bindparams(bindparam("embedding", type_=VECTOR_TYPE)),
        [{"passage_id": index, "embedding": vector} for index, vector in enumerate(vectors)],
    )
    results = connection.execute(
        text(
            "SELECT passage_id, vector_dims(embedding), "
            "1.0 - (embedding <=> CAST(:query AS vector)) AS similarity "
            "FROM pg_temp.clientlaunch_vector_diagnostic ORDER BY similarity DESC, passage_id"
        ).bindparams(bindparam("query", type_=VECTOR_TYPE)),
        {"query": query},
    )
    return [(passage_id, dimensions, float(score)) for passage_id, dimensions, score in results]


def verify_vector_scores(
    rows: Sequence[tuple[int, int, float]], query: list[float], vectors: list[list[float]]
) -> None:
    print(f"Query: {gemini.QUERY}")
    scores: dict[int, float] = {}
    python_scores = [gemini.cosine_similarity(query, vector) for vector in vectors]
    if sorted(passage_id for passage_id, _, _ in rows) != list(range(len(gemini.PASSAGES))):
        raise DiagnosticFailure("PostgreSQL did not return exactly one rank per passage.")
    for rank, (passage_id, dimensions, score) in enumerate(rows, start=1):
        python_score = python_scores[passage_id]
        scores[passage_id] = score
        print(
            f"{rank}. {gemini.PASSAGES[passage_id].title} | {dimensions} dimensions | "
            f"PostgreSQL {score:.9f} | Python {python_score:.9f}"
        )
    if any(
        dimensions != gemini.DIMENSIONS
        or not isclose(score, python_scores[passage_id], rel_tol=0, abs_tol=1e-6)
        for passage_id, dimensions, score in rows
    ):
        raise DiagnosticFailure("PostgreSQL dimensions or cosine scores differed from Python expectations.")
    if min(scores[0], scores[1]) <= scores[2]:
        raise DiagnosticFailure("Both kickoff passages must score strictly above the unrelated passage.")
    print("Both kickoff passages ranked above the unrelated passage. Cosine scores matched Python.")


def check_pgvector(settings: Settings) -> None:
    if (
        settings.gemini_embedding_model.removeprefix("models/") != gemini.MODEL
        or settings.gemini_embedding_dimensions != gemini.DIMENSIONS
    ):
        raise DiagnosticFailure(f"pgvector requires {gemini.MODEL} at {gemini.DIMENSIONS} dimensions.")

    engine = create_database_engine(settings)
    try:
        require_session_pooler(engine)
        with engine.begin() as connection:
            schema = connection.execute(
                text(
                    "SELECT n.nspname FROM pg_catalog.pg_extension AS e "
                    "JOIN pg_catalog.pg_namespace AS n ON n.oid = e.extnamespace "
                    "WHERE e.extname = 'vector'"
                )
            ).scalar_one_or_none()
            if schema is None:
                raise DiagnosticFailure("Enable vector in Supabase Dashboard > Database > Extensions.")
            connection.execute(
                text(
                    "SELECT pg_catalog.set_config('search_path', "
                    "pg_catalog.format('pg_catalog, %I', CAST(:schema AS text)), true)"
                ),
                {"schema": schema},
            )
            embeddings = create_gemini_embeddings(settings)
            try:
                query = embeddings.embed_query(gemini.QUERY)
                gemini.validate_vector(query, gemini.DIMENSIONS)
                vectors = embeddings.embed_passages(gemini.PASSAGES)
            except gemini.EmbeddingValidationError:
                raise
            except Exception as error:
                raise DiagnosticFailure(f"Gemini embedding failed. {gemini.provider_error_message(error)}") from None
            if len(vectors) != len(gemini.PASSAGES):
                raise DiagnosticFailure("Gemini did not return exactly one embedding per passage.")
            for vector in vectors:
                gemini.validate_vector(vector, gemini.DIMENSIONS)
            rows = vector_scores(connection, query, vectors)
        print("The transaction ended and PostgreSQL dropped the temporary vector table.")
    finally:
        engine.dispose()
    verify_vector_scores(rows, query, vectors)


def check_auth(settings: Settings) -> None:
    admin = create_supabase_client(settings, admin=True)
    public = create_supabase_client(settings)
    email = f"clientlaunch-diag-{uuid4().hex}@example.com"
    password = "aA1!" + secrets.token_urlsafe(32)
    try:
        created = admin.auth.admin.create_user(
            {"email": email, "password": password, "email_confirm": True}
        ).user
        if created is None or created.email != email:
            raise DiagnosticFailure("Supabase did not confirm ownership of the created user.")
        user_id = str(UUID(created.id))
    except Exception:
        print(f"Auth cleanup: creation unconfirmed. Check for the synthetic user {email}.")
        raise

    try:
        result = public.auth.sign_in_with_password({"email": email, "password": password})
        session = result.session
        if (
            result.user is None
            or result.user.id != user_id
            or result.user.email != email
            or session is None
            or session.user.id != user_id
            or not session.access_token
            or not session.refresh_token
        ):
            raise DiagnosticFailure("Sign-in did not return the expected identity and session.")
        print("The publishable-key client signed in and verified the synthetic identity and session.")
    finally:
        try:
            admin.auth.admin.delete_user(user_id)
        except Exception as error:
            print(f"Auth cleanup FAILED for {email}. {safe_error(error)}")
            raise DiagnosticFailure("The diagnostic user may remain in Auth.") from None
        print("Auth cleanup: deleted the synthetic user created by this run.")


def check_storage(settings: Settings) -> None:
    storage = create_supabase_client(settings, admin=True).storage
    bucket_id = f"clientlaunch-diag-{uuid4().hex}"
    try:
        storage.create_bucket(bucket_id, options={"public": False})
    except Exception:
        print(f"Storage cleanup: creation unconfirmed. Check for the diagnostic bucket {bucket_id}.")
        raise

    bucket = None
    try:
        bucket = storage.from_(bucket_id)
        bucket.upload(
            OBJECT_PATH,
            OBJECT_CONTENT,
            {"content-type": "text/plain", "upsert": "false"},
        )
        if bucket.download(OBJECT_PATH) != OBJECT_CONTENT:
            raise DiagnosticFailure("The downloaded object did not match the uploaded bytes.")
        response = httpx.get(bucket.get_public_url(OBJECT_PATH), timeout=8, follow_redirects=False)
        if not public_access_denied(response):
            raise DiagnosticFailure(f"The anonymous public URL returned unexpected HTTP {response.status_code}.")
        print(f"Upload and download matched. Anonymous access returned HTTP {response.status_code}.")
    finally:
        cleanup_failed = False
        if bucket is not None:
            try:
                bucket.remove([OBJECT_PATH])
            except Exception as error:
                print(f"Storage object cleanup FAILED for {bucket_id}/{OBJECT_PATH}. {safe_error(error)}")
                cleanup_failed = True
        try:
            storage.delete_bucket(bucket_id)
        except Exception as error:
            print(f"Storage bucket cleanup FAILED for {bucket_id}. {safe_error(error)}")
            cleanup_failed = True
        if cleanup_failed:
            raise DiagnosticFailure("Storage cleanup was incomplete. Check the reported resources.") from None
        print("Storage cleanup: removed the diagnostic object and bucket.")


def public_access_denied(response: httpx.Response) -> bool:
    if response.status_code in (401, 403, 404):
        return True
    if response.status_code != 400:
        return False
    try:
        # Storage can wrap a 404 or 403 in an HTTP 400 JSON response.
        body = response.json()
        return isinstance(body, dict) and str(body.get("statusCode")) in ("401", "403", "404")
    except ValueError:
        return False


def safe_error(error: Exception) -> str:
    if isinstance(
        error,
        (
            DiagnosticFailure,
            DatabaseConfigurationError,
            SupabaseConfigurationError,
            GeminiConfigurationError,
            gemini.EmbeddingValidationError,
        ),
    ):
        return str(error)
    if isinstance(error, (AuthApiError, StorageException)):
        status = getattr(error, "status", getattr(error, "statusCode", None))
        if isinstance(status, int) and 400 <= status < 600:
            return f"Supabase returned HTTP {status}."
    if isinstance(error, DBAPIError):
        sqlstate = getattr(error.orig, "sqlstate", None)
        if sqlstate in {"28P01", "42501", "42704", "42883"}:
            return f"PostgreSQL returned SQLSTATE {sqlstate}. Check credentials, privileges, or extension setup."
        return "PostgreSQL request failed. Check the session pooler URL, credentials, TLS, and network."
    return f"Check provider configuration and network access ({type(error).__name__})."


def main() -> int:
    checks = {
        "postgres": check_postgres,
        "pgvector": check_pgvector,
        "auth": check_auth,
        "storage": check_storage,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", required=True, choices=(*checks, "all"))
    parser.add_argument("--confirm-free-tier", action="store_true")
    args = parser.parse_args()
    if not args.confirm_free_tier:
        parser.error("Confirm the dedicated Supabase and any required Gemini project are Free tier.")

    previous_log_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        try:
            settings = Settings()
        except Exception:
            print("Configuration: FAILED. Check the root .env.")
            return 1
        selected = checks if args.check == "all" else {args.check: checks[args.check]}
        exit_code = 0
        for name, check in selected.items():
            try:
                check(settings)
            except Exception as error:
                print(f"{name}: FAILED. {safe_error(error)}")
                exit_code = 1
            else:
                print(f"{name}: PASS")
        return exit_code
    finally:
        logging.disable(previous_log_level)


if __name__ == "__main__":
    raise SystemExit(main())
