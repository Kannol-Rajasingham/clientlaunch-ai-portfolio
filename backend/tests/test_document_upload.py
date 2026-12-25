import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from tempfile import SpooledTemporaryFile
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette import formparsers

from app import document_processing
from app.api import authentication, authorization, documents
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.document_records import DocumentError, DocumentSummary, VersionSummary
from app.integrations.document_storage import StorageError, StorageFailure
from app.integrations.supabase_auth import AuthenticatedIdentity, AuthUnavailable, InvalidAccessToken
from app.main import create_app
from app.pdf_parser import MAX_INPUT_BYTES, PdfErrorCode, PdfParseError
from backend.tests.test_pdf_parser import image_only_pdf, synthetic_pdf

PATH = "/api/v1/documents"
ORIGIN = "https://clientlaunch-web.example.test"
NOW = datetime(2026, 12, 3, tzinfo=UTC)


class MemoryRecords:
    def __init__(self):
        self.versions = {}
        self.documents = {}
        self.claims = {}
        self.fail_link = False
        self.lose_claim = False

    def bind(self, _database, manager):
        self.manager = manager
        return self

    def lookup(self, upload):
        key = upload.object
        if upload.title is None:
            self.detail(key.document_id, 1, 0)
        row = self.versions.get(key)
        if row is not None and row[0] != upload:
            raise DocumentError(409, "idempotency_conflict")
        return None if row is None else row[1]

    def link(self, upload):
        if self.fail_link:
            raise DocumentError(503, "database_unavailable")
        key = upload.object
        if key.document_id not in self.documents:
            self.documents[key.document_id] = (key.organization_id, DocumentSummary(
                id=key.document_id, kind="sow", title=upload.title, created_at=NOW,
            ))
        version = VersionSummary(
            id=key.version_id, version_no=1 + sum(k.document_id == key.document_id for k in self.versions),
            byte_size=upload.byte_size, page_count=None, status="uploaded",
            error_code=None, created_at=NOW, updated_at=NOW,
        )
        self.versions[key] = (upload, version)
        return version, True

    def claim(self, key, token):
        upload, version = self.versions[key]
        if version.status != "uploaded":
            return version, False
        self.claims[key] = token
        version = version.model_copy(update={"status": "processing"})
        self.versions[key] = upload, version
        return version, True

    def finalize(self, key, token, pages, error):
        return self._finish_claim(key, token, {
            "status": "failed" if error else "parsed", "page_count": pages,
            "error_code": error.value if error else None,
        })

    def release_claim(self, key, token):
        self._finish_claim(key, token, {"status": "uploaded"})

    def _finish_claim(self, key, token, updates):
        upload, version = self.versions[key]
        if self.lose_claim or self.claims.get(key) != token or version.status != "processing":
            raise DocumentError(409, "processing_claim_lost")
        del self.claims[key]
        version = version.model_copy(update=updates)
        self.versions[key] = upload, version
        return version

    def list_documents(self, limit, offset):
        own = [doc for org, doc in self.documents.values() if org == self.manager.organization_id]
        return sorted(own, key=lambda doc: doc.id)[offset:offset + limit]

    def detail(self, document, limit, offset):
        row = self.documents.get(document)
        if row is None or row[0] != self.manager.organization_id:
            raise DocumentError(404, "document_not_found")
        versions = [version for k, (_, version) in self.versions.items() if k.document_id == document]
        return row[1], list(reversed(versions))[offset:offset + limit]


@pytest.fixture
def api(monkeypatch):
    first = ManagerContext(uuid4(), uuid4(), uuid4(), "First Manager", "manager", "First")
    second = ManagerContext(uuid4(), uuid4(), uuid4(), "Second Manager", "manager", "Second")
    unlinked, inactive = AuthenticatedIdentity(uuid4()), AuthenticatedIdentity(uuid4())
    identities = {
        "first": AuthenticatedIdentity(first.auth_user_id), "second": AuthenticatedIdentity(second.auth_user_id),
        "unlinked": unlinked, "inactive": inactive,
    }

    async def verify(_settings, token):
        if token not in identities:
            raise InvalidAccessToken("Injected diagnostic text")
        return identities[token]

    handle = MagicMock()
    factory = Mock(return_value=handle)
    monkeypatch.setattr(authorization.RuntimeDatabase, "session_factory", lambda self: factory)
    managers = {first.auth_user_id: first, second.auth_user_id: second}
    monkeypatch.setattr(authorization, "resolve_manager_context", lambda _session, identity: managers.get(identity.auth_user_id))
    monkeypatch.setattr(authentication, "verify_access_token", verify)
    records = MemoryRecords()
    monkeypatch.setattr(documents, "DocumentRecords", records.bind)
    objects = {}

    async def store(identity, data):
        assert identity not in objects
        objects[identity] = data

    storage = Mock(upload=AsyncMock(side_effect=store), download=AsyncMock(side_effect=lambda key: objects.get(key)))

    @asynccontextmanager
    async def opened(_settings):
        yield storage

    monkeypatch.setattr(document_processing, "open_document_storage", opened)
    settings = Settings(_env_file=None, cors_allowed_origins=(ORIGIN,))
    with TestClient(create_app(settings)) as client:
        yield client, first, second, records, storage, objects


