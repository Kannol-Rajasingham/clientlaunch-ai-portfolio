import asyncio
import base64
import json
import ssl
import traceback
from typing import Annotated
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpcore
import httpx
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from app.api import authentication
from app.core.config import Settings
from app.integrations import supabase_auth as auth
from app.main import create_app

ORIGIN = "https://abcdefghijklmnopqrst.supabase.co"
USER_ID = UUID("11611cb8-b0c0-468b-9cad-fcea855a5dd8")
OTHER_USER_ID = UUID("c6fd55bb-2b80-4ed5-b482-cc544ed3d4a6")
PUBLISHABLE = "sb_publishable_synthetic-auth-test"
SECRET = "sb_secret_synthetic-operator-only"
NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    send = httpx.AsyncHTTPTransport.handle_async_request

    async def unexpected_network(*_args, **_kwargs):
        pytest.fail("Real network requests are forbidden in authentication tests")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected_network)
    monkeypatch.setattr(auth, "time", lambda: NOW)
    return send


@pytest.fixture
def settings():
    return Settings(
        _env_file=None, supabase_url=f"{ORIGIN}/", supabase_publishable_key=PUBLISHABLE, supabase_secret_key=SECRET,
    )


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def token_for(user_id=USER_ID, *, algorithm="ES256", **overrides):
    claims = {
        "iss": f"{ORIGIN}/auth/v1", "aud": "authenticated", "exp": NOW + 100,
        "sub": str(user_id), "role": "authenticated", "is_anonymous": False, **overrides,
    }
    return ".".join([encode(json.dumps({"alg": algorithm}).encode()), encode(json.dumps(claims).encode()), encode(b"S" * 64)])


def verified_user(user_id=USER_ID, **overrides):
    return {"id": str(user_id), "is_anonymous": False, "role": "authenticated", **overrides}


def protected_app(settings, handler, monkeypatch):
    transport = httpx.MockTransport(handler)

    async def verify(settings, token):
        return await auth.verify_access_token(settings, token, transport=transport)

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    app = create_app(settings)

    @app.get("/_test/protected")
    async def protected(identity: Annotated[auth.AuthenticatedIdentity, Depends(authentication.require_authenticated_identity)]):
        return identity

    return app


@pytest.mark.parametrize("headers", [
    [], [("Authorization", "")], [("Authorization", "Bearer")], [("Authorization", "Bearer ")],
    [("Authorization", "Basic aGVsbG8=")], [("Authorization", "Bearer a.b")],
    [("Authorization", "Bearer a.b.c extra")], [("Authorization", "Bearer\ta.b.c")],
    [("Authorization", "Bearer a.b.c"), ("Authorization", "Bearer d.e.f")],
    [("Authorization", "Bearer a.b.c, Bearer d.e.f")], [("Authorization", "Bearer " + "a" * 8193)],
])
def test_bad_authorization_headers_return_401_without_remote_request(settings, monkeypatch, headers):
    handler = Mock(side_effect=AssertionError("Unexpected provider call"))
    with TestClient(protected_app(settings, handler, monkeypatch)) as client:
        response = client.get("/_test/protected", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {"detail": "Invalid or missing bearer credentials."}
    handler.assert_not_called()


@pytest.mark.parametrize("audience", ["authenticated", ["authenticated", "additional"]])
def test_authenticates_exact_bearer_and_returns_only_identity(settings, monkeypatch, audience):
    token = token_for(aud=audience, nbf=NOW, user_metadata={"role": "admin", "organization_id": "untrusted"})

    def respond(request):
        assert request.method == "GET"
        assert str(request.url) == f"{ORIGIN}/auth/v1/user"
        assert request.headers["authorization"] == f"Bearer {token}"
        assert request.headers["apikey"] == PUBLISHABLE
        assert request.headers["accept-encoding"] == "identity"
        assert request.extensions["timeout"] == {name: 5.0 for name in ("connect", "read", "write", "pool")}
        assert SECRET not in request.headers.values()
        return httpx.Response(200, json=verified_user(email="synthetic@example.test", user_metadata={"role": "admin"}))

    with TestClient(protected_app(settings, respond, monkeypatch)) as client:
        response = client.get("/_test/protected", headers={"Authorization": f"bEaReR {token}"})
    assert response.status_code == 200
    assert response.json() == {"auth_user_id": str(USER_ID)}


@pytest.mark.parametrize("override", [
    {"algorithm": "HS256"}, {"algorithm": "none"}, {"algorithm": 256},
    {"iss": f"{ORIGIN}.example.test/auth/v1"}, {"iss": None},
    {"aud": "other"}, {"aud": []}, {"aud": ["authenticated", False]},
    {"exp": NOW}, {"exp": NOW - 1}, {"exp": str(NOW + 100)}, {"exp": True}, {"exp": None},
    {"exp": float("inf")}, {"nbf": NOW + 1}, {"nbf": True}, {"nbf": None}, {"nbf": -1},
    {"sub": str(OTHER_USER_ID)}, {"sub": str(UUID(int=0))}, {"sub": "invalid"}, {"sub": 1},
    {"role": "service_role"}, {"is_anonymous": True}, {"is_anonymous": "false"},
])
def test_remotely_accepted_token_with_invalid_local_claims_is_rejected(settings, override):
    handler = Mock(return_value=httpx.Response(200, json=verified_user()))
    with pytest.raises(auth.InvalidAccessToken):
        asyncio.run(auth.verify_access_token(settings, token_for(**override), transport=httpx.MockTransport(handler)))
    handler.assert_called_once()


@pytest.mark.parametrize("part,value", [
    (0, b"not JSON"), (0, b"[]"), (0, b'{"alg":"HS256","alg":"ES256"}'),
    (0, b'{"alg":"ES256","crit":["test"]}'), (0, b'{"alg":"ES256","kid":1}'),
    (0, b'{"alg":"ES256","typ":false}'), (1, b"null"), (1, b"\xff"),
    (1, b"[" * 1300 + b"]" * 1300), (2, b"short signature"),
])
def test_malformed_compact_token_parts_cannot_be_trusted(settings, part, value):
    parts = token_for().split(".")
    parts[part] = encode(value)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=verified_user()))
    with pytest.raises(auth.InvalidAccessToken):
        asyncio.run(auth.verify_access_token(settings, ".".join(parts), transport=transport))


