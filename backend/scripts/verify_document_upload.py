"""Verify one synthetic SOW and two versions through the in-process FastAPI app."""

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr

from app.api.auth import ManagerProfile
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.document_records import DocumentSummary, UploadIdentity, UploadResult, VersionSummary
from app.document_processing import upload_identity
from app.integrations.document_storage import BUCKET, ObjectIdentity, open_document_storage
from app.integrations.supabase import supabase_api_key, supabase_project_origin
from backend.scripts import database_bootstrap as bootstrap
from backend.scripts import document_upload_inspection as inspection
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts.provision_manager import ManagerError, target_config
from backend.scripts.synthetic_sows import synthetic_sows
from backend.scripts.verify_manager import (
    ME_PATH, prompt_login, sign_in, tamper_token, timed_get, verified_runtime_settings, verify_response,
)

PATH = "/api/v1/documents"
TITLE = "[Synthetic M3.2D] Acme Logistics demand forecasting pilot"
PAGES = 2
UPLOAD_TIMEOUT = 90
REPO = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Fixture:
    nonce: UUID
    upload: UploadIdentity
    pdf: bytes


def fixtures(manager: ManagerContext) -> tuple[Fixture, Fixture]:
    v1, v2 = synthetic_sows()
    first_key, second_key = uuid4(), uuid4()
    first = upload_identity(manager, first_key, None, TITLE, v1)
    second = upload_identity(manager, second_key, first.object.document_id, None, v2)
    return Fixture(first_key, first, v1), Fixture(second_key, second, v2)


class Recovery:
    def __init__(self, directory: Path, target: str, documents: tuple[Fixture, Fixture]) -> None:
        self.directory = directory
        self.data = {"target": target, "title": TITLE, "last_confirmed": "preflight", "pending": None, "uploads": []}
        try:
            directory.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise ManagerError("A local recovery directory already exists. Review it before any further upload.") from None
        for number, fixture in enumerate(documents, 1):
            filename = f"version-{number}.pdf"
            (directory / filename).write_bytes(fixture.pdf)
            self.data["uploads"].append({
                "version_no": number, "fixture": filename, "idempotency_key": str(fixture.nonce),
                "document_id": str(fixture.upload.object.document_id), "version_id": str(fixture.upload.object.version_id),
                "object_key": fixture.upload.object.key, "sha256": fixture.upload.sha256,
                "byte_size": fixture.upload.byte_size,
            })
        self.save()

    def save(self) -> None:
        staged = self.directory / "state.tmp"
        staged.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        staged.replace(self.directory / "state.json")

    def pending(self, stage: str) -> None:
        self.data["pending"] = stage
        self.save()

    def confirm(self, stage: str, state: inspection.Inventory) -> None:
        self.data.update(last_confirmed=stage, pending=None, observed=state.summary())
        self.save()


def response_body(response: httpx.Response, status: int, label: str) -> dict:
    inspection.require(response.status_code == status,
                       f"{label}: expected HTTP {status}, received HTTP {response.status_code}.")
    inspection.require(response.headers.get("cache-control") == "no-store", f"{label}: cache policy differs.")
    body = response.json()
    inspection.require(isinstance(body, dict), f"{label}: expected a JSON object.")
    return body


