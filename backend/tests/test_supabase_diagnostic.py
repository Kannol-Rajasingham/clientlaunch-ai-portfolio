import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call
from uuid import UUID

import httpx
import pytest
from sqlalchemy.dialects.postgresql import psycopg

from app.core.config import Settings
from backend.scripts import supabase_diagnostic as diagnostic

RUN_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
USER_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, gemini_embedding_model="gemini-embedding-2", gemini_embedding_dimensions=768)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    result = MagicMock()
    result.url.host = "demo.pooler.supabase.com"
    result.url.port = 5432
    monkeypatch.setattr(diagnostic, "create_database_engine", Mock(return_value=result))
    return result


def test_postgres_executes_select_and_verifies_tls(
    settings: Settings, engine: MagicMock
) -> None:
    connection = engine.connect.return_value.__enter__.return_value
    connection.execute.return_value.scalar_one.return_value = 1
    connection.connection.driver_connection.pgconn.ssl_in_use = True
    diagnostic.check_postgres(settings)
    assert str(connection.execute.call_args.args[0]) == "SELECT 1"
    engine.dispose.assert_called_once_with()

    connection.connection.driver_connection.pgconn.ssl_in_use = False
    with pytest.raises(diagnostic.DiagnosticFailure, match="TLS"):
        diagnostic.check_postgres(settings)
    assert engine.dispose.call_count == 2


def test_pgvector_sql_is_scoped_and_uses_bound_vectors() -> None:
    connection = Mock()
    connection.execute.return_value = [(1, 768, 0.5)]
    assert diagnostic.vector_scores(connection, [0.0, 1.0], [[1.0, 0.0]]) == [(1, 768, 0.5)]
    ddl, insert, select = [step.args for step in connection.execute.call_args_list]
    assert "CREATE TEMP TABLE" in str(ddl[0])
    assert "vector(768)" in str(ddl[0])
    assert "ON COMMIT DROP" in str(ddl[0])
    assert "INSERT INTO pg_temp." in str(insert[0])
    assert insert[1] == [{"passage_id": 0, "embedding": [1.0, 0.0]}]
    compiled = select[0].compile(dialect=psycopg.dialect())
    assert "FROM pg_temp." in str(compiled)
    assert "1.0 - (embedding <=> CAST(%(query)s AS vector))" in str(compiled)
    assert select[1] == {"query": [0.0, 1.0]}