@pytest.mark.parametrize("user,expected", [
    (verified_user(is_anonymous=True), 401), (verified_user(role="anon"), 401),
    (verified_user(OTHER_USER_ID), 401), (verified_user(id=3), 503),
    (verified_user(is_anonymous=0), 503), ({"id": str(USER_ID)}, 503), ([], 503),
])
def test_provider_identity_must_be_consistent(settings, monkeypatch, user, expected):
    with TestClient(protected_app(settings, lambda _: httpx.Response(200, json=user), monkeypatch)) as client:
        response = client.get("/_test/protected", headers={"Authorization": f"Bearer {token_for()}"})
    assert response.status_code == expected
    assert response.headers.get("www-authenticate") == ("Bearer" if expected == 401 else None)


@pytest.mark.parametrize("status,body,headers,expected", [
    (403, b'{"error_code":"bad_jwt"}', {}, 401),
    (401, b'{"error_code":"session_expired"}', {}, 401),
    (400, b'{"error_code":"validation_failed"}', {}, 401),
    (404, b'{"error_code":"user_not_found"}', {}, 401),
    (401, b'{"message":"Invalid API key"}', {}, 503),
    (401, b"", {"sb-error-code": "UNAUTHORIZED_MISSING_API_KEY"}, 503),
    (404, b"missing route", {}, 503), (429, b"slow down", {}, 503), (502, b"upstream failure", {}, 503),
    (302, b"redirect", {"Location": "https://untrusted.example.test"}, 503),
    (200, b"not JSON", {}, 503), (200, b"x" * 65537, {}, 503),
    (200, b'{}', {"Content-Encoding": "gzip"}, 503),
])
def test_provider_status_and_invalid_responses_are_sanitized(settings, monkeypatch, status, body, headers, expected):
    # Use a raw stream so an invalid Content-Encoding reaches the verifier before decoding.
    handler = Mock(return_value=httpx.Response(status, stream=httpx.ByteStream(body), headers=headers))
    with TestClient(protected_app(settings, handler, monkeypatch)) as client:
        response = client.get("/_test/protected", headers={"Authorization": f"Bearer {token_for()}"})
    assert response.status_code == expected
    assert response.headers.get("www-authenticate") == ("Bearer" if expected == 401 else None)
    assert response.json() == {"detail": (
        "Invalid or missing bearer credentials." if expected == 401 else "Authentication service unavailable."
    )}
    handler.assert_called_once()


