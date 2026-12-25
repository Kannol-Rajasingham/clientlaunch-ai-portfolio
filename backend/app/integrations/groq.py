"""Single-request Groq chat completions for the app's bounded generation roles."""

import json
from collections.abc import Callable
from time import monotonic, sleep

import httpx
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, SecretStr

MODEL = "openai/gpt-oss-120b"
URL = "https://api.groq.com/openai/v1/chat/completions"
MAX_RESPONSE_BYTES = 128 * 1024
MAX_ERROR_BYTES = 8 * 1024
RATE_WINDOW_SECONDS = 61
MAX_PACING_SECONDS = 2 * RATE_WINDOW_SECONDS
_ROLES = {SystemMessage: "system", HumanMessage: "user"}
_HTTP_CATEGORIES = {
    400: "request_rejected", 401: "authentication", 403: "permission_denied", 404: "not_found",
    408: "timeout", 413: "context_limit", 422: "request_rejected", 429: "quota_or_rate_limit", 504: "timeout",
}
_ERROR_CODES = {"tool_use_failed", "json_validate_failed", "invalid_request_error", "context_length_exceeded"}
_ERROR_PARAMETERS = {"tools", "tool_choice", "parallel_tool_calls", "messages", "response_format",
                     "max_completion_tokens", "reasoning_effort", "include_reasoning", "reasoning_format"}


class GroqProviderError(Exception):
    """Only application-selected categories and numeric HTTP status leave the adapter."""

    def __init__(self, category: str, http_status: int | None = None, provider_status: str | None = None, *,
                 budget: dict[str, int] | None = None) -> None:
        self.category = category
        self.http_status = http_status
        self.provider_status = provider_status
        self.budget = budget
        super().__init__(f"Groq generation failed ({category}).")


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def estimate_prompt_tokens(body: bytes) -> int:
    return (len(body) + 1) // 2 + 256


def _schema(model: type[BaseModel]) -> dict:
    schema = model.model_json_schema()

    def clean(node: dict) -> None:
        node.pop("title", None)
        node.pop("default", None)
        # Keep the wire schema structural. Pydantic still enforces formats, lengths and bounds locally.
        for key in ("format", "pattern", "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems"):
            node.pop(key, None)
        if node.get("type") == "object":
            node["additionalProperties"] = False
            node["required"] = list(node.get("properties", {}))
        for key in ("properties", "$defs"):
            for child in node.get(key, {}).values():
                clean(child)
        if "items" in node:
            clean(node["items"])
        for child in node.get("anyOf", ()):
            clean(child)

    clean(schema)
    return schema


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate key.")
    return value


def _error_status(response: httpx.Response) -> str | None:
    try:
        payload = bytearray()
        for chunk in response.iter_bytes(chunk_size=MAX_ERROR_BYTES):
            if len(payload) + len(chunk) > MAX_ERROR_BYTES:
                return None
            payload.extend(chunk)
        error = json.loads(payload, object_pairs_hook=_unique_keys)["error"]
        code, parameter = error.get("code"), error.get("param")
        known_code = code if isinstance(code, str) and code in _ERROR_CODES else None
        known_parameter = parameter if isinstance(parameter, str) and parameter in _ERROR_PARAMETERS else None
        if known_parameter:
            return f"{known_code}:{known_parameter}" if known_code else f"param:{known_parameter}"
        return known_code
    except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _parse(payload: bytes, cap: int) -> AIMessage:
    try:
        data = json.loads(payload, object_pairs_hook=_unique_keys)
        [choice] = data["choices"]
        message = choice["message"]
        reason = choice["finish_reason"]
        if not isinstance(reason, str) or message.get("role") != "assistant":
            raise ValueError
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError
        calls = message.get("tool_calls")
        if calls is None:
            calls = []
        if not isinstance(calls, list):
            raise ValueError
        refused = bool(message.get("refusal")) or reason == "content_filter"
        metadata = {"finish_reason": "SAFETY" if refused else "INCOMPLETE"}
        if not refused and reason == "stop" and not calls:
            metadata["finish_reason"] = "STOP"
        usage = data.get("usage")
        usage_metadata = None
        if usage is not None:
            input_tokens, output_tokens, total_tokens = (usage[k] for k in (
                "prompt_tokens", "completion_tokens", "total_tokens",
            ))
            if (any(type(n) is not int or n < 0 for n in (input_tokens, output_tokens, total_tokens))
                    or input_tokens + output_tokens != total_tokens or output_tokens > cap):
                raise ValueError
            usage_metadata = {"input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": total_tokens}
        return AIMessage(content="" if refused else content or "", response_metadata=metadata,
                         usage_metadata=usage_metadata)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise GroqProviderError("invalid_response") from None


