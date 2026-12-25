from collections.abc import Sequence
from dataclasses import dataclass

from google.genai.types import EmbedContentConfig, HttpOptions, HttpRetryOptions
from langchain_google_genai import GoogleGenerativeAIEmbeddings

from app.core.config import Settings
from app.integrations.gemini import require_gemini_api_key


@dataclass(frozen=True)
class Passage:
    text: str
    title: str = "none"


class _PromptBasedEmbeddings(GoogleGenerativeAIEmbeddings):
    def _build_config(
        self,
        *,
        task_type: str | None = None,
        title: str | None = None,
        output_dimensionality: int | None = None,
    ) -> EmbedContentConfig:
        # LangChain 4.5.3 inserts legacy task types. Embedding 2 takes instructions in text.
        return EmbedContentConfig(output_dimensionality=output_dimensionality)


class _BoundedPromptEmbeddings(_PromptBasedEmbeddings):
    def _build_config(
        self, *, task_type: str | None = None, title: str | None = None, output_dimensionality: int | None = None,
    ) -> EmbedContentConfig:
        config = super()._build_config(task_type=task_type, title=title, output_dimensionality=output_dimensionality)
        config.http_options = HttpOptions(timeout=10_000, retry_options=HttpRetryOptions(attempts=1))
        return config


@dataclass(frozen=True)
class GeminiEmbeddings:
    """Synchronous text retrieval embeddings using the Embedding 2 input format."""

    client: GoogleGenerativeAIEmbeddings

    def embed_query(self, query: str) -> list[float]:
        return self.client.embed_query(f"task: search result | query: {query}")

    def embed_passages(self, passages: Sequence[Passage]) -> list[list[float]]:
        if not passages:
            return []
        return self.client.embed_documents(
            [f"title: {passage.title} | text: {passage.text}" for passage in passages]
        )


def create_gemini_embeddings(settings: Settings, *, bounded: bool = False) -> GeminiEmbeddings:
    client_type = _BoundedPromptEmbeddings if bounded else _PromptBasedEmbeddings
    return GeminiEmbeddings(
        client=client_type(
            model=settings.gemini_embedding_model,
            api_key=require_gemini_api_key(settings),
            vertexai=False,
            api_version="v1beta",
            output_dimensionality=settings.gemini_embedding_dimensions,
            client_args={"timeout": 10.0, "follow_redirects": False} if bounded else {"timeout": 30.0},
        )
    )
