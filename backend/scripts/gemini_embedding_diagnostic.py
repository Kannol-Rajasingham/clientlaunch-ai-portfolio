"""Opt-in semantic retrieval check using four synthetic Gemini embeddings."""

import argparse
import logging
import warnings
from collections.abc import Sequence
from math import fsum, hypot, isfinite

from google.genai.errors import APIError

from app.core.config import Settings
from app.integrations.gemini import GeminiConfigurationError
from app.integrations.gemini_embeddings import GeminiEmbeddings, Passage, create_gemini_embeddings

MODEL = "gemini-embedding-2"
DIMENSIONS = 768
QUERY = "How should a project manager prepare for a client kickoff meeting?"
PASSAGES = (
    Passage(
        "Before a new engagement begins, draft an agenda, confirm the client sponsor and "
        "delivery leads, and send the invitation with the signed scope and meeting goals.",
        "Kickoff checklist",
    ),
    Passage(
        "Review deliverables and acceptance criteria with the client sponsor, identify open "
        "questions, and collect milestones to discuss at the first project meeting.",
        "Pre-kickoff scope review",
    ),
    Passage(
        "Sow basil in warm soil and water it regularly. Harvest the leaves before the plant flowers.",
        "Growing basil",
    ),
)


class EmbeddingValidationError(ValueError):
    """The returned vectors cannot be used for the retrieval check."""


def validate_vector(vector: Sequence[float], dimensions: int) -> float:
    if len(vector) != dimensions:
        raise EmbeddingValidationError(f"Expected {dimensions} dimensions, received {len(vector)}.")
    if not all(isfinite(value) for value in vector):
        raise EmbeddingValidationError("Vector contains a non-finite value.")
    norm = hypot(*vector)
    if not isfinite(norm) or norm == 0:
        raise EmbeddingValidationError("Vector must have a finite, nonzero norm.")
    return norm


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    left_norm = validate_vector(left, len(left))
    right_norm = validate_vector(right, len(left))
    return fsum(
        (a / left_norm) * (b / right_norm) for a, b in zip(left, right, strict=True)
    )


def rank_passages(
    query_vector: Sequence[float],
    passages: Sequence[Passage],
    vectors: Sequence[Sequence[float]],
) -> list[tuple[Passage, float]]:
    if len(passages) != len(vectors):
        raise EmbeddingValidationError(
            f"Expected {len(passages)} passage vectors, received {len(vectors)}."
        )
    return sorted(
        (
            (passage, cosine_similarity(query_vector, vector))
            for passage, vector in zip(passages, vectors, strict=True)
        ),
        key=lambda entry: entry[1],
        reverse=True,
    )


def provider_error_message(error: Exception) -> str:
    # LangChain wraps SDK errors. Report status codes without printing raw provider details.
    sdk_error = error if isinstance(error, APIError) else error.__cause__
    if isinstance(sdk_error, APIError):
        code = sdk_error.code
        messages = {
            400: "Request rejected. Check the API key and embedding request compatibility.",
            401: "Authentication failed. Check the API key.",
            403: "Access denied. Check project permissions.",
            404: "The configured model is unavailable to this project.",
            429: "Rate limit or quota exhausted. Check Free-tier limits in Google AI Studio.",
        }
        return f"HTTP {code}. {messages.get(code, 'Check Google AI Studio or provider status.')}"
    return f"Check network access or SDK compatibility ({type(error).__name__})."


def run_diagnostic(embeddings: GeminiEmbeddings) -> int:
    stage = "Single-query embedding"
    try:
        query_vector = embeddings.embed_query(QUERY)
        query_norm = validate_vector(query_vector, DIMENSIONS)
        print(f"{stage}: PASS. {len(query_vector)} dimensions, norm {query_norm:.9f}.")

        stage = "Passage batch"
        vectors = embeddings.embed_passages(PASSAGES)
        ranked = rank_passages(query_vector, PASSAGES, vectors)
        dimensions = ", ".join(str(len(vector)) for vector in vectors)
        print(f"{stage}: PASS. Dimensions [{dimensions}]. All vectors are finite with nonzero norms.")
    except EmbeddingValidationError as error:
        print(f"{stage}: FAIL. {error}")
        return 1
    except Exception as error:
        print(f"{stage}: BLOCKED. {provider_error_message(error)}")
        return 1

    print(f"Query: {QUERY}")
    for rank, (passage, score) in enumerate(ranked, start=1):
        print(f"{rank}. {score:.9f} | {passage.title} | {passage.text}")
    scores = dict(ranked)
    if min(scores[PASSAGES[0]], scores[PASSAGES[1]]) <= scores[PASSAGES[2]]:
        print("Retrieval: FAIL. Expected both kickoff passages to score above the basil passage.")
        return 1
    print("Retrieval: PASS. Both kickoff passages scored above the basil passage.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--confirm-free-tier",
        action="store_true",
        help="Confirm the configured key belongs to a Free-tier Google AI Studio project.",
    )
    if not parser.parse_args().confirm_free_tier:
        parser.error("Verify the project is Free tier, then pass --confirm-free-tier.")

    logging.disable(logging.CRITICAL)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            settings = Settings()
            if (
                settings.gemini_embedding_model.removeprefix("models/") != MODEL
                or settings.gemini_embedding_dimensions != DIMENSIONS
            ):
                raise GeminiConfigurationError(
                    f"This check requires {MODEL} at {DIMENSIONS} dimensions."
                )
            embeddings = create_gemini_embeddings(settings)
        except GeminiConfigurationError as error:
            print(f"Configuration: BLOCKED. {error}")
            return 1
        except Exception:
            print("Configuration: BLOCKED. Check the root .env and Gemini SDK installation.")
            return 1
        print(f"Model: {MODEL}, requested dimensions: {DIMENSIONS}")
        return run_diagnostic(embeddings)


if __name__ == "__main__":
    raise SystemExit(main())
