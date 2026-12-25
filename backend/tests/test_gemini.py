from unittest.mock import Mock

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations import gemini


def test_settings_can_start_without_gemini_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIENTLAUNCH_GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("CLIENTLAUNCH_GEMINI_MODEL", raising=False)

    settings = Settings(_env_file=None)

    assert settings.gemini_api_key is None
    assert settings.gemini_model == "gemini-3.1-flash-lite"
    with pytest.raises(gemini.GeminiConfigurationError, match="CLIENTLAUNCH_GEMINI_API_KEY"):
        gemini.create_gemini_model(settings)


def test_gemini_factory_uses_only_explicit_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    placeholder = "synthetic-unit-test-value"
    monkeypatch.setenv("CLIENTLAUNCH_GEMINI_API_KEY", placeholder)
    monkeypatch.setenv("CLIENTLAUNCH_GEMINI_MODEL", "gemini-example")
    constructor = Mock()
    monkeypatch.setattr(gemini, "ChatGoogleGenerativeAI", constructor)

    settings = Settings(_env_file=None)
    model = gemini.create_gemini_model(settings)

    assert isinstance(settings.gemini_api_key, SecretStr)
    assert placeholder not in repr(settings)
    assert "gemini_api_key" not in settings.model_dump()
    assert placeholder not in settings.model_dump_json()
    assert model is constructor.return_value
    constructor.assert_called_once_with(
        model="gemini-example",
        api_key=SecretStr(placeholder),
        vertexai=False,
        timeout=30,
        max_retries=1,
        thinking_level=None,
        client_args=None,
    )


@pytest.mark.parametrize(
    ("key", "model", "setting"),
    [
        ("  ", "gemini-example", "CLIENTLAUNCH_GEMINI_API_KEY"),
        ("synthetic-unit-test-value", "  ", "CLIENTLAUNCH_GEMINI_MODEL"),
    ],
)
def test_gemini_factory_rejects_blank_settings(key: str, model: str, setting: str) -> None:
    settings = Settings(gemini_api_key=SecretStr(key), gemini_model=model, _env_file=None)

    with pytest.raises(gemini.GeminiConfigurationError, match=setting):
        gemini.create_gemini_model(settings)
