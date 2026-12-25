from unittest.mock import Mock

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations import database, supabase

SETTINGS_FIELDS = (
    "supabase_url",
    "supabase_publishable_key",
    "supabase_secret_key",
    "database_url",
)


def test_supabase_settings_are_optional_and_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    for field in SETTINGS_FIELDS:
        monkeypatch.delenv(f"CLIENTLAUNCH_{field.upper()}", raising=False)
    defaults = Settings(_env_file=None)
    assert all(getattr(defaults, field) is None for field in SETTINGS_FIELDS)

    for field in SETTINGS_FIELDS:
        monkeypatch.setenv(f"CLIENTLAUNCH_{field.upper()}", f"synthetic-{field}")
    settings = Settings(_env_file=None)
    assert all(isinstance(getattr(settings, field), SecretStr) for field in SETTINGS_FIELDS[1:])
    assert not set(SETTINGS_FIELDS) & settings.model_dump().keys()
    assert "synthetic-" not in repr(settings)
    assert "synthetic-" not in settings.model_dump_json()


@pytest.mark.parametrize(("query", "mode"), [("", "require"), ("?sslmode=verify-full", "verify-full")])
def test_database_factory_selects_psycopg_tls_and_small_pool(
    query: str, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructor = Mock()
    monkeypatch.setattr(database, "create_engine", constructor)
    settings = Settings(
        _env_file=None,
        database_url=SecretStr("postgresql://demo:synthetic@demo.pooler.supabase.com/demo" + query),
    )
    assert database.create_database_engine(settings) is constructor.return_value
    args = constructor.call_args
    url = args.args[0]
    assert url.drivername == "postgresql+psycopg"
    assert url.query["sslmode"] == mode
    assert url.port == 5432
    assert args.kwargs == {
        "connect_args": {"connect_timeout": 8, "gssencmode": "disable"},
        "pool_size": 2,
        "max_overflow": 0,
        "pool_timeout": 8,
        "pool_recycle": 300,
        "pool_pre_ping": True,
        "hide_parameters": True,
    }


@pytest.mark.parametrize(
    "url",
    [
        None,
        "synthetic-invalid-connection-string",
        "postgresql://demo:synthetic@pool.example.com/demo?sslmode=prefer",
        "postgresql://demo:synthetic@pool.example.com/demo?host=other.example.com",
    ],
)
def test_database_factory_rejects_unsafe_configuration(url: str | None) -> None:
    settings = Settings(
        _env_file=None, database_url=SecretStr(url) if url is not None else None
    )
    with pytest.raises(database.DatabaseConfigurationError) as failure:
        database.create_database_engine(settings)
    assert "synthetic" not in str(failure.value)


@pytest.mark.parametrize(("admin", "key"), [(False, "sb_publishable_fake"), (True, "sb_secret_fake")])
def test_supabase_factory_keeps_key_roles_separate(
    admin: bool, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructor = Mock()
    monkeypatch.setattr(supabase, "create_client", constructor)
    settings = Settings(
        _env_file=None,
        supabase_url="https://demo.supabase.co",
        supabase_publishable_key=SecretStr("sb_publishable_fake"),
        supabase_secret_key=SecretStr("sb_secret_fake"),
    )
    assert supabase.create_supabase_client(settings, admin=admin) is constructor.return_value
    assert constructor.call_args.args == ("https://demo.supabase.co", key)
    options = constructor.call_args.kwargs["options"]
    assert options.persist_session is False
    assert options.auto_refresh_token is False


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://demo.supabase.co", None),
        ("https://demo.supabase.co", "sb_secret_synthetic"),
        ("https://user:synthetic@demo.supabase.co", "sb_publishable_fake"),
        ("http://demo.supabase.co", "sb_publishable_fake"),
    ],
)
def test_supabase_factory_rejects_insecure_url_or_wrong_key(
    url: str, key: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructor = Mock()
    monkeypatch.setattr(supabase, "create_client", constructor)
    settings = Settings(
        _env_file=None,
        supabase_url=url,
        supabase_publishable_key=SecretStr(key) if key is not None else None,
    )
    with pytest.raises(supabase.SupabaseConfigurationError) as failure:
        supabase.create_supabase_client(settings)
    assert "synthetic" not in str(failure.value)
    constructor.assert_not_called()
