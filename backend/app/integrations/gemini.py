from typing import Literal

from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import SecretStr

from app.core.config import Settings


class GeminiConfigurationError(ValueError):
    """Gemini was requested without the required configuration."""


def require_gemini_api_key(settings: Settings) -> SecretStr:
    key = settings.gemini_api_key
    if key is None or not key.get_secret_value().strip():
        raise GeminiConfigurationError("Set CLIENTLAUNCH_GEMINI_API_KEY in the root .env.")
    return key


def create_gemini_model(
    settings: Settings, *, thinking_level: Literal["low", "medium", "high"] | None = None,
    diagnostic_timeout_seconds: Literal[90] | None = None, allow_redirects: bool = True,
    timeout_seconds: int | None = None,
) -> ChatGoogleGenerativeAI:
    key = require_gemini_api_key(settings)

    model = settings.gemini_model.strip()
    if not model:
        raise GeminiConfigurationError("Set CLIENTLAUNCH_GEMINI_MODEL to a Gemini model ID.")

    return ChatGoogleGenerativeAI(
        model=model,
        api_key=key,
        vertexai=False,
        timeout=diagnostic_timeout_seconds or timeout_seconds or 30,
        max_retries=1,  # The Google SDK counts the initial attempt.
        thinking_level=thinking_level,
        client_args={"follow_redirects": False} if diagnostic_timeout_seconds is not None or not allow_redirects else None,
    )
