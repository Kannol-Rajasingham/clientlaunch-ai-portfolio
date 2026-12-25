import sys
from unittest.mock import Mock

import pytest
from google.genai import errors
from google.genai.types import ContentEmbedding, EmbedContentResponse
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.integrations.gemini import GeminiConfigurationError
from app.integrations.gemini_embeddings import Passage, create_gemini_embeddings
from backend.scripts import gemini_embedding_diagnostic as diagnostic


def test_embedding_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIENTLAUNCH_GEMINI_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("CLIENTLAUNCH_GEMINI_EMBEDDING_DIMENSIONS", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.gemini_embedding_model == "gemini-embedding-2"
    assert defaults.gemini_embedding_dimensions == 768

    monkeypatch.setenv("CLIENTLAUNCH_GEMINI_EMBEDDING_MODEL", " models/gemini-embedding-2 ")
    monkeypatch.setenv("CLIENTLAUNCH_GEMINI_EMBEDDING_DIMENSIONS", "1536")
    settings = Settings(_env_file=None)
    assert settings.gemini_embedding_model == "models/gemini-embedding-2"
    assert settings.gemini_embedding_dimensions == 1536


@pytest.mark.parametrize(
    "overrides",
    [
        {"gemini_embedding_model": " "},
        {"gemini_embedding_dimensions": "invalid"},
        {"gemini_embedding_dimensions": 0},
        {"gemini_embedding_dimensions": 3073},
    ],
)
def test_invalid_embedding_settings(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_embedding_factory_requires_explicit_key() -> None:
    with pytest.raises(GeminiConfigurationError, match="CLIENTLAUNCH_GEMINI_API_KEY"):
        create_gemini_embeddings(Settings(_env_file=None, gemini_api_key=SecretStr(" ")))


def test_langchain_passes_embedding_2_format_to_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    constructor = Mock()
    invoke = constructor.return_value.models.embed_content
    invoke.side_effect = [
        EmbedContentResponse(embeddings=[ContentEmbedding(values=[1.0])]),
        EmbedContentResponse(
            embeddings=[ContentEmbedding(values=[2.0]), ContentEmbedding(values=[3.0])]
        ),
    ]
    monkeypatch.setattr("langchain_google_genai.embeddings.Client", constructor)
    settings = Settings(
        _env_file=None,
        gemini_api_key=SecretStr("synthetic-placeholder"),
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=1,
    )

    embeddings = create_gemini_embeddings(settings)
    assert embeddings.embed_query("Where is kickoff?") == [1.0]
    assert embeddings.embed_passages([Passage("First", "Agenda"), Passage("Second")]) == [
        [2.0],
        [3.0],
    ]
    assert embeddings.embed_passages([]) == []
    assert constructor.call_args.kwargs["api_key"] == "synthetic-placeholder"
    assert invoke.call_count == 2
    query, batch = [call.kwargs for call in invoke.call_args_list]
    assert query["contents"] == "task: search result | query: Where is kickoff?"
    assert batch["contents"] == [
        {"parts": [{"text": "title: Agenda | text: First"}]},
        {"parts": [{"text": "title: none | text: Second"}]},
    ]
    for request in (query, batch):
        assert request["model"] == "gemini-embedding-2"
        assert request["config"].model_dump(exclude_none=True) == {"output_dimensionality": 1}


@pytest.mark.parametrize(
    ("vector", "message"),
    [
        ([1.0], "Expected 2 dimensions"),
        ([1.0, float("nan")], "non-finite"),
        ([1.0, float("inf")], "non-finite"),
        ([0.0, 0.0], "nonzero"),
    ],
)
def test_vector_validation(vector: list[float], message: str) -> None:
    with pytest.raises(diagnostic.EmbeddingValidationError, match=message):
        diagnostic.validate_vector(vector, 2)


def test_norm_cosine_and_ranking() -> None:
    assert diagnostic.validate_vector([3.0, 4.0], 2) == 5.0
    assert diagnostic.cosine_similarity([1.0, 0.0], [-2.0, 0.0]) == -1.0
    assert diagnostic.cosine_similarity([1.0, 0.0], [3.0, 4.0]) == pytest.approx(0.6)
    passages = (Passage("off topic"), Passage("on topic"), Passage("another match"))
    ranked = diagnostic.rank_passages([1.0, 0.0], passages, [[0, 1], [2, 0], [3, 4]])
    assert [passage for passage, _ in ranked] == [passages[1], passages[2], passages[0]]
    with pytest.raises(diagnostic.EmbeddingValidationError, match="3 passage vectors"):
        diagnostic.rank_passages([1.0, 0.0], passages, [[0, 1]])


@pytest.mark.parametrize(("unrelated", "exit_code"), [([0.0, 1.0], 0), ([1.0, 0.0], 1)])
def test_diagnostic_reports_ranking_and_checks_strict_relevance(
    unrelated: list[float], exit_code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    embeddings = Mock()
    padding = [0.0] * 766
    embeddings.embed_query.return_value = [1.0, 0.0] + padding
    embeddings.embed_passages.return_value = [
        [1.0, 0.0] + padding,
        [3.0, 4.0] + padding,
        unrelated + padding,
    ]
    assert diagnostic.run_diagnostic(embeddings) == exit_code
    embeddings.embed_query.assert_called_once_with(diagnostic.QUERY)
    embeddings.embed_passages.assert_called_once_with(diagnostic.PASSAGES)
    output = capsys.readouterr().out
    assert "Dimensions [768, 768, 768]" in output
    assert "0.600000000 | Pre-kickoff scope review" in output
    assert f"Retrieval: {'PASS' if exit_code == 0 else 'FAIL'}" in output


def test_diagnostic_sanitizes_api_errors_and_stops(capsys: pytest.CaptureFixture[str]) -> None:
    embeddings = Mock()
    sdk_error = errors.ClientError(429, {"error": {"message": "secret-placeholder"}})
    wrapped_error = RuntimeError("secret-placeholder")
    wrapped_error.__cause__ = sdk_error
    embeddings.embed_query.side_effect = wrapped_error
    assert diagnostic.run_diagnostic(embeddings) == 1
    embeddings.embed_passages.assert_not_called()
    output = capsys.readouterr().out
    assert "HTTP 429" in output
    assert "secret-placeholder" not in output


def test_diagnostic_requires_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = Mock()
    monkeypatch.setattr(diagnostic, "create_gemini_embeddings", factory)
    monkeypatch.setattr(sys, "argv", ["gemini_embedding_diagnostic"])
    with pytest.raises(SystemExit) as result:
        diagnostic.main()
    assert result.value.code == 2
    factory.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [{"gemini_embedding_model": "gemini-embedding-001"}, {"gemini_embedding_dimensions": 1536}],
)
def test_diagnostic_requires_selected_model_and_dimensions(
    overrides: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(_env_file=None, **overrides)
    factory = Mock()
    monkeypatch.setattr(diagnostic, "Settings", lambda: settings)
    monkeypatch.setattr(diagnostic, "create_gemini_embeddings", factory)
    monkeypatch.setattr(sys, "argv", ["gemini_embedding_diagnostic", "--confirm-free-tier"])
    assert diagnostic.main() == 1
    assert "requires gemini-embedding-2 at 768 dimensions" in capsys.readouterr().out
    factory.assert_not_called()
