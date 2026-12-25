import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from app.api import authentication
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.integrations.document_storage import BUCKET
from app.integrations.supabase_auth import AuthenticatedIdentity, InvalidAccessToken
from app.pdf_parser import parse_pdf
from backend.scripts import provision_manager
from backend.scripts import verify_document_upload as diagnostic
from backend.scripts.document_upload_inspection import Inventory
from backend.tests.test_document_upload import api as upload_api

TARGET = "abcdefghijklmnopqrst"
TOKEN = "synthetic.claims.sensitive-signature"
STAMP = datetime(2026, 12, 4, tzinfo=UTC)
SETTINGS = Settings(_env_file=None, supabase_url=f"https://{TARGET}.supabase.co",
                    supabase_publishable_key="sb_publishable_synthetic", supabase_secret_key="sb_secret_synthetic")
MANAGER = ManagerContext(uuid4(), uuid4(), uuid4(), "Alex Morgan", "manager", "Nexora Technologies")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    async def deny_network(*_args, **_kwargs):
        pytest.fail("Document diagnostic tests must stay offline.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny_network)


@pytest.mark.parametrize("args", [[], ["--target", TARGET], ["--confirm-live-upload"],
                                  ["--target", TARGET, "--confirm-live-upload", "--unexpected"]])
def test_explicit_target_and_write_authorization_required(monkeypatch, args):
    live = Mock(side_effect=AssertionError("Unexpected live invocation"))
    monkeypatch.setattr(diagnostic, "run", live)
    assert diagnostic.main(args) == 1
    live.assert_not_called()


def test_mismatched_target_stops_before_network_or_login(monkeypatch, tmp_path, capsys):
    config = tmp_path / ".env"
    config.write_text(f"CLIENTLAUNCH_SUPABASE_URL=https://{TARGET}.supabase.co\n")
    monkeypatch.setattr(provision_manager, "ROOT_ENV", config)
    connect = Mock(side_effect=AssertionError("Unexpected DB connection"))
    prompt = Mock(side_effect=AssertionError("Unexpected login prompt"))
    monkeypatch.setattr(diagnostic.bootstrap, "connect", connect)
    monkeypatch.setattr(diagnostic, "prompt_login", prompt)
    assert diagnostic.main(["--target", "zyxwvutsrqponmlkjihg", "--confirm-live-upload"]) == 1
    assert "does not match the verified development project" in capsys.readouterr().out
    connect.assert_not_called()
    prompt.assert_not_called()


def test_noninteractive_invocation_stops_before_provider_connections(monkeypatch, capsys):
    monkeypatch.setattr(diagnostic, "target_config", lambda _target: {})
    monkeypatch.setattr(diagnostic.sys, "stdin", Mock(isatty=Mock(return_value=False)))
    settings = Mock(side_effect=AssertionError("Unexpected live settings lookup"))
    monkeypatch.setattr(diagnostic, "verified_runtime_settings", settings)
    assert diagnostic.main(["--target", TARGET, "--confirm-live-upload"]) == 1
    assert "interactive terminal" in capsys.readouterr().out
    settings.assert_not_called()


def test_synthetic_versions_are_deterministic_and_parseable():
    original, revised = diagnostic.synthetic_sows()
    assert (original, revised) == diagnostic.synthetic_sows()
    assert original != revised and max(len(original), len(revised)) < 8192
    for number, data, deadline in [(1, original, "2027-03-05"), (2, revised, "2027-03-12")]:
        parsed = parse_pdf(data)
        assert parsed.page_count == 2
        assert f"Version {number}" in parsed.pages[0].text and deadline in parsed.pages[1].text
        assert "weighted absolute percentage error" in parsed.pages[1].text


class HostedDouble:
    def __init__(self, fixtures, fault):
        self.fixtures = fixtures
        self.fault = fault
        self.documents = []
        self.versions = []
        self.objects = []
        self.requests = []
        self.writes = []

    def inventory(self):
        return Inventory((len(self.documents), len(self.versions), len(self.objects)), self.documents.copy(),
                         self.versions.copy(), self.objects.copy())

    def attach(self, fixture, number, *, orphan=False):
        identity = fixture.upload.object
        self.objects.append({"id": uuid4(), "name": identity.key, "created_at": STAMP})
        if orphan:
            return
        if number == 1:
            self.documents.append({"id": identity.document_id, "organization_id": identity.organization_id,
                                   "created_by": MANAGER.profile_id, "title": diagnostic.TITLE,
                                   "kind": "sow", "archived_at": None, "created_at": STAMP})
        self.versions.append({
            "id": identity.version_id, "organization_id": identity.organization_id, "document_id": identity.document_id,
            "kind": "sow", "bucket": BUCKET, "object_key": identity.key, "version_no": number,
            "sha256": fixture.upload.sha256, "byte_size": fixture.upload.byte_size, "page_count": 2,
            "status": "parsed", "error_code": None, "processing_token": None, "created_at": STAMP, "updated_at": STAMP,
        })

    async def respond(self, request):
        path, method = request.url.path, request.method
        self.requests.append((method, path))
        headers = {"Cache-Control": "no-store"}

        def reply(status, body):
            return httpx.Response(status, json=body, headers=headers)

        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            headers["WWW-Authenticate"] = "Bearer"
            return reply(401, {"detail": "Invalid or missing bearer credentials."})
        first, second = self.fixtures
        doc = first.upload.object.document_id
        summaries = [diagnostic.DocumentSummary.model_validate(row).model_dump(mode="json") for row in self.documents]
        versions = [diagnostic.VersionSummary.model_validate(row).model_dump(mode="json") for row in self.versions]
        if method == "GET":
            offset = int(request.url.params.get("offset", "0"))
            if path == diagnostic.PATH:
                return reply(200, {"items": summaries[offset:offset + 1], "limit": 1, "offset": offset})
            if path == f"{diagnostic.PATH}/{doc}":
                return reply(200, {"document": summaries[0], "versions": versions[::-1][offset:offset + 1],
                                   "limit": 1, "offset": offset})
            return reply(404, {"detail": {"code": "document_not_found"}})

        assert method == "POST"
        key = request.headers.get("idempotency-key")
        if request.url.params.get("reconcile_only") == "true":
            assert key in (None, "invalid-key")
            return reply(400, {"detail": {"code": "upload_key_required"}})
        if path == diagnostic.PATH:
            assert key == str(first.nonce) and diagnostic.TITLE.encode() in request.content
            if first.pdf in request.content:
                if not versions:
                    self.writes.append("initial")
                    if self.fault == "timeout":
                        await asyncio.sleep(1)
                    if self.fault == "initial-unconfirmed":
                        self.attach(first, 1, orphan=True)
                        return reply(503, {"detail": {"code": "document_link_unconfirmed", "debug": TOKEN}})
                    self.attach(first, 1)
                    return reply(201, {"document_id": str(doc), "version": diagnostic.VersionSummary.model_validate(
                        self.versions[0]).model_dump(mode="json")})
                if self.fault == "duplicate-replay":
                    self.objects.append({"name": "duplicate"})
                return reply(200, {"document_id": str(doc), "version": versions[0]})
            assert second.pdf in request.content
            return reply(409, {"detail": {"code": "idempotency_conflict"}})
        assert path == f"{diagnostic.PATH}/{doc}/versions" and key == str(second.nonce)
        assert second.pdf in request.content and diagnostic.TITLE.encode() not in request.content
        self.writes.append("append")
        if self.fault == "append-unconfirmed":
            self.attach(second, 2, orphan=True)
            return reply(503, {"detail": {"code": "document_link_unconfirmed"}})
        self.attach(second, 2)
        return reply(201, {"document_id": str(doc), "version": diagnostic.VersionSummary.model_validate(
            self.versions[-1]).model_dump(mode="json")})


@pytest.mark.parametrize(("fault", "writes", "observed"), [
    (None, ["initial", "append"], (1, 2, 2)),
    ("initial-unconfirmed", ["initial"], (0, 0, 1)),
    ("timeout", ["initial"], (0, 0, 0)),
    ("duplicate-replay", ["initial"], (1, 1, 2)),
    ("baseline-drift", ["initial"], (1, 1, 1)),
    ("append-unconfirmed", ["initial", "append"], (1, 1, 2)),
])
def test_upload_sequence_stops_on_any_uncertain_or_unexpected_write(monkeypatch, tmp_path, capsys,
                                                                   fault, writes, observed):
    fixtures = diagnostic.fixtures(MANAGER)
    assert all(fixture.nonce.version == 4 for fixture in fixtures) and fixtures[0].nonce != fixtures[1].nonce
    recovery = diagnostic.Recovery(tmp_path / "recovery", TARGET, fixtures)
    hosting = HostedDouble(fixtures, fault)
    monkeypatch.setattr(diagnostic, "UPLOAD_TIMEOUT", 0.05 if fault == "timeout" else 5)
    anonymous_checks = []

    async def check_anon(_settings, identity):
        anonymous_checks.append(identity.key)

    @asynccontextmanager
    async def storage(_settings):
        class Reader:
            async def download(self, identity):
                return next(item.pdf for item in fixtures if item.upload.object == identity)
        yield Reader()

    monkeypatch.setattr(diagnostic, "check_anonymous_storage", check_anon)
    monkeypatch.setattr(diagnostic, "open_document_storage", storage)

    def check_baseline():
        if fault == "baseline-drift":
            raise diagnostic.ManagerError("Baseline differs")

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(hosting.respond), base_url="http://in-process") as http:
            return await diagnostic.exercise(
                http, SETTINGS, TOKEN, MANAGER, fixtures, recovery, hosting.inventory, check_baseline,
            )

    if fault:
        with pytest.raises((diagnostic.ManagerError, TimeoutError)):
            asyncio.run(exercise())
        diagnostic.report_state(hosting.inventory, recovery)
    else:
        assert asyncio.run(exercise()) == hosting.inventory()
        assert anonymous_checks == [fixtures[0].upload.object.key]
        assert sum(method == "POST" for method, _ in hosting.requests) == 6
    assert hosting.writes == writes
    assert hosting.inventory().counts == observed
    state = json.loads((recovery.directory / "state.json").read_text())
    assert state["observed"]["objects"] == observed[-1]
    if fault in {"initial-unconfirmed", "timeout"}:
        assert state["last_confirmed"] == "preflight" and state["pending"] == "version 1 upload"
        assert hosting.requests == [("POST", diagnostic.PATH)]
    if fault == "append-unconfirmed":
        assert state["last_confirmed"] == "replay and conflict verified"
        assert state["pending"] == "version 2 upload"
        assert hosting.requests[-1][0] == "POST"
    for number, fixture in enumerate(fixtures, 1):
        assert (recovery.directory / f"version-{number}.pdf").read_bytes() == fixture.pdf
        assert state["uploads"][number - 1]["idempotency_key"] == str(fixture.nonce)
    output = capsys.readouterr().out
    for secret in (TOKEN, "sb_secret_synthetic", "weighted absolute percentage error"):
        assert secret not in output and secret not in json.dumps(state)
    with pytest.raises(diagnostic.ManagerError, match="already exists"):
        diagnostic.Recovery(recovery.directory, TARGET, fixtures)


