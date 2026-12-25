from unittest.mock import Mock

import pytest
from langsmith.run_helpers import get_tracing_context
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations import langsmith as tracing


def test_settings_default_off_and_exclude_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIENTLAUNCH_LANGSMITH_TRACING", raising=False)
    monkeypatch.delenv("CLIENTLAUNCH_LANGSMITH_PROJECT", raising=False)
    monkeypatch.setenv("CLIENTLAUNCH_LANGSMITH_API_KEY", "fake-key-value")
    settings = Settings(_env_file=None)
    assert settings.langsmith_api_key == SecretStr("fake-key-value")
    assert settings.langsmith_tracing is False
    assert settings.langsmith_project == "clientlaunch-demo"
    assert "langsmith_api_key" not in settings.model_dump()
    assert "fake-key-value" not in repr(settings)
    assert "fake-key-value" not in settings.model_dump_json()


def test_disabled_tracing_does_not_create_client_or_send(monkeypatch: pytest.MonkeyPatch) -> None:
    constructor = Mock()
    monkeypatch.setattr(tracing, "Client", constructor)
    settings = Settings(_env_file=None, langsmith_tracing=False, langsmith_api_key=SecretStr("fake"))
    client = tracing.create_langsmith_client(settings)
    runs = []
    with tracing.record_run(runs, tracing.new_run("workflow", "chain")):
        assert get_tracing_context()["enabled"] is False
        executed = True
    assert executed
    assert not tracing.publish_runs(client, settings.langsmith_project, runs)
    constructor.assert_not_called()


def test_explicit_client_uses_conservative_privacy(monkeypatch: pytest.MonkeyPatch) -> None:
    constructor = Mock()
    monkeypatch.setattr(tracing, "Client", constructor)
    with pytest.raises(tracing.LangSmithConfigurationError, match="CLIENTLAUNCH_LANGSMITH_API_KEY"):
        tracing.create_langsmith_client(Settings(_env_file=None, langsmith_tracing=True, langsmith_api_key=None))
    constructor.assert_not_called()
    settings = Settings(_env_file=None, langsmith_tracing=True, langsmith_api_key=SecretStr("fake"))
    assert tracing.create_langsmith_client(settings) is constructor.return_value
    options = constructor.call_args.kwargs
    assert options["api_key"] == "fake"
    assert options["hide_inputs"] is options["hide_outputs"] is options["hide_metadata"] is True
    assert options["omit_traced_runtime_info"] is True
    assert options["tracing_mode"] == "langsmith"
    assert options["retry_config"].total == 0


@pytest.mark.parametrize("failure", ["upload", "flush", None])
def test_delivery_failure_leaves_core_result_intact(failure: str | None) -> None:
    service = Mock()
    if failure == "upload":
        service.batch_ingest_runs.side_effect = OSError("fake-sensitive-detail")
    if failure == "flush":
        service.flush.side_effect = TimeoutError("fake-sensitive-detail")
    runs = []
    with tracing.record_run(runs, tracing.new_run("core work", "chain")) as run:
        run["outputs"] = {"completed": True}

    assert tracing.publish_runs(service, "test-project", runs) is (failure is None)
    assert runs[0]["outputs"] == {"completed": True}
    assert service.batch_ingest_runs.call_args.kwargs["create"][0]["session_name"] == "test-project"
    if failure != "upload":
        service.flush.assert_called_once_with(timeout=5)