@pytest.mark.parametrize("invalid", [
    {"supabase_url": None}, {"supabase_url": "http://demo.supabase.co"},
    {"supabase_url": f"{ORIGIN}/auth/v1"}, {"supabase_url": f"{ORIGIN}?key=secret"},
    {"supabase_url": "https://demo.supabase.co@untrusted.example.test"},
    {"supabase_url": "https://demo.supabase.co.untrusted.example.test"},
    {"supabase_url": f"{ORIGIN}:443"},
    {"supabase_publishable_key": None}, {"supabase_publishable_key": SECRET},
    {"supabase_publishable_key": "sb_publishable_bad\nX-Other"},
    {"supabase_auth_timeout_seconds": "nan"}, {"supabase_auth_timeout_seconds": "unusable"},
    {"supabase_auth_timeout_seconds": 0}, {"supabase_auth_timeout_seconds": 11},
])
def test_bad_provider_configuration_returns_503_and_health_remains_public(settings, invalid, monkeypatch):
    settings = Settings(_env_file=None, **{
        "supabase_url": settings.supabase_url, "supabase_publishable_key": PUBLISHABLE,
        "supabase_secret_key": SECRET, **invalid,
    })
    handler = Mock(side_effect=AssertionError("Unexpected provider call"))
    with TestClient(protected_app(settings, handler, monkeypatch)) as client:
        assert client.get("/api/v1/health").status_code == 200
        response = client.get("/_test/protected", headers={"Authorization": f"Bearer {token_for()}"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Authentication service unavailable."}
    handler.assert_not_called()


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
def test_transport_errors_and_debug_trace_hide_credentials(settings, monkeypatch, caplog, error):
    token = token_for()

    async def fail(request):
        trace_fields = {"request_headers": request.headers.raw, "raw_error": f"{token} {PUBLISHABLE} {SECRET}"}
        await request.extensions["trace"]("http11.receive_response_headers.failed", trace_fields)
        assert trace_fields == {}
        raise error(f"{token} {PUBLISHABLE} {SECRET}", request=request)

    with caplog.at_level("DEBUG"), pytest.raises(auth.AuthUnavailable) as failure:
        asyncio.run(auth.verify_access_token(settings, token, transport=httpx.MockTransport(fail)))
    with TestClient(protected_app(settings, fail, monkeypatch)) as client:
        response = client.get("/_test/protected", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 503
    visible = "".join(traceback.format_exception(failure.value)) + response.text + caplog.text + repr(settings)
    assert all(value not in visible for value in (token, PUBLISHABLE, SECRET))


def test_debug_trace_preserves_real_transport_arguments_and_redacts_responses(settings, offline, monkeypatch, caplog):
    token = token_for()
    payload = json.dumps(verified_user()).encode()
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(payload)}\r\nX-Synthetic-Echo: {token} {PUBLISHABLE} {SECRET}\r\n\r\n".encode()
        + payload
    )
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    # Keep HTTPX and HTTPcore's normal request handling while replacing all socket I/O.
    backend = httpcore.AsyncMockBackend([])
    stream = httpcore.AsyncMockStream([response])
    connect = AsyncMock(return_value=stream)
    start_tls = AsyncMock(wraps=stream.start_tls)
    write = AsyncMock(wraps=stream.write)
    monkeypatch.setattr(backend, "connect_tcp", connect)
    monkeypatch.setattr(stream, "start_tls", start_tls)
    monkeypatch.setattr(stream, "write", write)
    transport._pool._network_backend = backend
    monkeypatch.setattr(transport, "handle_async_request", offline.__get__(transport))

    with caplog.at_level("DEBUG"):
        result = asyncio.run(auth.verify_access_token(settings, token, transport=transport))
    assert result.auth_user_id == USER_ID
    host = ORIGIN.removeprefix("https://")
    connect.assert_awaited_once_with(host=host, port=443, local_address=None, timeout=5.0, socket_options=None)
    start_tls.assert_awaited_once()
    tls_args = start_tls.await_args.kwargs
    assert tls_args["server_hostname"] == host and tls_args["timeout"] == 5.0
    assert tls_args["ssl_context"].check_hostname and tls_args["ssl_context"].verify_mode == ssl.CERT_REQUIRED
    request_line, *headers = b"".join(call.args[0] for call in write.await_args_list).split(b"\r\n")
    assert request_line == b"GET /auth/v1/user HTTP/1.1"
    assert {
        b"host": [host.encode()], b"authorization": [f"Bearer {token}".encode()], b"apikey": [PUBLISHABLE.encode()],
    } == {
        name: [header.split(b": ", 1)[1] for header in headers if header.partition(b":")[0].lower() == name]
        for name in (b"host", b"authorization", b"apikey")
    }
    assert all(event in caplog.text for event in (
        "connect_tcp.started", "start_tls.complete", "send_request_headers.complete", "receive_response_headers.complete",
    ))
    assert all(value not in caplog.text for value in (token, PUBLISHABLE, SECRET))


def test_total_timeout_bounds_slow_provider_even_without_transport_timeout(settings):
    async def stall(_request):
        await asyncio.Event().wait()

    settings.supabase_auth_timeout_seconds = 0.01
    with pytest.raises(auth.AuthUnavailable):
        asyncio.run(auth.verify_access_token(settings, token_for(), transport=httpx.MockTransport(stall)))


def test_concurrent_requests_keep_each_bearer_identity_separate(settings, monkeypatch):
    tokens = {token_for(user_id): user_id for user_id in (USER_ID, OTHER_USER_ID)}

    async def exercise():
        ready = asyncio.Event()
        active = 0

        async def respond(request):
            nonlocal active
            active += 1
            if active == len(tokens):
                ready.set()
            await ready.wait()
            identity = tokens[request.headers["authorization"].removeprefix("Bearer ")]
            return httpx.Response(200, json=verified_user(identity))

        app = protected_app(settings, respond, monkeypatch)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await asyncio.gather(*(
                client.get("/_test/protected", headers={"Authorization": f"Bearer {token}"}) for token in tokens
            ))

    results = asyncio.run(exercise())
    assert [response.status_code for response in results] == [200, 200]
    assert [response.json() for response in results] == [{"auth_user_id": str(user)} for user in tokens.values()]


def test_production_app_requires_authentication_for_manager_profile(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/auth/me").status_code == 401
