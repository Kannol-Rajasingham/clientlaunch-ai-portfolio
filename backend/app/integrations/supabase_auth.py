import asyncio
import base64
import json
import re
from dataclasses import dataclass
from math import isfinite
from time import time
from typing import TypeGuard
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations.supabase import SupabaseConfigurationError, supabase_api_key, supabase_project_origin

AUTH_AUDIENCE = "authenticated"
AUTH_ALGORITHM = "ES256"
MAX_TOKEN_LENGTH = 8192
_MAX_RESPONSE_BYTES = 65536
_COMPACT_TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_TOKEN_ERROR_CODES = {"bad_jwt", "no_authorization", "session_expired", "session_not_found", "user_banned", "user_not_found"}


class InvalidAccessToken(Exception):
    """The submitted credentials cannot establish an authenticated identity."""


class AuthUnavailable(Exception):
    """Authentication could not be performed with the configured provider."""


@dataclass(frozen=True, slots=True)
class AuthenticatedIdentity:
    auth_user_id: UUID


@dataclass(frozen=True, slots=True)
class AuthConfiguration:
    origin: str
    publishable_key: SecretStr
    timeout: float

    @property
    def issuer(self) -> str:
        return f"{self.origin}/auth/v1"


def auth_configuration(settings: Settings) -> AuthConfiguration:
    try:
        origin = supabase_project_origin(settings)
    except SupabaseConfigurationError as error:
        raise AuthUnavailable(str(error)) from None
    try:
        timeout = float(settings.supabase_auth_timeout_seconds)
        publishable_key = supabase_api_key(settings)
    except ValueError:
        raise AuthUnavailable("Check the Supabase Auth configuration.") from None
    if not 0 < timeout <= 10:
        raise AuthUnavailable("Configure a Supabase Auth timeout within the supported range.")
    return AuthConfiguration(origin, SecretStr(publishable_key), timeout)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("Duplicate JSON fields.")
        fields[name] = value
    return fields


def _invalid_constant(_value: str) -> None:
    raise ValueError("Non-finite JSON number.")


def _json_object(raw: bytes | bytearray) -> dict[str, object] | None:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _decode_segment(segment: str) -> bytes:
    raw = base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != segment:
        raise ValueError("Noncanonical JWT encoding.")
    return raw


def _user_uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        subject = UUID(value)
    except ValueError:
        return None
    return subject if subject.int and str(subject) == value.lower() else None


def _numeric_date(value: object) -> TypeGuard[int | float]:
    return (type(value) is int and value >= 0) or (type(value) is float and isfinite(value) and value >= 0)


def _identity(token: str, issuer: str, user: dict[str, object]) -> AuthenticatedIdentity:
    remote_id = _user_uuid(user.get("id"))
    remote_anonymous = user.get("is_anonymous")
    if remote_id is None or type(remote_anonymous) is not bool or not isinstance(user.get("role"), str):
        raise AuthUnavailable("Supabase Auth returned an unusable user response.")
    if remote_anonymous or user["role"] != AUTH_AUDIENCE:
        raise InvalidAccessToken("The verified user is not an authenticated non-anonymous user.")

    # Supabase has already verified this exact compact JWT. This only reads its claims.
    try:
        encoded_header, encoded_claims, encoded_signature = token.split(".")
        header = _json_object(_decode_segment(encoded_header))
        claims = _json_object(_decode_segment(encoded_claims))
        signature_length = len(_decode_segment(encoded_signature))
    except ValueError:
        raise InvalidAccessToken("Malformed access token.") from None
    if (
        header is None or claims is None or header.get("alg") != AUTH_ALGORITHM
        or "crit" in header or "b64" in header or signature_length != 64
        or any(name in header and not isinstance(header[name], str) for name in ("kid", "typ"))
    ):
        raise InvalidAccessToken("Invalid access token format or algorithm.")

    audience = claims.get("aud")
    valid_audience = audience == AUTH_AUDIENCE or (
        isinstance(audience, list) and all(isinstance(item, str) for item in audience) and AUTH_AUDIENCE in audience
    )
    if (claims.get("iss") != issuer or not valid_audience or claims.get("role") != AUTH_AUDIENCE
            or claims.get("is_anonymous") is not False or _user_uuid(claims.get("sub")) != remote_id):
        raise InvalidAccessToken("Invalid access token identity claims.")

    now = time()
    expiration = claims.get("exp")
    not_before = claims.get("nbf", 0)
    if not _numeric_date(expiration) or not _numeric_date(not_before) or expiration <= now or not_before > now:
        raise InvalidAccessToken("Invalid access token validity period.")
    return AuthenticatedIdentity(remote_id)


async def _redact_transport_trace(name: str, fields: dict[str, object]) -> None:
    # HTTPcore reuses start-event fields as call arguments. Only outcome fields are disposable.
    if name.endswith((".complete", ".failed")):
        fields.clear()


async def _response_body(response: httpx.Response) -> dict[str, object] | None:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise AuthUnavailable("Supabase Auth returned an unsupported response.")
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        if len(raw) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise AuthUnavailable("Supabase Auth returned an oversized response.")
        raw.extend(chunk)
    return _json_object(raw)


def _raise_rejection(status: int, headers: httpx.Headers, body: dict[str, object]) -> None:
    gateway_code = headers.get("sb-error-code", "")
    message = body.get("message")
    if (gateway_code.startswith("UNAUTHORIZED_") and "API_KEY" in gateway_code) or message in (
        "Invalid API key", "No API key found in request",
    ):
        raise AuthUnavailable("Supabase rejected the configured API key.")
    code = body.get("error_code", headers.get("x-sb-error-code"))
    if status in (401, 403) or (isinstance(code, str) and code in _TOKEN_ERROR_CODES) or (
        status == 400 and code == "validation_failed"
    ):
        raise InvalidAccessToken("Supabase Auth rejected the access token.")
    raise AuthUnavailable("Supabase Auth returned an unexpected status.")


async def verify_access_token(
    settings: Settings, token: str, *, transport: httpx.AsyncBaseTransport | None = None,
) -> AuthenticatedIdentity:
    if len(token) > MAX_TOKEN_LENGTH or not _COMPACT_TOKEN.fullmatch(token):
        raise InvalidAccessToken("Malformed access token.")
    config = auth_configuration(settings)
    try:
        async with asyncio.timeout(config.timeout), httpx.AsyncClient(
            timeout=config.timeout, verify=True, follow_redirects=False, trust_env=False, transport=transport,
        ) as client, client.stream(
            "GET", f"{config.issuer}/user",
            headers={"apikey": config.publishable_key.get_secret_value(), "Authorization": f"Bearer {token}",
                     "Accept": "application/json", "Accept-Encoding": "identity"},
            extensions={"trace": _redact_transport_trace},
        ) as response:
            status = response.status_code
            if status not in (200, 400, 401, 403, 404):
                raise AuthUnavailable("Supabase Auth returned an unexpected status.")
            body = await _response_body(response)
            if status != 200:
                _raise_rejection(status, response.headers, body or {})
    except (TimeoutError, httpx.RequestError):
        raise AuthUnavailable("The Supabase Auth request failed.") from None
    if body is None:
        raise AuthUnavailable("Supabase Auth returned an unusable user response.")
    return _identity(token, config.issuer, body)