async def post(
    http: httpx.AsyncClient, path: str, token: str, fixture: Fixture, *, initial: bool,
    key: str | None, recovery_only: bool = False, title: str = TITLE,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    async with asyncio.timeout(UPLOAD_TIMEOUT):
        return await http.post(
            path, headers=headers, data={"title": title} if initial else None,
            params={"reconcile_only": "true"} if recovery_only else None,
            files={"file": ("synthetic-sow.pdf", fixture.pdf, "application/pdf")},
        )


def checked_version(response: httpx.Response, fixture: Fixture, number: int) -> VersionSummary:
    result = UploadResult.model_validate(response_body(response, 201, f"Version {number} upload"))
    version = result.version
    inspection.require(
        (result.document_id, version.id, version.version_no, version.status, version.page_count,
         version.byte_size, version.error_code) ==
        (fixture.upload.object.document_id, fixture.upload.object.version_id, number, "parsed", PAGES,
         len(fixture.pdf), None), f"Version {number} metadata differs from the expected parsed upload.",
    )
    return version


def check_inventory(
    state: inspection.Inventory, manager: ManagerContext, expected: tuple[tuple[Fixture, VersionSummary], ...],
) -> DocumentSummary:
    inspection.require(state.counts == (1, len(expected), len(expected)), "Unexpected hosted document inventory.")
    [document] = state.documents
    identity = expected[0][0].upload.object
    inspection.require(
        (document["id"], document["organization_id"], document["kind"], document["title"],
         document["created_by"], document["archived_at"]) ==
        (identity.document_id, manager.organization_id, "sow", TITLE, manager.profile_id, None),
        "Stored document identity or organization scope differs.",
    )
    for row, (fixture, version) in zip(state.versions, expected, strict=True):
        obj = fixture.upload.object
        inspection.require(
            (VersionSummary.model_validate(row), row["organization_id"], row["document_id"], row["kind"],
             row["bucket"], row["object_key"], row["sha256"], row["processing_token"]) ==
            (version, manager.organization_id, obj.document_id, "sow", BUCKET, obj.key, fixture.upload.sha256, None),
            "Stored version identity, checksum or processing metadata differs.",
        )
    inspection.require({row["name"] for row in state.objects} == {item.upload.object.key for item, _ in expected},
                        "The exact bucket object identities differ.")
    return DocumentSummary.model_validate(document)


async def check_reads(
    http: httpx.AsyncClient, token: str, document: DocumentSummary, versions: list[VersionSummary],
) -> None:
    path = f"{PATH}/{document.id}"
    summary = document.model_dump(mode="json")
    listing = await timed_get(http, PATH, "Scoped document list", token, params={"limit": 1})
    inspection.require(response_body(listing, 200, "Document list") ==
                       {"items": [summary], "limit": 1, "offset": 0}, "Scoped list or pagination differs.")
    for offset, version in enumerate(reversed(versions)):
        detail = await timed_get(http, path, "Scoped version page", token, params={"limit": 1, "offset": offset})
        inspection.require(response_body(detail, 200, "Document detail") == {
            "document": summary, "versions": [version.model_dump(mode="json")], "limit": 1, "offset": offset,
        }, "Scoped detail or version pagination differs.")
    empty = await timed_get(http, PATH, "Empty list page", token, params={"limit": 1, "offset": 1})
    inspection.require(response_body(empty, 200, "Empty list page") == {"items": [], "limit": 1, "offset": 1},
                       "Out-of-range document page was not empty.")


async def check_anonymous_storage(settings: Settings, identity: ObjectIdentity) -> None:
    async with asyncio.timeout(8), httpx.AsyncClient(
        base_url=f"{supabase_project_origin(settings)}/storage/v1/",
        headers={"apikey": supabase_api_key(settings), "Accept-Encoding": "identity"},
        timeout=8, follow_redirects=False, trust_env=False,
    ) as http, http.stream("GET", f"object/authenticated/{BUCKET}/{identity.key}") as response:
        if response.status_code == 400:
            # Legacy Storage can encode a denial as HTTP 400 with a small JSON error.
            body = bytearray()
            async for chunk in response.aiter_bytes():
                inspection.require(len(body) + len(chunk) <= 4096, "Unexpected anonymous Storage error response.")
                body.extend(chunk)
            error = json.loads(body)
            inspection.require(isinstance(error, dict) and str(error.get("statusCode")) in {"401", "403", "404"},
                               "Anonymous Storage read did not confirm denial.")
        else:
            # Keep a successful response unread if private access unexpectedly allows it.
            inspection.require(response.status_code in {401, 403, 404}, "Anonymous Storage read did not confirm denial.")
    print("Anonymous read of a known private object was denied.")


async def exercise(
    http: httpx.AsyncClient, settings: Settings, token: str, manager: ManagerContext,
    documents: tuple[Fixture, Fixture], recovery: Recovery, inventory: Callable[[], inspection.Inventory],
    verify_baseline: Callable[[], None],
) -> inspection.Inventory:
    first, second = documents
    key = str(first.nonce)
    recovery.pending("version 1 upload")
    created = await post(http, PATH, token, first, initial=True, key=key)
    version1 = checked_version(created, first, 1)
    initial = inventory()
    summary = check_inventory(initial, manager, ((first, version1),))
    recovery.confirm("version 1 parsed and linked", initial)
    print("Version 1: HTTP 201, parsed, stored SHA-256 and byte length matched.")

    recovery.pending("same-key replay and conflict checks")
    replay = await post(http, PATH, token, first, initial=True, key=key)
    inspection.require(response_body(replay, 200, "Exact replay") == created.json(),
                       "Exact replay did not return the original version.")
    inspection.require(inventory() == initial, "Exact replay changed database records or Storage objects.")
    conflict = await post(http, PATH, token, second, initial=True, key=key)
    inspection.require(response_body(conflict, 409, "Same-key conflict") ==
                       {"detail": {"code": "idempotency_conflict"}}, "Changed bytes did not cause the expected conflict.")
    inspection.require(inventory() == initial, "The same-key conflict changed hosted state.")
    recovery.confirm("replay and conflict verified", initial)
    print("Exact replay returned HTTP 200 and changed bytes returned HTTP 409. Hosted inventory matched version 1.")
    await check_reads(http, token, summary, [version1])

    path = f"{PATH}/{summary.id}"
    for label, bearer in (("Missing bearer", None), ("Tampered bearer", tamper_token(token))):
        denied = await timed_get(http, path, label, bearer)
        response_body(denied, 401, label)
        verify_response(denied, 401)
    missing = await timed_get(http, f"{PATH}/{uuid4()}", "Unknown document", token)
    inspection.require(response_body(missing, 404, "Unknown document") == {"detail": {"code": "document_not_found"}},
                       "Unknown document did not return the expected denial.")
    for invalid_key in (None, "invalid-key"):
        rejected = await post(http, PATH, token, first, initial=True, key=invalid_key, recovery_only=True)
        inspection.require(response_body(rejected, 400, "Idempotency key validation") ==
                           {"detail": {"code": "upload_key_required"}}, "Invalid upload key was not rejected.")
    inspection.require(inventory() == initial, "Read or validation checks changed hosted state.")
    await check_anonymous_storage(settings, first.upload.object)
    verify_baseline()

    recovery.pending("version 2 upload")
    appended = await post(http, f"{path}/versions", token, second, initial=False, key=str(second.nonce))
    version2 = checked_version(appended, second, 2)
    final = inventory()
    inspection.require(check_inventory(final, manager, ((first, version1), (second, version2))) == summary and
                       final.versions[0] == initial.versions[0] and
                       initial.objects[0] in final.objects, "Version 2 changed the original document or version.")
    recovery.confirm("version 2 parsed and linked", final)
    print("Version 2: HTTP 201, parsed, stored SHA-256 and byte length matched. Version 1 matched its snapshot.")
    await check_reads(http, token, summary, [version1, version2])
    async with open_document_storage(settings) as storage:
        for fixture in documents:
            data = await storage.download(fixture.upload.object)
            inspection.require(data is not None and data == fixture.pdf and
                               sha256(data).hexdigest() == fixture.upload.sha256, "Stored original PDF bytes differ.")
    inspection.require(inventory() == final, "Final document, version or object inventory changed.")
    recovery.confirm("original bytes and final document inventory verified", final)
    print("Both private originals matched their synthetic fixtures byte-for-byte and by SHA-256.")
    return final


def report_state(inventory: Callable[[], inspection.Inventory], recovery: Recovery | None = None) -> None:
    if recovery is not None:
        print(f"Last confirmed step: {recovery.data['last_confirmed']}. "
              f"Pending step: {recovery.data['pending'] or 'none'}. Recovery files: {recovery.directory}")
    try:
        state = inventory()
        counts = state.summary()
        print(f"Observed hosted counts: {counts['documents']} document(s), {counts['versions']} version(s), "
              f"{counts['objects']} object(s) in the exact bucket.")
        if "parsed_versions" in counts:
            print(f"Observed parsed versions: {counts['parsed_versions']}.")
        if recovery is not None:
            recovery.data["observed"] = counts
            recovery.save()
    except Exception:
        print("Hosted counts could not be confirmed by read-only inspection.")


async def run_uploads(
    target: str, settings: Settings, manager: ManagerContext, inventory: Callable[[], inspection.Inventory],
    snapshot: Callable[[], str],
) -> None:
    from app.main import create_app

    recovery = None
    home = REPO / ".cache" / "document-upload-verification" / target
    try:
        baseline = snapshot()

        def verify_baseline() -> None:
            inspection.require(snapshot() == baseline, "Original records, grants or protected catalogs changed.")

        print("Preflight: sole upload revision, 132 business records, exact runtime grants and private bucket verified.")
        token = await sign_in(settings, manager.auth_user_id, *prompt_login())
        app = create_app(settings)
        expected = ManagerProfile(profile_id=manager.profile_id, organization_id=manager.organization_id,
                                  display_name=manager.display_name, organization_name=manager.organization_name,
                                  role="manager")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://in-process", trust_env=False,
        ) as http:
            verify_response(await timed_get(http, ME_PATH, "Manager context", token), 200, expected)
            verify_baseline()
            inspection.require(inventory().counts == (0, 0, 0), "Hosted document or object inventory is not empty.")
            documents = fixtures(manager)
            recovery = Recovery(home, target, documents)
            final = await exercise(http, settings, token, manager, documents, recovery, inventory, verify_baseline)
            verify_baseline()
            inspection.require(inventory() == final, "Final hosted document or object state changed.")
            recovery.confirm("full verification passed", final)
            print("Final hosted counts: 1 synthetic document, 2 parsed versions, 2 private objects.")
    except (Exception, KeyboardInterrupt, asyncio.CancelledError):
        report_state(inventory, recovery)
        raise