def headers(key=None, *, token="first"):
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": str(key or uuid4()), "Origin": ORIGIN}


def upload(client, pdf, *, request_headers=None, path=PATH, data=None, params=None):
    if data is None:
        data = {"title": "Synthetic scope"} if path == PATH else {}
    return client.post(path, files={"file": ("../../untrusted-filename.pdf", pdf, "application/octet-stream")},
                       data=data, headers=request_headers or headers(), params=params)


def test_upload_and_append_return_scoped_metadata_and_keep_original_bytes(api):
    client, manager, _, records, storage, objects = api
    pdf = synthetic_pdf("Private synthetic text", "Another page")
    request_headers = headers()
    response = upload(client, pdf, request_headers=request_headers)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["access-control-allow-origin"] == ORIGIN
    result = response.json()
    version = result["version"]
    assert version.keys() == {
        "id", "version_no", "byte_size", "page_count", "status", "error_code", "created_at", "updated_at",
    }
    assert (version["status"], version["version_no"], version["page_count"], version["byte_size"]) == (
        "parsed", 1, 2, len(pdf),
    )
    [key] = objects
    assert key.key == f"{manager.organization_id}/{result['document_id']}/{version['id']}.pdf"
    assert objects[key] == pdf and records.versions[key][0].sha256 == sha256(pdf).hexdigest()
    assert "Private synthetic text" not in response.text and "untrusted-filename" not in response.text

    replay = upload(client, pdf, request_headers=request_headers)
    assert replay.status_code == 200 and replay.json() == result
    assert storage.upload.call_count == 1
    assert upload(client, synthetic_pdf("Different content"), request_headers=request_headers).status_code == 409
    assert upload(client, pdf, request_headers=request_headers, data={"title": "Changed title"}).status_code == 409
    detail = f"{PATH}/{result['document_id']}"
    appended = upload(client, synthetic_pdf("Revised scope"), path=f"{detail}/versions")
    assert appended.status_code == 201 and appended.json()["version"]["version_no"] == 2
    assert appended.json()["version"]["id"] != version["id"]
    assert client.get(PATH, headers=request_headers).json()["items"][0]["id"] == result["document_id"]
    assert client.get(detail, params={"limit": 1, "offset": 1}, headers=request_headers).json()["versions"] == [version]
    assert objects[key] == pdf


@pytest.mark.parametrize(("token", "status"), [(None, 401), ("invalid", 401), ("unlinked", 403), ("inactive", 403)])
def test_denies_auth_before_body_and_storage(api, monkeypatch, token, status):
    client, _, _, _, storage, _ = api
    form = AsyncMock(side_effect=AssertionError("Unexpected upload body parse"))
    monkeypatch.setattr(documents, "_form", form)
    response = upload(client, b"%PDF-secret", request_headers=headers(token=token) if token else {"Origin": ORIGIN})
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert "Injected diagnostic text" not in response.text
    form.assert_not_called()
    storage.download.assert_not_called()
    storage.upload.assert_not_called()


