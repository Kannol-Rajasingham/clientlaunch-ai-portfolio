import asyncio
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.integrations import document_storage as storage


def run(handler, action):
    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://synthetic.supabase.co/storage/v1/"
        ) as client:
            adapter = storage.DocumentStorage(client)
            return await action(adapter, storage.ObjectIdentity(uuid4(), uuid4(), uuid4()))
    return asyncio.run(exercise())


def test_storage_transport_sends_create_only_pdf_to_typed_path():
    async def handler(request):
        assert request.method == "POST"
        assert request.url.path.startswith("/storage/v1/object/clientlaunch-documents/")
        assert request.headers["x-upsert"] == "false"
        body = await request.aread()
        assert b'filename="document.pdf"' in body and b"Content-Type: application/pdf" in body
        assert b"Private placeholder" in body
        return httpx.Response(200, content=b"unused")
    run(handler, lambda adapter, key: adapter.upload(key, b"%PDF-Private placeholder"))


@pytest.mark.parametrize(("status", "payload", "code"), [
    (403, {}, storage.StorageFailure.REJECTED),
    (400, {"message": "Asset Already Exists"}, storage.StorageFailure.EXISTS),
    (409, {}, storage.StorageFailure.EXISTS),
    (503, {}, storage.StorageFailure.UNCONFIRMED),
    (302, {}, storage.StorageFailure.UNCONFIRMED),
])
def test_provider_errors_map_to_safe_categories(status, payload, code):
    def handler(_request):
        return httpx.Response(status, json={**payload, "secret": "Private provider error"})
    with pytest.raises(storage.StorageError) as error:
        run(handler, lambda adapter, key: adapter.upload(key, b"%PDF-a"))
    assert error.value.code == code and str(error.value) == code.value


@pytest.mark.parametrize(("status", "payload"), [(404, {}), (400, {"statusCode": "404", "message": "Object not found"})])
def test_download_treats_only_recognized_missing_responses_as_absence(status, payload):
    def handler(request):
        assert request.method == "GET"
        assert request.url.path.startswith("/storage/v1/object/authenticated/clientlaunch-documents/")
        return httpx.Response(status, json=payload)
    assert run(handler, lambda adapter, key: adapter.download(key)) is None


def test_download_bounds_remote_bytes_and_rejects_compression(monkeypatch):
    monkeypatch.setattr(storage, "MAX_INPUT_BYTES", 8)
    assert run(lambda _: httpx.Response(200, content=b"%PDF-abc"),
               lambda adapter, key: adapter.download(key)) == b"%PDF-abc"
    for response in (
        httpx.Response(200, content=b"0123456789"),
        httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"compressed")),
    ):
        with pytest.raises(storage.StorageError, match="storage_content_mismatch"):
            run(lambda _: response, lambda adapter, key: adapter.download(key))


def test_network_timeout_is_uncertain_and_sends_once():
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx.ReadTimeout("Private provider exception", request=request)
    with pytest.raises(storage.StorageError, match="^storage_unconfirmed$"):
        run(handler, lambda adapter, key: adapter.upload(key, b"%PDF-a"))
    assert len(requests) == 1


def test_configuration_uses_only_server_key_and_disables_redirects_and_proxies():
    settings = Settings(_env_file=None, supabase_url="https://synthetic.supabase.co",
                        supabase_secret_key="sb_secret_synthetic", supabase_publishable_key="sb_publishable_unused")
    original = httpx.AsyncClient
    received = {}

    def factory(**kwargs):
        received.update(kwargs)
        return original(transport=httpx.MockTransport(lambda _: httpx.Response(404)), **kwargs)

    async def check():
        async with storage.open_document_storage(settings) as adapter:
            assert await adapter.download(storage.ObjectIdentity(uuid4(), uuid4(), uuid4())) is None

    with patch.object(storage.httpx, "AsyncClient", side_effect=factory):
        asyncio.run(check())
    assert received["headers"]["apikey"] == "sb_secret_synthetic"
    assert "Authorization" not in received["headers"]
    assert received["follow_redirects"] is False and received["trust_env"] is False
    assert received["timeout"] == storage.REQUEST_TIMEOUT