def test_missing_extension_stops_before_gemini(
    settings: Settings, engine: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = engine.begin.return_value.__enter__.return_value
    connection.execute.return_value.scalar_one_or_none.return_value = None
    factory = Mock()
    monkeypatch.setattr(diagnostic, "create_gemini_embeddings", factory)
    with pytest.raises(diagnostic.DiagnosticFailure, match="Database > Extensions"):
        diagnostic.check_pgvector(settings)
    factory.assert_not_called()
    assert connection.execute.call_count == 1
    engine.dispose.assert_called_once_with()


def test_pgvector_rejects_embedding_model_mismatch(
    settings: Settings, engine: MagicMock
) -> None:
    overrides = settings.model_copy(update={"gemini_embedding_model": "gemini-embedding-001"})
    with pytest.raises(diagnostic.DiagnosticFailure, match="gemini-embedding-2"):
        diagnostic.check_pgvector(overrides)
    engine.begin.assert_not_called()


def test_pgvector_closes_transaction_and_engine_after_insert_failure(
    settings: Settings, engine: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    transaction = engine.begin.return_value
    connection = transaction.__enter__.return_value
    connection.execute.return_value.scalar_one_or_none.return_value = "extensions"
    embeddings = Mock()
    vector = [1.0] + [0.0] * 767
    embeddings.embed_query.return_value = vector
    embeddings.embed_passages.return_value = [vector] * 3
    monkeypatch.setattr(diagnostic, "create_gemini_embeddings", Mock(return_value=embeddings))
    insert_failure = RuntimeError("synthetic insert failure")
    vector_query = Mock(side_effect=insert_failure)
    monkeypatch.setattr(diagnostic, "vector_scores", vector_query)

    with pytest.raises(RuntimeError, match="insert failure"):
        diagnostic.check_pgvector(settings)
    vector_query.assert_called_once_with(connection, vector, [vector] * 3)
    assert connection.execute.call_args_list[1].args[1] == {"schema": "extensions"}
    transaction.__exit__.assert_called_once()
    assert transaction.__exit__.call_args.args[1] is insert_failure
    engine.dispose.assert_called_once_with()


def test_pgvector_matches_python_and_checks_relevance(capsys: pytest.CaptureFixture[str]) -> None:
    padding = [0.0] * 766
    query = [1.0, 0.0] + padding
    vectors = [[1.0, 0.0] + padding, [3.0, 4.0] + padding, [0.0, 1.0] + padding]
    rows = [(0, 768, 1.0), (1, 768, 0.6), (2, 768, 0.0)]
    diagnostic.verify_vector_scores(rows, query, vectors)
    assert "PostgreSQL 0.600000000 | Python 0.600000000" in capsys.readouterr().out
    with pytest.raises(diagnostic.DiagnosticFailure, match="differed from Python"):
        diagnostic.verify_vector_scores([(0, 768, 0.8), *rows[1:]], query, vectors)
    with pytest.raises(diagnostic.DiagnosticFailure, match="strictly above"):
        diagnostic.verify_vector_scores([*rows[:2], (2, 768, 0.6)], query, [*vectors[:2], vectors[1]])


@pytest.fixture
def auth_clients(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock, Mock]:
    admin, public = Mock(), Mock()
    factory = Mock(side_effect=[admin, public])
    monkeypatch.setattr(diagnostic, "create_supabase_client", factory)
    monkeypatch.setattr(diagnostic, "uuid4", lambda: RUN_ID)
    monkeypatch.setattr(diagnostic.secrets, "token_urlsafe", lambda size: "synthetic-test-password")
    user = SimpleNamespace(id=USER_ID, email=f"clientlaunch-diag-{RUN_ID.hex}@example.com")
    admin.auth.admin.create_user.return_value = SimpleNamespace(user=user)
    session = SimpleNamespace(user=user, access_token="synthetic-access", refresh_token="synthetic-refresh")
    public.auth.sign_in_with_password.return_value = SimpleNamespace(user=user, session=session)
    return admin, public, factory


@pytest.mark.parametrize("fail_sign_in", [False, True])
def test_auth_signs_in_separately_and_removes_the_created_user(
    settings: Settings, auth_clients: tuple[Mock, Mock, Mock], fail_sign_in: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    admin, public, factory = auth_clients
    if fail_sign_in:
        public.auth.sign_in_with_password.return_value.session = None
        with pytest.raises(diagnostic.DiagnosticFailure, match="expected identity and session"):
            diagnostic.check_auth(settings)
    else:
        diagnostic.check_auth(settings)
    assert factory.call_args_list == [call(settings, admin=True), call(settings)]
    auth_payload = admin.auth.admin.create_user.call_args.args[0]
    assert auth_payload["email_confirm"] is True
    assert auth_payload["email"].endswith("@example.com")
    public.auth.sign_in_with_password.assert_called_once_with(
        {"email": auth_payload["email"], "password": auth_payload["password"]}
    )
    admin.auth.admin.delete_user.assert_called_once_with(USER_ID)
    output = capsys.readouterr().out
    for value in (auth_payload["password"], "synthetic-access", "synthetic-refresh"):
        assert value not in output


def test_auth_does_not_delete_an_unconfirmed_user(
    settings: Settings, auth_clients: tuple[Mock, Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    admin, public, _ = auth_clients
    admin.auth.admin.create_user.return_value.user.email = "unrelated@example.com"
    with pytest.raises(diagnostic.DiagnosticFailure, match="ownership"):
        diagnostic.check_auth(settings)
    admin.auth.admin.delete_user.assert_not_called()
    public.auth.sign_in_with_password.assert_not_called()
    assert "creation unconfirmed" in capsys.readouterr().out


def test_auth_reports_cleanup_failure_without_provider_detail(
    settings: Settings, auth_clients: tuple[Mock, Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    admin, _, _ = auth_clients
    admin.auth.admin.delete_user.side_effect = RuntimeError("synthetic-sensitive-provider-detail")
    with pytest.raises(diagnostic.DiagnosticFailure, match="may remain"):
        diagnostic.check_auth(settings)
    output = capsys.readouterr().out
    assert "Auth cleanup FAILED" in output
    assert "synthetic-sensitive-provider-detail" not in output


@pytest.fixture
def storage_clients(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock, Mock]:
    storage = Mock()
    bucket = storage.from_.return_value
    public_url = f"https://demo.supabase.co/storage/v1/object/public/clientlaunch-diag-{RUN_ID.hex}/diagnostic.txt"
    bucket.get_public_url.return_value = public_url
    bucket.download.return_value = diagnostic.OBJECT_CONTENT
    factory = Mock(return_value=SimpleNamespace(storage=storage))
    anonymous = Mock(return_value=httpx.Response(400, json={"statusCode": "404"}))
    monkeypatch.setattr(diagnostic, "create_supabase_client", factory)
    monkeypatch.setattr(diagnostic.httpx, "get", anonymous)
    monkeypatch.setattr(diagnostic, "uuid4", lambda: RUN_ID)
    return storage, bucket, anonymous


@pytest.mark.parametrize("unexpected_public_access", [False, True])
def test_storage_uploads_privately_and_scopes_deletion(
    settings: Settings, storage_clients: tuple[Mock, Mock, Mock], unexpected_public_access: bool
) -> None:
    storage, bucket, anonymous = storage_clients
    if unexpected_public_access:
        anonymous.return_value = httpx.Response(200, content=diagnostic.OBJECT_CONTENT)
        with pytest.raises(diagnostic.DiagnosticFailure, match="HTTP 200"):
            diagnostic.check_storage(settings)
    else:
        diagnostic.check_storage(settings)
    bucket_id = f"clientlaunch-diag-{RUN_ID.hex}"
    storage.create_bucket.assert_called_once_with(bucket_id, options={"public": False})
    storage.from_.assert_called_once_with(bucket_id)
    bucket.upload.assert_called_once_with(
        diagnostic.OBJECT_PATH, diagnostic.OBJECT_CONTENT, {"content-type": "text/plain", "upsert": "false"}
    )
    anonymous.assert_called_once_with(bucket.get_public_url.return_value, timeout=8, follow_redirects=False)
    bucket.remove.assert_called_once_with([diagnostic.OBJECT_PATH])
    storage.delete_bucket.assert_called_once_with(bucket_id)


def test_storage_attempts_both_cleanup_operations_after_ambiguous_upload(
    settings: Settings, storage_clients: tuple[Mock, Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    storage, bucket, anonymous = storage_clients
    bucket.upload.side_effect = TimeoutError("synthetic-sensitive-provider-detail")
    bucket.remove.side_effect = RuntimeError("synthetic-sensitive-provider-detail")
    with pytest.raises(diagnostic.DiagnosticFailure, match="cleanup was incomplete"):
        diagnostic.check_storage(settings)
    bucket.remove.assert_called_once_with([diagnostic.OBJECT_PATH])
    storage.delete_bucket.assert_called_once_with(f"clientlaunch-diag-{RUN_ID.hex}")
    anonymous.assert_not_called()
    output = capsys.readouterr().out
    assert "Storage object cleanup FAILED" in output
    assert "synthetic-sensitive-provider-detail" not in output


def test_storage_does_not_delete_an_unconfirmed_bucket(
    settings: Settings, storage_clients: tuple[Mock, Mock, Mock]
) -> None:
    storage, bucket, _ = storage_clients
    storage.create_bucket.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        diagnostic.check_storage(settings)
    bucket.upload.assert_not_called()
    storage.delete_bucket.assert_not_called()


def test_diagnostic_requires_confirmation_before_loading_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = Mock()
    monkeypatch.setattr(diagnostic, "Settings", factory)
    monkeypatch.setattr(sys, "argv", ["supabase_diagnostic", "--check", "all"])
    with pytest.raises(SystemExit) as result:
        diagnostic.main()
    assert result.value.code == 2
    factory.assert_not_called()


def test_all_checks_report_safe_errors_and_continue(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failed = Mock(side_effect=RuntimeError("synthetic-sensitive-provider-detail"))
    passed = Mock()
    monkeypatch.setattr(diagnostic, "Settings", Mock(return_value=settings))
    monkeypatch.setattr(diagnostic, "check_postgres", failed)
    for name in ("check_pgvector", "check_auth", "check_storage"):
        monkeypatch.setattr(diagnostic, name, passed)
    monkeypatch.setattr(sys, "argv", ["supabase_diagnostic", "--check", "all", "--confirm-free-tier"])
    assert diagnostic.main() == 1
    failed.assert_called_once_with(settings)
    assert passed.call_args_list == [call(settings)] * 3
    output = capsys.readouterr().out
    assert "postgres: FAILED" in output
    assert "storage: PASS" in output
    assert "synthetic-sensitive-provider-detail" not in output