def run(target: str) -> None:
    config = target_config(target)
    inspection.require(sys.stdin.isatty(), "Run this command in an interactive terminal for secure credential entry.")
    settings = verified_runtime_settings(target).model_copy(update={
        "supabase_secret_key": SecretStr(config.get("CLIENTLAUNCH_SUPABASE_SECRET_KEY") or ""),
        "gemini_api_key": None, "langsmith_api_key": None, "langsmith_tracing": False,
    })
    supabase_api_key(settings, admin=True)
    parameters = inspection.operator_parameters(target, settings)
    inspection.verify_runtime_tls(settings)
    print("FastAPI target: in-process ASGI, with genuine Supabase Auth, PostgreSQL and Storage.")
    with bootstrap.connect(parameters) as db:
        bootstrap.verify_session(db, parameters, "postgres")
        # Serialize diagnostic invocations across machines. The session holds no business write transaction.
        locked = db.execute("""
            SELECT pg_try_advisory_lock(hashtextextended('clientlaunch:m3.2d:upload-verification',0))
        """).fetchone()[0]
        inspection.require(locked, "Another upload verification is already active.")
        def inventory() -> inspection.Inventory:
            return inspection.current_inventory(db)

        home = REPO / ".cache" / "document-upload-verification" / target
        if inventory().counts != (0, 0, 0) or home.exists():
            report_state(inventory)
            raise ManagerError("Hosted inventory or local recovery files require review before any further upload.")
        subject, profile, organization, name = inspection.check_fixtures(target, db)
        manager = ManagerContext(subject, profile, organization, name, "manager", NEXORA.organization.name)
        asyncio.run(run_uploads(target, settings, manager, inventory, lambda: inspection.snapshot(db)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--target", help="Verified development project reference.")
    parser.add_argument("--confirm-live-upload", action="store_true",
                        help="Authorize one synthetic document, two versions and two private objects.")
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        args, extra = parser.parse_known_args(argv)
        if extra or not args.target or not args.confirm_live_upload:
            raise ManagerError("Supply --target and --confirm-live-upload in an interactive terminal.")
        run(args.target)
    except ManagerError as error:
        print(f"Upload verification stopped. {error}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Upload verification cancelled.")
        return 1
    except Exception:
        print("Upload verification stopped after an unexpected result. Review the last reported check and recovery state.")
        return 1
    finally:
        logging.disable(previous_level)
    print("Authenticated upload verification passed. The synthetic document and both versions were retained.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