class GroqGeneration:
    def __init__(self, key: SecretStr, timeout: int, token_budget: int, *,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not key.get_secret_value().strip():
            raise GroqProviderError("configuration")
        self._key = key
        self._timeout = timeout
        self._budget = token_budget
        self._spent = 0
        self._transport = transport
        self._operation_budget = token_budget
        self._check_active: Callable[[], None] | None = None
        self._recent: list[tuple[float, int]] = []
        self._waited = 0.0
        self._provider_window: tuple[float, int] | None = None

    def pace_workflow(self, check_active: Callable[[], None]) -> None:
        """A bounded multi-call role may spend up to two local minute budgets."""
        self._operation_budget = 2 * self._budget
        self._check_active = check_active

    def _wait_for_capacity(self, reserve: int) -> None:
        if self._check_active is None:
            return
        while True:
            now = monotonic()
            self._recent = [(sent, used) for sent, used in self._recent if sent + RATE_WINDOW_SECONDS > now]
            total = sum(used for _, used in self._recent)
            wait = 0.0
            for sent, used in self._recent:
                if total + reserve <= self._budget:
                    break
                wait = sent + RATE_WINDOW_SECONDS - now
                total -= used
            if self._provider_window is not None:
                expires, remaining = self._provider_window
                if remaining < reserve:
                    wait = max(wait, expires - now)
            if wait <= 0:
                return
            if self._waited + wait > MAX_PACING_SECONDS:
                raise GroqProviderError("local_pacing_limit")
            # Recheck the durable claim and bearer after waiting, before reserving an outbound request.
            sleep(wait)
            self._waited += wait
            self._check_active()

    def bind(self, model: type[BaseModel], *, cap: int) -> RunnableLambda:
        options = {"response_format": {"type": "json_schema", "json_schema": {
            "name": model.__name__, "strict": True, "schema": _schema(model),
        }}}
        return RunnableLambda(lambda messages: self._invoke(messages, options, cap))

    def _invoke(self, messages: list[SystemMessage | HumanMessage], options: dict, cap: int) -> AIMessage:
        # Groq's structured phases receive validated tool data as user data, with no tool transcript or tool definitions.
        try:
            wire = [{"role": _ROLES[type(message)], "content": message.content} for message in messages]
            body = compact_json({
                "model": MODEL, "messages": wire, "max_completion_tokens": cap,
                "reasoning_effort": "low", "include_reasoning": False, "stream": False, **options,
            }).encode()
        except (KeyError, TypeError, UnicodeError, ValueError):
            raise GroqProviderError("invalid_request") from None

        # Approximation for compact JSON/English, including schema bytes and chat framing headroom.
        # Actual Groq usage (including reasoning) replaces the estimate after each successful call.
        estimated_prompt = estimate_prompt_tokens(body)
        reserved = estimated_prompt + cap
        budget = {"estimated_prompt_tokens": estimated_prompt, "completion_cap": cap, "operation_spent": self._spent,
                  "minute_budget": self._budget, "operation_budget": self._operation_budget}
        if reserved > self._budget:
            raise GroqProviderError("context_limit", budget=budget)
        if self._spent + reserved > self._operation_budget:
            raise GroqProviderError("local_budget", budget=budget)
        self._wait_for_capacity(reserved)
        self._spent += reserved
        sent = monotonic()
        headers = {"Authorization": f"Bearer {self._key.get_secret_value().strip()}", "Content-Type": "application/json"}
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=False, trust_env=False,
                              transport=self._transport) as client:
                with client.stream("POST", URL, content=body, headers=headers) as response:
                    status = response.status_code
                    if status != 200:
                        category = _HTTP_CATEGORIES.get(status, "server_error" if status >= 500 else "request_rejected")
                        detail = _error_status(response) if status in (400, 422) else None
                        raise GroqProviderError(category, status if 400 <= status <= 599 else None, detail)
                    remaining = response.headers.get("x-ratelimit-remaining-tokens", "")
                    if self._check_active is not None and remaining.isascii() and remaining.isdecimal() and len(remaining) <= 9:
                        self._provider_window = (sent + RATE_WINDOW_SECONDS, int(remaining))
                    payload = bytearray()
                    for chunk in response.iter_bytes(chunk_size=16 * 1024):
                        if len(payload) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise GroqProviderError("invalid_response")
                        payload.extend(chunk)
        except httpx.TimeoutException:
            raise GroqProviderError("timeout") from None
        except (httpx.RequestError, UnicodeError, ValueError):
            raise GroqProviderError("transport") from None
        reply = _parse(bytes(payload), cap)
        used = reserved
        if reply.usage_metadata is not None:
            used = reply.usage_metadata["total_tokens"]
            self._spent += used - reserved
        if self._check_active is not None:
            self._recent.append((sent, used))
        return reply
