from unittest.mock import MagicMock, Mock

import pytest
from psycopg.rows import dict_row
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations import langgraph_postgres as postgres
from app.integrations.database import DatabaseConfigurationError


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        database_url=SecretStr(
            "postgresql://demo:synthetic@demo.pooler.supabase.com:5432/postgres?sslmode=verify-full"
        ),
    )


@pytest.mark.parametrize("setup", [False, True])
def test_factory_checks_tls_and_scopes_schema(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, setup: bool
) -> None:
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.pgconn.ssl_in_use = True
    connection.execute.return_value.fetchone.return_value = {"schema": postgres.CHECKPOINT_SCHEMA}
    constructor = Mock()
    monkeypatch.setattr(postgres.psycopg, "connect", connect)
    monkeypatch.setattr(postgres, "PostgresSaver", constructor)

    with postgres.open_postgres_checkpointer(settings, setup=setup) as saver:
        assert saver is constructor.return_value
        constructor.assert_called_once_with(connection)

    options = connect.call_args.kwargs
    assert options["autocommit"] is True
    assert options["row_factory"] is dict_row
    assert options["prepare_threshold"] is None
    assert options["sslmode"] == "verify-full"
    assert options["host"] == "demo.pooler.supabase.com"
    assert options["port"] == 5432
    commands = [step.args[0] for step in connection.execute.call_args_list]
    sql = [step if isinstance(step, str) else step.as_string() for step in commands]
    assert sql[-2:] == [
        'SET search_path TO "clientlaunch_langgraph", pg_catalog',
        "SELECT pg_catalog.current_schema() AS schema",
    ]
    if setup:
        assert sql[0] == 'CREATE SCHEMA IF NOT EXISTS "clientlaunch_langgraph"'
        constructor.return_value.setup.assert_called_once_with()
    else:
        assert len(sql) == 2
        constructor.return_value.setup.assert_not_called()
    connect.return_value.__exit__.assert_called_once()


def test_factory_does_not_write_without_tls(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.pgconn.ssl_in_use = False
    monkeypatch.setattr(postgres.psycopg, "connect", connect)
    with pytest.raises(DatabaseConfigurationError, match="TLS"):
        with postgres.open_postgres_checkpointer(settings, setup=True):
            pytest.fail("Unsafe connection was yielded")
    connection.execute.assert_not_called()
    connect.return_value.__exit__.assert_called_once()