@pytest.mark.parametrize(("boundary", "outcome", "status", "verify_count"), [
    ("multipart", "rejected", 401, 2),
    ("multipart", "unavailable", 503, 2),
    ("multipart", "other_subject", 401, 2),
    ("storage_read", "rejected", 401, 3),
    ("storage_write", "rejected", 401, 4),
    ("storage_write", "unavailable", 503, 4),
    ("parsed", "rejected", 401, 5),
    ("parser_busy", "rejected", 401, 5),
    ("parser_busy", "unavailable", 503, 5),
])
def test_upload_fails_closed_on_fresh_bearer_verification(api, monkeypatch, boundary, outcome, status, verify_count):
    client, first, second, records, storage, objects = api
    events = []
    form = documents._form
    download = storage.download.side_effect
    store = storage.upload.side_effect

    async def receive(*args, **kwargs):
        result = await form(*args, **kwargs)
        events.append("multipart")
        return result

    def read_object(key):
        events.append("storage_read")
        return download(key)

    async def write_object(key, pdf):
        await store(key, pdf)
        events.append("storage_write")

    def parse(pdf):
        assert pdf == b"%PDF-synthetic"
        if boundary == "parser_busy":
            events.append("parser_busy")
            raise PdfParseError(PdfErrorCode.PARSER_BUSY)
        events.append("parsed")
        return Mock(page_count=1)

    async def verify(_settings, token):
        assert token == "synthetic-original-bearer"
        if boundary in events:
            if outcome == "rejected":
                raise InvalidAccessToken(token)
            if outcome == "unavailable":
                raise AuthUnavailable(token)
            return AuthenticatedIdentity(second.auth_user_id)
        return AuthenticatedIdentity(first.auth_user_id)

    verifier = AsyncMock(side_effect=verify)
    monkeypatch.setattr(documents, "_form", receive)
    monkeypatch.setattr(authentication, "verify_access_token", verifier)
    monkeypatch.setattr(document_processing, "parse_pdf", parse)
    storage.download.side_effect = read_object
    storage.upload.side_effect = write_object
    lookup = Mock(wraps=records.lookup)
    monkeypatch.setattr(records, "lookup", lookup)

    response = upload(client, b"%PDF-synthetic", request_headers=headers(token="synthetic-original-bearer"))
    assert response.status_code == status and response.headers["cache-control"] == "no-store"
    assert "synthetic-original-bearer" not in response.text
    assert verifier.await_count == verify_count
    assert "retry-after" not in response.headers
    if status == 401:
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.json() == {"detail": "Invalid or missing bearer credentials."}
    else:
        assert response.json() == {"detail": "Authentication service unavailable."}
    assert events[-1] == boundary
    if boundary == "multipart":
        lookup.assert_not_called()
        storage.download.assert_not_called()
    assert storage.upload.await_count == len(objects) == int(boundary not in {"multipart", "storage_read"})
    if boundary in {"parsed", "parser_busy"}:
        [key] = objects
        version = records.versions[key][1]
        assert (version.status, version.page_count, version.error_code) == ("processing", None, None)
        assert records.claims[key]
    else:
        assert not records.documents and not records.versions and not records.claims


def test_cross_org_and_spoofed_form(api):
    client, first, second, _, storage, _ = api
    pdf = synthetic_pdf("One scope")
    spoofed = upload(client, pdf, data={"title": "Spoof", "organization_id": str(second.organization_id)})
    assert spoofed.status_code == 400
    created = upload(client, pdf, request_headers={**headers(), "X-Organization-ID": str(second.organization_id)})
    assert created.status_code == 201
    assert storage.upload.call_args.args[0].organization_id == first.organization_id
    foreign = f"{PATH}/{created.json()['document_id']}"
    missing = client.get(f"{PATH}/{uuid4()}", headers=headers(token="second"))
    assert client.get(foreign, headers=headers(token="second")).json() == missing.json()
    assert upload(client, pdf, path=f"{foreign}/versions", request_headers=headers(token="second")).status_code == 404
    assert client.get(PATH, headers=headers(token="second")).json()["items"] == []
    assert storage.upload.call_count == 1