def test_diagnostic_runs_real_asgi_routes_and_parser_with_offline_services(upload_api, monkeypatch, tmp_path):
    _, manager, _, records, storage, objects = upload_api

    async def verify(_settings, token):
        if token != TOKEN:
            raise InvalidAccessToken("Rejected synthetic bearer.")
        return AuthenticatedIdentity(manager.auth_user_id)

    @asynccontextmanager
    async def open_storage(_settings):
        yield storage

    def inventory():
        documents = [
            {**summary.model_dump(), "organization_id": org, "created_by": manager.profile_id, "archived_at": None}
            for org, summary in records.documents.values()
        ]
        versions = [
            {**summary.model_dump(), "organization_id": key.organization_id, "document_id": key.document_id,
             "kind": "sow", "bucket": BUCKET, "object_key": key.key, "sha256": upload.sha256,
             "processing_token": records.claims.get(key)}
            for key, (upload, summary) in records.versions.items()
        ]
        stored = [{"name": key.key} for key in objects]
        return Inventory((len(documents), len(versions), len(stored)), documents, versions, stored)

    monkeypatch.setattr(diagnostic, "REPO", tmp_path)
    monkeypatch.setattr(diagnostic, "sign_in", AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(diagnostic, "prompt_login", lambda: ("manager@example.test", "synthetic-password"))
    monkeypatch.setattr(diagnostic, "check_anonymous_storage", AsyncMock())
    monkeypatch.setattr(diagnostic, "open_document_storage", open_storage)
    monkeypatch.setattr(authentication, "verify_access_token", verify)
    asyncio.run(diagnostic.run_uploads(TARGET, SETTINGS, manager, inventory, lambda: "unchanged"))
    assert storage.upload.await_count == 2 and inventory().counts == (1, 2, 2)
    state = tmp_path / ".cache" / "document-upload-verification" / TARGET / "state.json"
    assert json.loads(state.read_text())["last_confirmed"] == "full verification passed"


@pytest.mark.parametrize("status", [200, 403, 404])
def test_private_probe_uses_only_publishable_key_and_keeps_success_body_unread(monkeypatch, status):
    identity = diagnostic.fixtures(MANAGER)[0].upload.object
    client = httpx.AsyncClient

    class UnreadBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("An unexpected successful private object response must stay unread.")
            yield b""

    def respond(request):
        assert request.method == "GET" and request.url.path == f"/storage/v1/object/authenticated/{BUCKET}/{identity.key}"
        assert request.headers["apikey"] == "sb_publishable_synthetic" and "authorization" not in request.headers
        return httpx.Response(status, stream=UnreadBody())

    monkeypatch.setattr(diagnostic.httpx, "AsyncClient",
                        lambda **options: client(**options, transport=httpx.MockTransport(respond)))
    if status == 200:
        with pytest.raises(diagnostic.ManagerError, match="did not confirm denial"):
            asyncio.run(diagnostic.check_anonymous_storage(SETTINGS, identity))
    else:
        asyncio.run(diagnostic.check_anonymous_storage(SETTINGS, identity))
