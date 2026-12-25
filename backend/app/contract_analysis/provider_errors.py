"""Allowlisted provider error details for diagnostics and workflow audits."""

import re
from dataclasses import dataclass
from json import JSONDecodeError

from google.genai.errors import APIError, ClientError, ServerError
from httpx import ConnectError, ConnectTimeout, NetworkError, ProtocolError, ReadTimeout, RemoteProtocolError, TimeoutException
from httpx2 import ConnectError as SDKConnectError
from httpx2 import ConnectTimeout as SDKConnectTimeout
from httpx2 import NetworkError as SDKNetworkError
from httpx2 import ProtocolError as SDKProtocolError
from httpx2 import ReadTimeout as SDKReadTimeout
from httpx2 import RemoteProtocolError as SDKRemoteProtocolError
from httpx2 import TimeoutException as SDKTimeoutException
from langchain_core.exceptions import (
    ModelAuthenticationError, ModelInvalidRequestError, ModelNotFoundError, ModelPermissionDeniedError,
    ModelRateLimitError, ModelTimeoutError,
)
from langchain_google_genai.chat_models import (
    ChatGoogleGenerativeAIError, GoogleAPIError, GoogleAuthenticationError, GoogleContextOverflowError,
    GoogleInvalidRequestError, GoogleModelNotFoundError, GooglePermissionDeniedError, GoogleRateLimitError,
)
from langchain_google_genai._common import GoogleGenerativeAIError
from pydantic import ValidationError

from app.integrations.groq import GroqProviderError

_EXCEPTION_TYPES = {
    APIError, ClientError, ServerError, ChatGoogleGenerativeAIError, GoogleAPIError, GoogleAuthenticationError,
    GoogleContextOverflowError, GoogleInvalidRequestError, GoogleModelNotFoundError, GooglePermissionDeniedError,
    GoogleRateLimitError, ModelAuthenticationError, ModelInvalidRequestError, ModelNotFoundError,
    ModelPermissionDeniedError, ModelRateLimitError, ModelTimeoutError, TimeoutError, TimeoutException,
    ConnectTimeout, ReadTimeout, SDKTimeoutException, SDKConnectTimeout, SDKReadTimeout,
    ConnectError, NetworkError, ProtocolError, RemoteProtocolError,
    SDKConnectError, SDKNetworkError, SDKProtocolError, SDKRemoteProtocolError,
    ValidationError, RuntimeError, TypeError, ValueError, IndexError, JSONDecodeError, GoogleGenerativeAIError,
}
_STATUSES = {
    "INVALID_ARGUMENT", "FAILED_PRECONDITION", "OUT_OF_RANGE", "UNAUTHENTICATED", "PERMISSION_DENIED",
    "NOT_FOUND", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED", "CANCELLED", "ABORTED", "ALREADY_EXISTS",
    "UNIMPLEMENTED", "INTERNAL", "UNAVAILABLE", "DATA_LOSS", "UNKNOWN",
}
_SCHEMA_KEYWORDS = (
    "minItems", "maxItems", "minimum", "maximum", "minLength", "maxLength",
    "pattern", "anyOf", "oneOf", "$defs", "$ref", "enum", "additionalProperties",
)
_PARAMETERS = (
    "responseJsonSchema", "responseSchema", "responseMimeType", "maxOutputTokens", "candidateCount",
    "temperature", "topP", "topK", "thinkingConfig", "generationConfig",
)


@dataclass(frozen=True, slots=True)
class ProviderErrorDetails:
    exception_class: str | None
    http_status: int | None
    provider_status: str | None
    category: str
    description: str
    budget: dict[str, int] | None = None

    def _fields(self) -> dict[str, str | int | None | dict[str, int]]:
        fields = {"category": self.category, "exception_class": self.exception_class,
                  "http_status": self.http_status, "provider_status": self.provider_status}
        return fields if self.budget is None else fields | {"budget": self.budget}

    def audit_fields(self, phase: str) -> dict[str, str | int | None | dict[str, int]]:
        return {"phase": phase, **self._fields()}

    def report_fields(self) -> dict[str, str | int | None | dict[str, int]]:
        return {**self._fields(), "description": self.description}