@pytest.mark.parametrize("kind", ["length", "stream", "file", "incomplete", "two-files", "extra-part"])
def test_upload_bounds_and_cleanup(api, monkeypatch, kind):
    client, _, _, _, storage, _ = api
    handles = []

    def file_handle(**kwargs):
        handle = SpooledTemporaryFile(**kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", file_handle)
    if kind in {"length", "stream", "incomplete"}:
        prefix = (b'--demo\r\nContent-Disposition: form-data; name="file"; filename="ref.pdf"\r\n\r\n%PDF-')
        request_headers = {**headers(), "Content-Type": "multipart/form-data; boundary=demo"}
        if kind == "length":
            request_headers["Content-Length"] = str(documents.MAX_MULTIPART_BYTES + 1)
            body = prefix
        elif kind == "stream":
            # Omit Content-Length and deliver a body larger than the total cap across ASGI messages.
            async def stream():
                yield prefix
                yield b"x" * documents.MAX_MULTIPART_BYTES
            response = _stream_request(client.app, request_headers, stream())
            assert response.status_code == 413 and handles and all(handle.closed for handle in handles)
            storage.upload.assert_not_called()
            return
        else:
            body = prefix + b"unfinished"
        response = client.post(PATH, headers=request_headers, content=body)
    elif kind == "two-files":
        response = client.post(PATH, headers=headers(), data={"title": "Strict fields"}, files=[
            ("file", ("a.pdf", b"%PDF-a")), ("file", ("b.pdf", b"%PDF-b")),
        ])
    elif kind == "extra-part":
        response = upload(client, b"%PDF-a", data={"title": "Single field", "processing_token": str(uuid4())})
    else:
        response = upload(client, b"%PDF-" + b"x" * MAX_INPUT_BYTES)
    assert response.status_code == (413 if kind in {"length", "file"} else 400), response.text
    assert all(handle.closed for handle in handles)
    storage.upload.assert_not_called()


def _stream_request(app, request_headers, body):
    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test") as client:
            return await client.post(PATH, headers=request_headers, content=body)
    return asyncio.run(request())


def test_upload_body_timeout_closes_open_handles(api, monkeypatch):
    client, _, _, _, storage, _ = api
    handles = []

    def file_handle(**kwargs):
        handle = SpooledTemporaryFile(**kwargs)
        handles.append(handle)
        return handle

    async def body():
        yield b'--demo\r\nContent-Disposition: form-data; name="file"; filename="ref.pdf"\r\n\r\n%PDF-'
        await asyncio.sleep(1)

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", file_handle)
    monkeypatch.setattr(documents, "UPLOAD_BODY_TIMEOUT", 0.05)
    response = _stream_request(client.app, {**headers(), "Content-Type": "multipart/form-data; boundary=demo"}, body())
    assert response.status_code == 408 and response.json()["detail"]["code"] == "upload_body_timeout"
    assert handles and all(handle.closed for handle in handles)
    storage.upload.assert_not_called()


def test_openapi_upload_contract_describes_multipart_and_response_shapes(api):
    client, *_ = api
    paths = client.get("/openapi.json").json()["paths"]
    for path, fields in [(PATH, {"title", "file"}), (f"{PATH}/{{document_id}}/versions", {"file"})]:
        operation = paths[path]["post"]
        form = operation["requestBody"]["content"]["multipart/form-data"]["schema"]
        assert set(form["required"]) == fields
        assert form["properties"]["file"]["format"] == "binary"
        assert any(param["name"] == "Idempotency-Key" and param["required"] for param in operation["parameters"])
        assert operation["responses"]["201"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/UploadResult"
        }
        assert {"200", "201", "202", "409", "413", "422", "503"}.issubset(operation["responses"])


def test_storage_rejection_is_sanitized_and_does_not_create_records(api):
    client, _, _, records, storage, _ = api
    storage.upload.side_effect = StorageError(StorageFailure.REJECTED)
    response = upload(client, synthetic_pdf("Scope"))
    assert response.status_code == 503 and response.json() == {"detail": {"code": "storage_rejected"}}
    assert not records.versions and storage.download.call_count == 1


@pytest.mark.parametrize("outcome", ["committed", "missing", "mismatch", "duplicate"])
def test_uncertain_upload_is_reconciled_once_without_overwrite(api, outcome):
    client, _, _, records, storage, objects = api
    pdf = synthetic_pdf("Exact bytes")

    async def uncertain(identity, data):
        if outcome in {"committed", "duplicate"}:
            objects[identity] = data
        if outcome == "mismatch":
            objects[identity] = b"x" * len(data)
        raise StorageError(StorageFailure.EXISTS if outcome == "duplicate" else StorageFailure.UNCONFIRMED)

    storage.upload.side_effect = uncertain
    response = upload(client, pdf)
    expected = {"committed": 201, "missing": 503, "mismatch": 409, "duplicate": 201}
    assert response.status_code == expected[outcome], response.text
    assert bool(records.versions) == (outcome in {"committed", "duplicate"})
    assert storage.upload.call_count == 1 and storage.download.call_count == 2


def test_database_failure_after_upload_is_recovered_without_another_storage_write(api):
    client, _, _, records, storage, objects = api
    pdf, request_headers = synthetic_pdf("Retry this document"), headers()
    records.fail_link = True
    response = upload(client, pdf, request_headers=request_headers)
    assert response.status_code == 503 and response.json()["detail"]["code"] == "document_link_unconfirmed"
    assert not records.versions and len(objects) == 1
    records.fail_link = False
    absent = upload(client, pdf, params={"reconcile_only": True})
    assert absent.status_code == 503 and absent.json()["detail"]["code"] == "storage_unconfirmed"
    recovered = upload(client, pdf, request_headers=request_headers, params={"reconcile_only": True})
    assert recovered.status_code == 201
    assert recovered.json()["version"]["id"] == str(next(iter(objects)).version_id)
    assert storage.upload.call_count == 1


@pytest.mark.parametrize(("pdf", "code", "status"), [
    (b"Non-PDF", "not_pdf", 422),
    (b"%PDF-InvalidSensitiveBytes", "unreadable_pdf", 422),
    (synthetic_pdf("Encrypted", encrypted=True), "encrypted_pdf", 422),
    (image_only_pdf(), "no_usable_text", 422),
    (synthetic_pdf("Timeout fixture"), "parser_timeout", 503),
])
def test_parser_failure_is_bounded_and_sanitized(api, monkeypatch, pdf, code, status):
    client, _, _, records, storage, _ = api
    if code == "parser_timeout":
        monkeypatch.setattr(document_processing, "parse_pdf", Mock(side_effect=PdfParseError(PdfErrorCode.PARSER_TIMEOUT)))
    response = upload(client, pdf)
    assert response.status_code == status and code in response.text, response.text
    assert "InvalidSensitiveBytes" not in response.text
    if code == "not_pdf":
        storage.upload.assert_not_called()
        assert not records.versions
    else:
        version = response.json()["version"]
        assert (version["status"], version["page_count"], version["error_code"]) == ("failed", None, code)


def test_token_mismatch_cannot_finalize_and_replay_observes_processing(api):
    client, _, _, records, storage, _ = api
    records.lose_claim = True
    request_headers, pdf = headers(), synthetic_pdf("Scope")
    response = upload(client, pdf, request_headers=request_headers)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "processing_claim_lost"
    replay = upload(client, pdf, request_headers=request_headers)
    assert replay.status_code == 202 and replay.json()["version"]["status"] == "processing"
    assert storage.upload.call_count == 1


@pytest.mark.parametrize("stale", [False, True])
def test_parser_busy_releases_only_owned_claim_and_allows_same_key_recovery(api, monkeypatch, stale):
    client, _, _, records, storage, objects = api
    request_headers, pdf = headers(), b"%PDF-synthetic"
    replacement = uuid4()

    def busy(data):
        assert data == pdf
        [key] = records.claims
        if stale:
            records.claims[key] = replacement
        raise PdfParseError(PdfErrorCode.PARSER_BUSY)

    monkeypatch.setattr(document_processing, "parse_pdf", busy)
    response = upload(client, pdf, request_headers=request_headers)
    [key] = objects
    identity, version = records.versions[key]
    if stale:
        assert response.status_code == 409 and response.json()["detail"]["code"] == "processing_claim_lost"
        assert version.status == "processing" and records.claims[key] == replacement
        return
    assert response.status_code == 503 and response.json() == {"detail": {"code": "parser_busy"}}
    assert response.headers["retry-after"] == "1"
    assert (version.status, version.page_count, version.error_code) == ("uploaded", None, None)
    assert not records.claims
    assert upload(client, b"%PDF-different", request_headers=request_headers).status_code == 409
    assert upload(client, pdf, request_headers=request_headers, data={"title": "Changed"}).status_code == 409

    parse = Mock(return_value=Mock(page_count=2))
    monkeypatch.setattr(document_processing, "parse_pdf", parse)
    recovered = upload(client, pdf, request_headers=request_headers)
    assert recovered.status_code == 200 and recovered.json()["document_id"] == str(key.document_id)
    assert (recovered.json()["version"]["id"], recovered.json()["version"]["status"]) == (str(key.version_id), "parsed")
    assert records.versions[key][0] == identity and len(records.versions) == len(objects) == 1
    storage.upload.assert_awaited_once_with(key, pdf)
    parse.assert_called_once_with(pdf)


@pytest.mark.parametrize("path", [PATH, f"{PATH}/{UUID(int=1)}/versions"])
def test_document_post_cors_preflight_is_scoped(api, path):
    client, _, _, _, storage, _ = api
    preflight = {"Origin": ORIGIN, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "authorization,content-type,idempotency-key"}
    response = client.options(path, headers=preflight)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-methods"] == "GET, POST"
    assert "access-control-allow-credentials" not in response.headers
    assert client.options("/api/v1/health", headers=preflight).status_code == 400
    assert client.options(path, headers={**preflight, "Origin": "https://other.test"}).status_code == 400
    assert client.options(path, headers={**preflight, "Access-Control-Request-Headers": "x-arbitrary"}).status_code == 400
    storage.upload.assert_not_called()
