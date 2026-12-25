"""Bounded chunking and embedding inputs shared by indexing and retrieval."""

from dataclasses import dataclass, field
from math import hypot, isfinite
from uuid import UUID

from langsmith.run_helpers import tracing_context
from pydantic import BaseModel

from app.contract_analysis.provider_errors import ProviderErrorDetails, describe_provider_error
from app.contract_analysis.workflow import _private_model_call
from app.core.config import Settings
from app.db.document_records import DocumentError
from app.integrations.local_embeddings import (
    DIMENSIONS as EMBEDDING_DIMENSIONS, FORMAT as EMBEDDING_FORMAT, MODEL as EMBEDDING_MODEL,
    LocalEmbeddings, Passage, load_local_embeddings,
)
from app.pdf_parser import ParsedPdf

CHUNK_CHARACTERS = 1600
OVERLAP_CHARACTERS = 240
MAX_CHUNKS = 72
EMBEDDING_BATCH = 5
MAX_QUERY_CHARACTERS = 400
MAX_RESULTS = 6


class SearchEmbeddingError(DocumentError):
    def __init__(self, error: Exception) -> None:
        invalid = isinstance(error, DocumentError) and error.code == "invalid_embedding"
        self.details = (ProviderErrorDetails(None, None, None, "invalid_embedding", "The query embedding failed vector validation.")
                        if invalid else describe_provider_error(error))
        super().__init__(503, "invalid_embedding" if invalid else "embedding_unavailable")


@dataclass(frozen=True, slots=True)
class Chunk:
    page: int
    section: str | None
    text: str = field(repr=False)


class KnowledgeSource(BaseModel):
    chunk_id: UUID
    document_id: UUID
    version_id: UUID
    version_no: int
    title: str
    page_start: int
    page_end: int
    section: str | None


class KnowledgePassage(KnowledgeSource):
    text: str


class KnowledgeHit(KnowledgePassage):
    similarity: float


def _windows(content: str) -> list[str]:
    windows = []
    start = 0
    while len(content) - start > CHUNK_CHARACTERS:
        limit = start + CHUNK_CHARACTERS
        boundary = content.rfind(" ", limit - OVERLAP_CHARACTERS, limit + 1)
        end = boundary if boundary != -1 else limit
        windows.append(content[start:end].strip())
        tail = end - OVERLAP_CHARACTERS
        boundary = content.find(" ", tail, end)
        start = boundary + 1 if boundary != -1 else tail
    if rest := content[start:].strip():
        windows.append(rest)
    return windows


def chunk_pdf(pdf: ParsedPdf) -> list[Chunk]:
    """Use page boundaries and explicit section headings with a fixed character budget."""
    chunks: list[Chunk] = []
    section = None
    for page in pdf.pages:
        lines: list[str] = []
        for line in page.text.splitlines():
            clean = " ".join(line.split())
            if clean.startswith(("SECTION: ", "# ")):
                chunks.extend(Chunk(page.page_number, section, part) for part in _windows(" ".join(lines)))
                section = clean.split(" ", 1)[1][:120]
                lines.clear()
            elif clean:
                lines.append(clean)
        chunks.extend(Chunk(page.page_number, section, part) for part in _windows(" ".join(lines)))
        if len(chunks) > MAX_CHUNKS:
            raise DocumentError(422, "too_many_knowledge_chunks")
    if not chunks:
        raise DocumentError(422, "empty_pdf")
    return chunks


def validate_vector(vector: list[float]) -> list[float]:
    try:
        if not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSIONS or any(
            type(value) not in (float, int) or not isfinite(value) for value in vector
        ):
            raise DocumentError(503, "invalid_embedding")
        norm = hypot(*vector)
    except OverflowError:
        raise DocumentError(503, "invalid_embedding") from None
    if not isfinite(norm) or norm == 0:
        raise DocumentError(503, "invalid_embedding")
    # Normalize before pgvector's float32 conversion so finite outputs retain nonzero norm.
    return [value / norm for value in vector]


def knowledge_embedder(settings: Settings) -> LocalEmbeddings:
    try:
        return load_local_embeddings(settings.bge_model_dir)
    except Exception:
        raise DocumentError(503, "embedding_unavailable") from None


def embed_chunks(embedder: LocalEmbeddings, title: str, chunks: list[Chunk]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for offset in range(0, len(chunks), EMBEDDING_BATCH):
        batch = chunks[offset:offset + EMBEDDING_BATCH]
        try:
            with _private_model_call(), tracing_context(enabled=False, parent=False, inherit_parent_tags_and_metadata=False):
                output = embedder.embed_passages([Passage(chunk.text, title) for chunk in batch])
        except Exception:
            raise DocumentError(503, "embedding_unavailable") from None
        if not isinstance(output, list) or len(output) != len(batch):
            raise DocumentError(503, "invalid_embedding")
        vectors.extend(validate_vector(vector) for vector in output)
    return vectors


def embed_search(embedder: LocalEmbeddings, query: str) -> list[float]:
    try:
        with _private_model_call(), tracing_context(enabled=False, parent=False, inherit_parent_tags_and_metadata=False):
            result = embedder.embed_query(query)
        return validate_vector(result)
    except Exception as error:
        raise SearchEmbeddingError(error) from None