def _mentioned(text: str, name: str) -> bool:
    # Match camelCase and snake_case while returning only static field names.
    return re.search(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", text.replace("_", "")) is not None


def _invalid_request(api_error: APIError | None) -> tuple[str, str]:
    message = api_error.message if api_error is not None else None
    fragments = [message[:4096]] if isinstance(message, str) else []
    payload = api_error.details if api_error is not None else None
    envelope = payload.get("error", payload) if isinstance(payload, dict) else None
    details = envelope.get("details") if isinstance(envelope, dict) else None
    for item in details[:16] if isinstance(details, list) else ():
        if not isinstance(item, dict):
            continue
        if item.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo" and item.get("reason") == "API_KEY_INVALID":
            return "authentication", "Gemini rejected the configured API key."
        if item.get("@type") != "type.googleapis.com/google.rpc.BadRequest":
            continue
        violations = item.get("fieldViolations")
        for violation in violations[:16] if isinstance(violations, list) else ():
            if isinstance(violation, dict):
                fragments.extend(violation[key][:512] for key in ("field", "description")
                                 if isinstance(violation.get(key), str))
    text = "\n".join(fragments).casefold()
    if "api key not valid" in text or "api_key_invalid" in text:
        return "authentication", "Gemini rejected the configured API key."
    if "schema" in text and any(reason in text for reason in (
        "too many states", "too complex", "state space", "state-space", "nesting depth",
    )):
        return "schema_complexity", "Gemini reported a response schema complexity limit."
    field = next((name for name in _PARAMETERS if _mentioned(text, name)), None)
    if field in ("responseSchema", "responseJsonSchema") or "schema" in text:
        keyword = next((name for name in _SCHEMA_KEYWORDS if _mentioned(text, name)), None)
        if keyword is not None:
            return "schema_rejected", f"Gemini rejected the response schema and mentioned {keyword}."
        return "schema_rejected", "Gemini rejected the response schema."
    if field is not None:
        return "parameter_rejected", f"Gemini rejected the request and identified {field}."
    return "request_rejected", "Gemini rejected the request. No allowlisted cause was available."


def describe_provider_error(error: Exception) -> ProviderErrorDetails:
    if isinstance(error, GroqProviderError):
        return ProviderErrorDetails("GroqProviderError", error.http_status, error.provider_status, error.category,
                                    str(error), error.budget)
    # The embedding adapter wraps SDK and transport errors in this exception.
    if type(error) is GoogleGenerativeAIError and isinstance(error.__cause__, Exception):
        error = error.__cause__
    # LangChain wraps Google API errors with an explicit cause.
    api_error = error if isinstance(error, APIError) else error.__cause__
    if not isinstance(api_error, APIError):
        api_error = None
    code = api_error.code if api_error is not None else None
    status = api_error.status if api_error is not None else None
    http_status = code if type(code) is int and 400 <= code <= 599 else None
    provider_status = status if type(status) is str and status in _STATUSES else None
    error_type = type(error)
    category, description = _classify(error, api_error, http_status, provider_status)
    return ProviderErrorDetails(error_type.__name__ if error_type in _EXCEPTION_TYPES else None,
                                http_status, provider_status, category, description)


def _classify(
    error: Exception, api_error: APIError | None, http_status: int | None, provider_status: str | None,
) -> tuple[str, str]:
    if isinstance(error, GoogleContextOverflowError):
        return "context_limit", "Gemini reported an input token limit."
    if isinstance(error, (TimeoutError, TimeoutException, SDKTimeoutException, ModelTimeoutError)) or (
        provider_status == "DEADLINE_EXCEEDED"
    ):
        return "timeout", "The provider call timed out."
    if isinstance(error, (NetworkError, ProtocolError, SDKNetworkError, SDKProtocolError)):
        return "transport", "The provider connection or HTTP protocol failed."
    if isinstance(error, (IndexError, JSONDecodeError)):
        return "invalid_response", "The provider response was missing data or could not be decoded."
    if isinstance(error, ModelAuthenticationError) or http_status == 401 or provider_status == "UNAUTHENTICATED":
        return "authentication", "Gemini rejected authentication."
    if isinstance(error, ModelPermissionDeniedError) or http_status == 403 or provider_status == "PERMISSION_DENIED":
        return "permission_denied", "Gemini denied access to the request."
    if isinstance(error, ModelRateLimitError) or http_status == 429 or provider_status == "RESOURCE_EXHAUSTED":
        return "quota_or_rate_limit", "Gemini reported a quota or rate limit."
    if isinstance(error, ModelNotFoundError) or http_status == 404 or provider_status == "NOT_FOUND":
        return "not_found", "Gemini reported that the requested resource was not found."
    if isinstance(error, ModelInvalidRequestError) or http_status == 400:
        return _invalid_request(api_error)
    if isinstance(error, ValidationError):
        return "sdk_validation", "The SDK could not validate data at the provider boundary."
    if http_status is not None and http_status >= 500:
        return "server_error", "Gemini returned a server error."
    return "unknown", "No allowlisted provider error detail was available."
