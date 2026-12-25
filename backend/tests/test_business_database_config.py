from pathlib import Path

import pytest
from sqlalchemy import URL

from app.core.config import Settings
from app.integrations.database import DatabaseConfigurationError, business_database_url
from backend.scripts import database_bootstrap


def role_url(ca: Path | str, *, user: str = "clientlaunch_runtime", mode: str = "verify-full",
             port: int = 5432, **options: str) -> str:
    return URL.create(
        "postgresql",
        username=f"{user}.abcdefghijklmnopqrst",
        password="synthetic-test-password",
        host="example.pooler.supabase.com",
        port=port,
        database="postgres",
        query={"sslmode": mode, "sslrootcert": str(ca), **options},
    ).render_as_string(hide_password=False)


def test_business_settings_use_only_the_named_secret_for_each_purpose(tmp_path):
    ca = tmp_path / "local certificate.crt"
    ca.touch()
    settings = Settings(
        _env_file=None,
        database_url="invalid-operator-url",
        runtime_database_url=role_url(ca),
        migration_database_url=role_url(ca, user="clientlaunch_migrator"),
    )
    assert business_database_url(settings, purpose="runtime").username.startswith("clientlaunch_runtime.")
    migration = business_database_url(settings, purpose="migration")
    assert migration.username.startswith("clientlaunch_migrator.")
    assert migration.drivername == "postgresql+psycopg"
    assert migration.query["sslrootcert"] == str(ca)
    assert "synthetic-test-password" not in repr(settings)
    assert {"runtime_database_url", "migration_database_url"}.isdisjoint(settings.model_dump())


def test_missing_runtime_does_not_fall_back_to_operator_or_migrator(tmp_path):
    settings = Settings(_env_file=None, runtime_database_url=None, database_url=role_url(tmp_path),
                        migration_database_url=role_url(tmp_path, user="clientlaunch_migrator"))
    with pytest.raises(DatabaseConfigurationError, match="CLIENTLAUNCH_RUNTIME_DATABASE_URL"):
        business_database_url(settings, purpose="runtime")


@pytest.mark.parametrize("options", [
    {"user": "postgres"}, {"user": "clientlaunch_migrator"}, {"mode": "require"},
    {"port": 6543}, {"hostaddr": "127.0.0.1"}, {"options": "-c role=postgres"},
])
def test_rejects_wrong_login_or_transport_parameters(tmp_path, options):
    ca = tmp_path / "test.crt"
    ca.touch()
    settings = Settings(_env_file=None, runtime_database_url=role_url(ca, **options))
    with pytest.raises(DatabaseConfigurationError) as captured:
        business_database_url(settings, purpose="runtime")
    assert "synthetic-test-password" not in str(captured.value)


@pytest.mark.parametrize("relative", [False, True])
def test_rejects_missing_or_relative_ca_file(tmp_path, monkeypatch, relative):
    monkeypatch.chdir(tmp_path)
    existing = Path("test.crt")
    existing.touch()
    ca = existing if relative else tmp_path / "missing.crt"
    settings = Settings(_env_file=None, runtime_database_url=role_url(ca))
    with pytest.raises(DatabaseConfigurationError, match="existing absolute CA file"):
        business_database_url(settings, purpose="runtime")


def test_saving_and_appending_role_settings_preserves_other_env_lines(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    original = b"# local settings\r\nUNRELATED='value\nwith newline'\r\nCLIENTLAUNCH_RUNTIME_DATABASE_URL=\r\n"
    env.write_bytes(original)
    monkeypatch.setattr(database_bootstrap, "ROOT_ENV", env)

    database_bootstrap.save_credentials(original, {
        "CLIENTLAUNCH_RUNTIME_DATABASE_URL": "synthetic-runtime",
        "CLIENTLAUNCH_MIGRATION_DATABASE_URL": "synthetic-migration",
    })

    assert env.read_bytes() == (
        b"# local settings\r\nUNRELATED='value\nwith newline'\r\n"
        b"CLIENTLAUNCH_RUNTIME_DATABASE_URL='synthetic-runtime'\r\n"
        b"CLIENTLAUNCH_MIGRATION_DATABASE_URL='synthetic-migration'\r\n"
    )
