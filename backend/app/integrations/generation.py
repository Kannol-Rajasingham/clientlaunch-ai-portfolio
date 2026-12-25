"""Select the configured generation provider while keeping workflow validation local."""

from copy import deepcopy

from pydantic import BaseModel, SecretStr

from app.core.config import Settings
from app.integrations.groq import GroqGeneration, GroqProviderError


def has_key(key: SecretStr | None) -> bool:
    return key is not None and bool(key.get_secret_value().strip())


def generation_available(settings: Settings, gemini_model: str | None) -> bool:
    if settings.generation_provider == "groq":
        return has_key(settings.groq_api_key)
    return bool((gemini_model or "").strip()) and has_key(settings.gemini_api_key)


def create_generation_model(settings: Settings, gemini_model: str | None, timeout: int, gemini_factory):
    if settings.generation_provider == "groq":
        if settings.groq_api_key is None:
            raise GroqProviderError("configuration")
        return GroqGeneration(settings.groq_api_key, timeout, settings.groq_token_budget)
    return gemini_factory(settings.model_copy(update={"gemini_model": gemini_model or ""}),
                          thinking_level="low", allow_redirects=False, timeout_seconds=timeout)


def gemini_response_schema(original: dict, *, omit_defaults: bool = False) -> dict:
    """Remove array ceilings from a copy of the Pydantic schema for Gemini."""
    schema = deepcopy(original)

    def clean(node: dict) -> None:
        node.pop("maxItems", None)
        if omit_defaults:
            node.pop("default", None)
        for keyword in ("$defs", "properties"):
            for child in node.get(keyword, {}).values():
                clean(child)
        if "items" in node:
            clean(node["items"])
        for child in node.get("anyOf", ()):
            clean(child)

    clean(schema)
    return schema


def bind_json(model, schema: type[BaseModel], *, gemini_tokens: int, groq_tokens: int):
    if isinstance(model, GroqGeneration):
        return model.bind(schema, cap=groq_tokens)
    return model.bind(response_mime_type="application/json",
                      response_json_schema=gemini_response_schema(schema.model_json_schema(), omit_defaults=True),
                      max_output_tokens=gemini_tokens, max_retries=1, automatic_continuation=False)


def bind_tool(model, schema: type[BaseModel], *, gemini_tokens: int):
    return model.bind_tools([schema], tool_choice="any", max_output_tokens=gemini_tokens,
                            max_retries=1, automatic_continuation=False)
