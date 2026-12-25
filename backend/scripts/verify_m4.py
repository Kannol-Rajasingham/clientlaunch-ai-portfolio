"""Guarded, single-window M4 verification for the established development project."""

import argparse
import asyncio
import json
import os
import subprocess
import time
from argparse import Namespace
from collections import Counter
from contextlib import asynccontextmanager, contextmanager, nullcontext
from hashlib import sha256
from threading import Lock
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from alembic import command
from alembic.config import Config
from pydantic import SecretStr

from app.api.initiations import _CONFLICT, _TIMED_OUT, _UNAVAILABLE
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.contract_execution import SAFE_FAILURES
from app.db.knowledge_records import INDEX_ERRORS
from app.db.planning_records import PLAN_FAILURES, PlanningStatus
from app.db.staffing_records import STAFFING_FAILURES
from app.document_processing import upload_identity
from app.integrations.database import business_database_url
from app.integrations.document_storage import BUCKET, StorageFailure
from app.integrations.gemini import create_gemini_model, require_gemini_api_key
from app.integrations.gemini_embeddings import create_gemini_embeddings
from app.integrations.supabase import supabase_api_key
from app.knowledge import KnowledgePassage, chunk_pdf

EMBEDDING_MODEL = "gemini-embedding-2"
EMBEDDING_DIMENSIONS = 768
EMBEDDING_FORMAT = "gemini-search-text-v1"
from app.pdf_parser import MAX_INPUT_BYTES, parse_pdf
from backend.scripts import database_bootstrap as bootstrap
from backend.scripts.database_bootstrap_inspection import KNOWN_ROLES
from backend.scripts.atlas_evaluation import evaluate_atlas
from backend.scripts.document_upload_inspection import operator_parameters, require
from backend.scripts.provision_manager import ManagerError, target_config
from backend.scripts.synthetic_knowledge import CORPUS, RETRIEVAL_CASES, knowledge_pdf
from backend.scripts.verify_contract_cycle import CLIENT_ID, REPO, REVISION as PARENT, TARGET, _revision
from backend.scripts.verify_contract_cycle import _stamp as _stamp_receipt
from backend.scripts.verify_manager import prompt_login, sign_in, verified_runtime_settings

REVISION = "b8e4c2a671d0"
BGE_SCHEMA = "4f786df102a8"
MODEL = "gemini-3.8-flash"
KNOWLEDGE = "/api/v1/knowledge"
CLEAN_COUNTS = [2, 3, 3, 2, 2, 11, 0, 0, 0]
INDEXED_COUNTS = [10, 11, 11, 2, 2, 35, 8, 16, 0]
FINAL_COUNTS = [10, 11, 11, 2, 2, 37, 8, 16, 1]
ATLAS_READY = ["ready", "planning", None, None]
LEGACY_HEAD = "dfbab3fec9db047973120e4a0e9ae803ec01435c"
LEGACY_GAP = list(range(1, 9))
EMBEDDING_LIMIT, EMBEDDING_TEXT_LIMIT, PLANNING_LIMIT, OUTPUT_LIMIT = 30, 38, 4, 13_400
PLANNING_STEP = "single Atlas planning request"
INDEX_AUDIT = {"knowledge_version_linked": 8, "knowledge_index_claimed": 8, "knowledge_index_published": 8}
RESUME_FILES = {"backend/scripts/verify_m4.py", "backend/tests/test_verify_m4.py",
                "docs/m4-hosted-verification.md", "PROJECT_HANDOFF.md"}
# Tables, operations, and columns that this candidate is allowed to add.
VERSION_GRANTS = {("INSERT", key) for key in ("embedding_model", "embedding_dimensions", "embedding_format")} | {
    ("UPDATE", "is_active"),
}
CHUNK_GRANTS = {("SELECT", "")} | {("INSERT", key) for key in (
    "organization_id", "document_version_id", "ordinal", "page_start", "page_end", "section", "chunk_text", "embedding",
)}
BGE_CHUNK_GRANTS = CHUNK_GRANTS | {("INSERT", "embedding_bge")}
PLAN_GRANTS = {("SELECT", "")} | {("INSERT", key) for key in (
    "id", "organization_id", "initiation_id", "contract_revision_id", "revision_no", "schema_version", "plan",
    "validation_report", "validation_status", "created_by", "source",
)}
_API_FAILURE_CODES = SAFE_FAILURES | INDEX_ERRORS | PLAN_FAILURES | STAFFING_FAILURES | set(StorageFailure) | {
    "upload_key_required", "invalid_upload", "multipart_required", "invalid_document_title", "upload_busy",
    "upload_too_large", "upload_body_timeout", "document_link_unconfirmed", "processing_unconfirmed",
    "idempotency_conflict", "document_not_found", "knowledge_source_not_found", "knowledge_index_busy",
    "knowledge_search_busy", "knowledge_embedding_profile", "invalid_knowledge_chunks", "processing_claim_lost",
    "invalid_request", "request_body_timeout", "request_too_large", "application_access_denied", "not_found",
    "initiation_key_required", "invalid_initiation_input", "invalid_manager_inputs", "invalid_snapshot",
    "invalid_fact_edit", "ambiguous_fact_edit", "invalid_project_duration", "no_contract_change", "unresolved_contract_issue",
    "invalid_staffing_assignment", "clarification_value_unsupported", "email_contact_unavailable",
    "email_recipient_blocked", "email_reconciliation_invalid",
} | _CONFLICT | _UNAVAILABLE | _TIMED_OUT


def _stamp(path, receipt, **changes):
    for delay in (0.05, 0.1, 0.2, 0.4):
        try:
            _stamp_receipt(path, receipt, **changes)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)
    _stamp_receipt(path, receipt, **changes)


class ProviderBudget:
    """Count outgoing SDK HTTP requests, including any unexpected retry."""

    def __init__(self, interval: int, record=lambda **_counts: None, *, embeddings=0, embedding_texts=0,
                 generation_caps=(800, 4200, 4200, 4200), allow_embeddings=True,
                 embedding_limit=EMBEDDING_LIMIT, embedding_text_limit=EMBEDDING_TEXT_LIMIT,
                 max_batch=None) -> None:
        require(0 <= embeddings <= embedding_limit <= EMBEDDING_LIMIT
                and embeddings <= embedding_texts <= embedding_text_limit <= EMBEDDING_TEXT_LIMIT
                and embedding_texts <= 2 * embeddings, "Invalid carried-forward embedding budget.")
        require(max_batch in (None, 1, 2), "Invalid embedding batch limit.")
        self.embeddings = embeddings
        self.embedding_texts = embedding_texts
        self.embedding_limit = embedding_limit
        self.embedding_text_limit = embedding_text_limit
        self.max_batch = max_batch if max_batch is not None else (1 if embeddings else 2)
        require(len(generation_caps) <= PLANNING_LIMIT and sum(generation_caps) <= OUTPUT_LIMIT
                and all(cap > 0 for cap in generation_caps), "Invalid generation budget.")
        self.generation_caps = generation_caps
        self.allow_embeddings = allow_embeddings
        self.planning = 0
        self.output_ceiling = 0
        self.interval = interval
        self.next_at = time.monotonic() + interval if embeddings else 0.0
        self._lock = Lock()
        self._record = record

    def reserve(self, request) -> None:
        require(request.method == "POST" and request.url.scheme == "https"
                and request.url.host == "generativelanguage.googleapis.com",
                "Unexpected provider destination or method.")
        body = json.loads(request.content)
        path = request.url.path
        with self._lock:
            if path.endswith(f"/{MODEL}:generateContent"):
                cap = body.get("generationConfig", {}).get("maxOutputTokens")
                require(self.planning < len(self.generation_caps) and cap == self.generation_caps[self.planning],
                        "Planning request or output budget exceeded.")
                self.planning += 1
                self.output_ceiling += cap
            elif path.endswith((f"/{EMBEDDING_MODEL}:embedContent", f"/{EMBEDDING_MODEL}:batchEmbedContents")):
                entries = body.get("requests", [body])
                require(self.allow_embeddings and self.embeddings < self.embedding_limit and 1 <= len(entries) <= self.max_batch
                        and self.embedding_texts + len(entries) <= self.embedding_text_limit and
                        all(item.get("outputDimensionality") == EMBEDDING_DIMENSIONS for item in entries),
                        "Embedding request, batch size, or dimension budget exceeded.")
                self.embeddings += 1
                self.embedding_texts += len(entries)
            else:
                raise ManagerError("Unexpected Gemini model or operation.")
            self._record(embedding_requests=self.embeddings, embedding_texts=self.embedding_texts,
                         planning_requests=self.planning,
                         output_ceiling=self.output_ceiling)
            time.sleep(max(0, self.next_at - time.monotonic()))
            self.next_at = time.monotonic() + self.interval

    def hook(self, sdk) -> None:
        sdk._api_client._httpx_client.event_hooks["request"].append(self.reserve)


def _fingerprint(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _grants(db, table: str) -> list[list[str]]:
    return [list(row) for row in db.execute("""
        SELECT x.privilege_type, '', CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END, x.is_grantable
        FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) x
        WHERE c.oid=to_regclass(%(name)s) AND x.grantee<>c.relowner
        UNION ALL
        SELECT x.privilege_type, a.attname, CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,
               x.is_grantable
        FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid CROSS JOIN LATERAL aclexplode(a.attacl) x
        WHERE c.oid=to_regclass(%(name)s) AND x.grantee<>c.relowner
        ORDER BY 1,2,3,4
    """, {"name": f"clientlaunch.{table}"}).fetchall()]


class GrantMismatch(ManagerError):
    """An exact ACL comparison failed; only reviewed identifiers may be reported."""

    def __init__(self, message, table, expected, actual):
        super().__init__(message)
        roles = KNOWN_ROLES | {bootstrap.RUNTIME, bootstrap.MIGRATOR}
        columns = {column for _, column, _, _ in expected} | {""}
        if table == "document_chunks":
            columns.update(column for _, column in BGE_CHUNK_GRANTS)
        self.summary = {
            "table": f"clientlaunch.{table}",
            "expected": expected,
            "actual": [
                (privilege, column if column in columns else "<unreviewed column>",
                 role if role in roles else "<unreviewed role>", grantable)
                for privilege, column, role, grantable in actual
            ],
        }


def _require_runtime_grants(db, table, allowed, message):
    actual = [tuple(row) for row in _grants(db, table)]
    expected = [(privilege, column, bootstrap.RUNTIME, False) for privilege, column in sorted(allowed)]
    if Counter(actual) != Counter(expected):
        raise GrantMismatch(message, table, expected, actual)


def snapshot(db, atlas: dict, *, successor=None, extra_audits=(), in_read_only_transaction=False) -> dict:
    """Read table/role catalogs and the exact retained synthetic scope without provider calls."""
    with (nullcontext() if in_read_only_transaction else db.transaction(force_rollback=True)):
        if not in_read_only_transaction:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        revisions = db.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall()
        require(len(revisions) == 1 and revisions[0][0] in {PARENT, REVISION, successor},
                "Unexpected hosted Alembic revision.")
        revision = revisions[0][0]
        migrated = revision != PARENT
        require(db.execute("""
            SELECT current_setting('server_version_num')::int / 10000, n.nspname, e.extversion,
                   has_schema_privilege('clientlaunch_runtime',n.oid,'USAGE'),
                   has_schema_privilege('clientlaunch_migrator',n.oid,'USAGE')
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace WHERE e.extname='vector'
        """).fetchone() == (17, "extensions", "0.8.2", True, True),
                "PostgreSQL/pgvector identity or approved extensions USAGE prerequisite is missing.")
        require(db.execute("""
            SELECT count(*) FROM pg_roles r WHERE rolname IN ('clientlaunch_runtime','clientlaunch_migrator')
            AND rolcanlogin AND NOT (rolinherit OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
            AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
        """).fetchone() == (2,), "Business roles differ from the restricted baseline.")
        require(db.execute("""
            SELECT count(*) FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a
            WHERE d.defaclrole='clientlaunch_migrator'::regrole AND d.defaclobjtype='r'
            AND d.defaclnamespace IN (0,'clientlaunch'::regnamespace) AND a.grantee<>d.defaclrole
        """).fetchone() == (0,), "Migrator default table ACLs require separate review.")
        bucket = db.execute("""
            SELECT public,file_size_limit,allowed_mime_types FROM storage.buckets WHERE id=%s AND name=%s
        """, (BUCKET, BUCKET)).fetchone()
        require(bucket == (False, MAX_INPUT_BYTES, ["application/pdf"]), "The existing private PDF bucket differs.")
        require(db.execute("""
            SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='storage' AND c.relname IN ('buckets','objects') AND c.relrowsecurity
        """).fetchone() == (2,), "Storage RLS differs from the reviewed private bucket baseline.")
        require(db.execute("""
            SELECT NOT EXISTS (
                SELECT FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
                JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN pg_roles r
                CROSS JOIN LATERAL unnest(p.polroles) AS grantee(role_oid)
                WHERE n.nspname='storage' AND c.relname IN ('buckets','objects')
                AND r.rolname IN ('anon','authenticated')
                AND CASE WHEN grantee.role_oid=0 THEN true ELSE pg_has_role(r.oid,grantee.role_oid,'USAGE') END
            )
        """).fetchone() == (True,), "A browser role can use a Storage policy. Review configuration separately.")
        counts = list(db.execute("""
            SELECT (SELECT count(*) FROM clientlaunch.documents),
                   (SELECT count(*) FROM clientlaunch.document_versions),
                   (SELECT count(*) FROM storage.objects WHERE bucket_id=%s),
                   (SELECT count(*) FROM clientlaunch.initiations),
                   (SELECT count(*) FROM clientlaunch.contract_revisions),
                   (SELECT count(*) FROM clientlaunch.audit_events),
                   (SELECT count(*) FROM clientlaunch.document_versions WHERE kind='knowledge' AND is_active)
        """, (BUCKET,)).fetchone())
        counts.extend(db.execute("""
            SELECT (SELECT count(*) FROM clientlaunch.document_chunks),
                   (SELECT count(*) FROM clientlaunch.proposal_revisions)
        """).fetchone() if migrated else (0, 0))
        retained = db.execute("""
            SELECT
              (SELECT jsonb_agg(to_jsonb(d) ORDER BY id) FROM clientlaunch.documents d WHERE kind='sow'),
              (SELECT jsonb_agg(to_jsonb(v) ORDER BY id) FROM clientlaunch.document_versions v WHERE kind='sow'),
              (SELECT jsonb_agg(to_jsonb(c) ORDER BY id) FROM clientlaunch.contract_revisions c),
              (SELECT jsonb_agg(to_jsonb(o) ORDER BY o.name) FROM storage.objects o
               JOIN clientlaunch.document_versions v ON o.bucket_id=v.bucket AND o.name=v.object_key
               WHERE v.kind='sow'),
              (SELECT jsonb_agg(to_jsonb(a) ORDER BY id) FROM clientlaunch.audit_events a
               WHERE left(event_type,10)<>'knowledge_' AND left(event_type,9)<>'planning_'
               AND event_type<>ALL(%s::text[])),
              (SELECT jsonb_agg(to_jsonb(b) ORDER BY id) FROM clientlaunch.initiations b WHERE id<>%s),
              (SELECT jsonb_agg(to_jsonb(p) ORDER BY c.oid,p.policyname) FROM pg_policies p
               JOIN pg_class c ON c.relname=p.tablename JOIN pg_namespace n ON n.oid=c.relnamespace
               AND n.nspname=p.schemaname WHERE p.schemaname='storage'),
              (SELECT nspacl::text FROM pg_namespace WHERE nspname='extensions')
        """, (list(extra_audits), UUID(atlas["initiation_id"]))).fetchone()
        row = db.execute("""
            SELECT i.workflow_status,i.stage,i.pending_action,i.advance_id,r.id,r.revision_no
            FROM clientlaunch.initiations i JOIN LATERAL (
                SELECT id,revision_no FROM clientlaunch.contract_revisions WHERE organization_id=i.organization_id
                AND initiation_id=i.id ORDER BY revision_no DESC LIMIT 1
            ) r ON true
            WHERE i.id=%s AND i.client_id=%s AND i.sow_version_id=%s
            AND EXISTS (SELECT FROM clientlaunch.audit_events a WHERE a.organization_id=i.organization_id
                        AND a.initiation_id=i.id AND a.event_type='contract_confirmed' AND a.result='success'
                        AND a.actor_kind='manager' AND a.object_type='contract_revision' AND a.object_id=r.id)
        """, (UUID(atlas["initiation_id"]), CLIENT_ID, UUID(atlas["version_id"]))).fetchone()
        require(row is not None and row[4:] == (UUID(atlas["corrected_revision_id"]), 2),
                "The expected Atlas confirmation or exact revision changed.")
        versions = _grants(db, "document_versions")
        if migrated:
            chunk_grants = BGE_CHUNK_GRANTS if revision == BGE_SCHEMA else CHUNK_GRANTS
            for table, allowed in (("document_chunks", chunk_grants), ("proposal_revisions", PLAN_GRANTS)):
                _require_runtime_grants(db, table, allowed,
                                        "A candidate table does not have the exact reviewed grants.")
        else:
            require(db.execute("""
                SELECT to_regclass('clientlaunch.document_chunks'),to_regclass('clientlaunch.proposal_revisions')
            """).fetchone() == (None, None), "Candidate relations exist at the parent revision.")
        return {"counts": counts, "retained": _fingerprint(retained), "version_grants": versions,
                "atlas_state": [str(value) if isinstance(value, UUID) else value for value in row[:4]],
                "revision": revision}


def _verified_migration(observed: dict, baseline: dict, *, revision=REVISION) -> None:
    expected = baseline["version_grants"] + [[operation, column, bootstrap.RUNTIME, False]
                                              for operation, column in VERSION_GRANTS]
    require(observed["revision"] == revision and observed["retained"] == baseline["retained"]
            and sorted(observed["version_grants"]) == sorted(expected),
            "Hosted revision, existing records, or added version grants differ.")


async def _request(http, method, path, status=200, *, operation="M4 endpoint", **kwargs):
    async with asyncio.timeout(600):
        response = await http.request(method, path, **kwargs)
    allowed = status if isinstance(status, tuple) else (status,)
    if response.status_code not in allowed:
        code = _api_failure_code(response)
        detail = f" ({code})" if code else ""
        raise ManagerError(f"{operation} returned HTTP {response.status_code}{detail}, expected {status}.")
    require(response.headers.get("cache-control") == "no-store", f"{operation} did not return Cache-Control: no-store.")
    return response


def _api_failure_code(response: httpx.Response) -> str | None:
    if len(response.content) > 4096:
        return None
    try:
        payload = response.json()
    except (ValueError, RecursionError):
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) and code in _API_FAILURE_CODES else None


def _check_planning_failure(saved: PlanningStatus, revision_id: UUID, *, attempt=1) -> None:
    if saved.stage == "planning" and saved.workflow_status == "failed" and saved.plan is None:
        require(saved.contract_revision_id == revision_id and saved.attempts == attempt and saved.advance_id is None,
                "The failed Atlas planning status differs from the requested revision or attempt.")
        code = saved.error_code if saved.error_code in PLAN_FAILURES else "unclassified"
        raise ManagerError(f"Atlas planning attempt {attempt} failed ({code}). Inspect the audit outcome before any retry.")


async def _verify_plan(http, path: str, revision, allowed: set[str], *, attempt=1) -> str:
    saved = PlanningStatus.model_validate_json((await _request(http, "GET", f"{path}/planning")).content)
    _check_planning_failure(saved, revision.id, attempt=attempt)
    require(saved.plan is not None and saved.contract_revision_id == revision.id
            and saved.stage == "staffing" and saved.workflow_status == "ready"
            and saved.attempts == attempt and saved.plan.revision_no == 1 and saved.plan.contract_revision_id == revision.id,
            "The stored draft is missing or bound to a different contract or attempt.")
    plan = saved.plan
    require(plan.draft.bounds == revision.facts.bounds and plan.draft.timeline == revision.facts.timeline
            and all(plan.validation.coverage.get(item.id) for item in revision.facts.facts
                    if item.kind == "deliverables" and item.state == "stated"),
            "Atlas contract coverage or canonical dates and thresholds differ.")
    for source in plan.draft.sources:
        passage = (await _request(http, "GET", f"{KNOWLEDGE}/chunks/{source.chunk_id}")).json()
        require(str(source.version_id) in allowed and all(passage.get(key) == value for key, value in
                source.model_dump(mode="json").items()), "Persisted citation differs from the reviewed corpus.")
    return str(plan.id)


def _audit_counts(db):
    return dict(db.execute("""
        SELECT event_type,count(*) FROM clientlaunch.audit_events
        WHERE left(event_type,10)='knowledge_' OR left(event_type,9)='planning_' GROUP BY event_type
    """).fetchall())


def _checked_corpus(db, atlas, versions, *, planned=False, planning_audit=None, historical=False,
                    profile=(EMBEDDING_MODEL, EMBEDDING_DIMENSIONS, EMBEDDING_FORMAT), version_no=1,
                    check_audit=True) -> dict[str, dict]:
    fixtures = {}
    for key, (title, _) in CORPUS.items():
        pdf = knowledge_pdf(key)
        fixtures[sha256(pdf).hexdigest()] = (title, len(pdf), chunk_pdf(parse_pdf(pdf)))
    require(len(versions) == len(fixtures) == 8 and {values[2] for values in versions.values()} == fixtures.keys(),
            "The receipt does not identify the eight reviewed PDFs.")
    rows = db.execute("""
        SELECT v.id::text,v.document_id::text,v.object_key,v.sha256,d.title,v.version_no,v.page_count,v.byte_size,
               c.id::text,c.ordinal,c.page_start,c.page_end,c.section,c.chunk_text
        FROM clientlaunch.initiations i
        JOIN clientlaunch.documents d ON d.organization_id=i.organization_id AND d.kind='knowledge'
        JOIN clientlaunch.document_versions v ON (v.organization_id,v.document_id,v.kind)=(d.organization_id,d.id,d.kind)
        JOIN clientlaunch.document_chunks c ON (c.organization_id,c.document_version_id,c.kind)=(v.organization_id,v.id,v.kind)
        JOIN storage.objects o ON o.bucket_id=v.bucket AND o.name=v.object_key
        WHERE i.id=%s AND d.archived_at IS NULL AND (v.is_active OR %s) AND v.status='indexed' AND v.bucket=%s
          AND (v.embedding_model,v.embedding_dimensions,v.embedding_format)=(%s,%s,%s)
          AND v.object_key=(i.organization_id::text || '/' || d.id::text || '/' || v.id::text || '.pdf')
    """, (UUID(atlas["initiation_id"]), historical, BUCKET, *profile)).fetchall()
    require(len(rows) == 16 and {row[0]: list(row[1:4]) for row in rows} == versions,
            "The private object and indexed-chunk identities differ.")
    passages = {}
    for version, document, _, digest, title, number, pages, size, chunk_id, ordinal, start, end, section, content in rows:
        expected_title, expected_size, chunks = fixtures[digest]
        require((title, number, pages, size) == (expected_title, version_no, 2, expected_size) and len(chunks) == 2
                and 1 <= ordinal <= 2, "The indexed document metadata differs from the reviewed fixture.")
        chunk = chunks[ordinal - 1]
        require((start, end, section, content) == (chunk.page, chunk.page, chunk.section, chunk.text),
                "The indexed passage differs from the reviewed fixture.")
        passages[chunk_id] = KnowledgePassage(chunk_id=chunk_id, document_id=document, version_id=version,
                                              version_no=number, title=title, page_start=start, page_end=end,
                                              section=section, text=content).model_dump(mode="json")
    require(len(passages) == 16 and len({(row[0], row[9]) for row in rows}) == 16,
            "The corpus does not contain two distinct passages per reviewed version.")
    expected_audit = INDEX_AUDIT | (planning_audit if planning_audit is not None
                                   else {"planning_claimed": 1, "planning_published": 1} if planned else {})
    if check_audit:
        require(_audit_counts(db) == expected_audit, "Persisted M4 audit events differ from the authorized cycle.")
    return passages


@asynccontextmanager
async def _authenticated_window(settings, operator, atlas):
    from app.main import create_app

    manager_row = operator.execute("""
        SELECT p.auth_user_id,p.id,p.organization_id,p.display_name,o.name FROM clientlaunch.profiles p
        JOIN clientlaunch.initiations i ON i.organization_id=p.organization_id
        JOIN clientlaunch.organizations o ON o.id=p.organization_id
        WHERE i.id=%s AND p.role='manager' AND p.is_active AND p.auth_user_id IS NOT NULL AND o.is_active
    """, (UUID(atlas["initiation_id"]),)).fetchall()
    require(len(manager_row) == 1, "Expected exactly one eligible manager in the retained organization.")
    subject, profile, org, name, organization = manager_row[0]
    manager = ManagerContext(subject, profile, org, name, "manager", organization)
    app = create_app(settings)
    token = await sign_in(settings, subject, *prompt_login())
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://in-process", headers={"Authorization": f"Bearer {token}"}, trust_env=False,
    ) as http:
        initiation = f"/api/v1/initiations/{atlas['initiation_id']}"
        revision = await _revision(http, initiation, UUID(atlas["corrected_revision_id"]))
        evaluation = evaluate_atlas(revision.facts, corrected=True)
        require(evaluation.matched == evaluation.expected == 19 and not evaluation.unexpected_count,
                "The saved Atlas revision differs from the approved synthetic contract.")
        yield http, initiation, revision, manager


@contextmanager
def _hook_provider(budget):
    def build_model(*args, **kwargs):
        model = create_gemini_model(*args, **kwargs)
        budget.hook(model.client)
        return model

    def build_embedder(*args, **kwargs):
        embedder = create_gemini_embeddings(*args, **kwargs)
        budget.hook(embedder.client.client)
        return embedder

    with patch("app.planning_processing.create_gemini_model", build_model), patch(
        "app.knowledge.create_gemini_embeddings", build_embedder,
    ):
        yield


def _ranked_sections(rankings, passages):
    sections = {}
    for number, chunk_ids in rankings.items():
        require(isinstance(chunk_ids, list) and len(chunk_ids) == len(set(chunk_ids)) == 4
                and all(chunk_id in passages for chunk_id in chunk_ids), "A saved ranking differs from the reviewed corpus.")
        sections[number] = [passages[chunk_id]["section"] for chunk_id in chunk_ids]
    return sections


async def _collect_rankings(http, path, receipt, budget, passages, first_case):
    rankings = receipt.get("retrieval_rankings", {}).copy()
    _ranked_sections(rankings, passages)
    for index, (query, _) in enumerate(RETRIEVAL_CASES[first_case - 1:], first_case):
        case = str(index)
        if case in rankings:
            continue
        before = (budget.embeddings, budget.embedding_texts) if budget is not None else None
        _stamp(path, receipt, step=f"retrieval {case}")
        hits = (await _request(http, "POST", f"{KNOWLEDGE}/search", json={"query": query, "top_k": 4})).json()
        require(isinstance(hits, list) and len(hits) == 4
                and len({hit["chunk_id"] for hit in hits}) == 4
                and all((passage := passages.get(hit["chunk_id"])) is not None
                        and all(hit.get(key) == value for key, value in passage.items()) for hit in hits),
                "Search returned a source outside the exact reviewed corpus or the wrong result count.")
        if before is not None:
            require((budget.embeddings, budget.embedding_texts) == (before[0] + 1, before[1] + 1),
                    "Search did not use exactly one query embedding.")
        rankings[case] = [hit["chunk_id"] for hit in hits]
        _stamp(path, receipt, step=None, retrieval_rankings=rankings)
    return _ranked_sections(rankings, passages)


def _evaluate_rankings(sections, first_case):
    require(len(RETRIEVAL_CASES) == 18 and set(sections) == {str(case) for case in range(first_case, 19)},
            "The saved evaluation does not cover the requested cases.")
    hits = 0
    for index, (_, expected) in enumerate(RETRIEVAL_CASES[first_case - 1:], first_case):
        labels = sections[str(index)]
        if expected is None:
            print(f"No-answer case {index}, ranked sections for review: {json.dumps(labels)}")
        else:
            hits += int(expected in labels)
    return hits


async def _execute_plan(http, initiation, revision, path, receipt, budget):
    saved = PlanningStatus.model_validate_json((await _request(http, "GET", f"{initiation}/planning")).content)
    require(saved.available and saved.plan is None and saved.attempts == 0 and saved.advance_id is None
            and saved.contract_revision_id == revision.id and saved.stage == "planning" and saved.workflow_status == "ready",
            "Atlas planning is no longer ready for its first attempt on the confirmed revision.")
    before = budget.embeddings
    _stamp(path, receipt, step=PLANNING_STEP)
    response = await _request(http, "POST", f"{initiation}/planning",
                              json={"expected_revision_id": str(revision.id), "expected_attempt": 0})
    _check_planning_failure(PlanningStatus.model_validate_json(response.content), revision.id)
    plan = await _verify_plan(http, initiation, revision, set(receipt["versions"]))
    require(budget.embeddings > before and budget.planning >= 2, "The observed provider requests differ from the window.")
    _stamp(path, receipt, phase="exercised", step=None, plan_id=plan)
    print(f"Reserved {budget.embeddings} embedding requests ({budget.embedding_texts} texts) and {budget.planning} planning calls.")


async def exercise(settings, operator, atlas, path, receipt, interval):
    fixtures = [(title, knowledge_pdf(key)) for key, (title, _) in CORPUS.items()]
    require(len(fixtures) == 8 and all(len(chunk_pdf(parse_pdf(pdf))) == 2 for _, pdf in fixtures)
            and len(RETRIEVAL_CASES) == 18, "The fixture set exceeds the reviewed window.")
    budget = ProviderBudget(interval, lambda **counts: _stamp(path, receipt, **counts))
    async with _authenticated_window(settings, operator, atlas) as (http, initiation, revision, manager):
        versions = {}
        _stamp(path, receipt, phase="exercising", step="starting uploads", versions=versions)
        with _hook_provider(budget):
            for number, (title, pdf) in enumerate(fixtures, 1):
                nonce = uuid4()
                intent = upload_identity(manager, nonce, None, title, pdf, knowledge=True)
                document = str(intent.object.document_id)
                version = str(intent.object.version_id)
                versions[version] = [document, intent.object.key, intent.sha256]
                _stamp(path, receipt, step=f"upload {number}", versions=versions)
                payload = (await _request(http, "POST", KNOWLEDGE, 201, headers={"Idempotency-Key": str(nonce)},
                                          data={"title": title}, files={"file": ("knowledge.pdf", pdf, "application/pdf")})).json()
                require(payload["document_id"] == document and payload["version"]["id"] == version,
                        "The upload returned an unexpected document version.")
                _stamp(path, receipt, step=f"index {number}")
                result = (await _request(http, "POST", f"{KNOWLEDGE}/{document}/versions/{version}/index", json={
                    "observed_at": payload["version"]["updated_at"], "expected_active_id": None, "recover": False,
                })).json()
                require(result["status"] == "indexed" and result["is_active"] and result["page_count"] == 2,
                        "A knowledge index did not publish.")
                require(budget.embeddings == number, "Indexing did not use exactly one embedding batch per PDF.")
            with operator.transaction(force_rollback=True):
                operator.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                passages = _checked_corpus(operator, atlas, versions)
            score = _evaluate_rankings(await _collect_rankings(http, path, receipt, budget, passages, 1), 1)
            print(f"Top-four labeled retrieval: {score}/16. Two no-answer cases require relevance review.")
            require(score >= 13, "The labeled top-four retrieval target was not met.")
            _stamp(path, receipt, retrieval_hits=score)
            await _execute_plan(http, initiation, revision, path, receipt, budget)


def _resume_state(receipt, head):
    require(receipt.get("phase") == "exercising" and receipt.get("step") != PLANNING_STEP
            and "plan_id" not in receipt and receipt.get("planning_requests") == receipt.get("output_ceiling") == 0,
            "Resume is limited to retrieval progress before any Atlas planning request.")
    if "resume_head" not in receipt:
        require(receipt.get("step") == "retrieval 8" and receipt.get("embedding_requests") == 16
                and not any(key in receipt for key in ("embedding_texts", "legacy_retrieval_gap", "retrieval_rankings",
                                                       "legacy_pending_step", "retrieval_hits", "retrieval_evaluation")),
                "The receipt does not match the interrupted legacy retrieval 8 run.")
        # Eight two-text indexing batches and eight single-query reservations, including the uncertain case.
        return 16, 24

    rankings = receipt.get("retrieval_rankings", {})
    next_case = 9 + len(rankings)
    require(receipt["resume_head"] == head and receipt.get("legacy_retrieval_gap") == LEGACY_GAP
            and receipt.get("legacy_pending_step") == "retrieval 8"
            and len(rankings) <= 10 and set(rankings) == {str(case) for case in range(9, next_case)}
            and (receipt.get("step") is None or next_case <= 18 and receipt["step"] == f"retrieval {next_case}"),
            "The resumed retrieval checkpoint is inconsistent.")
    used = 16 + len(rankings), 24 + len(rankings)
    require((receipt.get("embedding_requests"), receipt.get("embedding_texts")) == used,
            "A later retrieval was already reserved without a saved ranking. Inspect before any further replay.")
    return used


def _resume_corpus(operator, atlas, receipt, observed):
    _verified_migration(observed, receipt["baseline"])
    require(observed["counts"] == INDEXED_COUNTS and observed["atlas_state"] == ATLAS_READY,
            "Resume requires the exact indexed corpus and Atlas ready for its first planning attempt.")
    with operator.transaction(force_rollback=True):
        operator.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return _checked_corpus(operator, atlas, receipt["versions"])


async def resume(settings, operator, atlas, path, receipt, head, interval, passages, used):
    budget = ProviderBudget(interval, lambda **counts: _stamp(path, receipt, **counts),
                            embeddings=used[0], embedding_texts=used[1])
    async with _authenticated_window(settings, operator, atlas) as (http, initiation, revision, _):
        if "resume_head" not in receipt:
            _stamp(path, receipt, resume_head=head, legacy_retrieval_gap=LEGACY_GAP, step=None,
                   legacy_pending_step=receipt["step"], embedding_texts=budget.embedding_texts, retrieval_rankings={})
        with _hook_provider(budget):
            score = _evaluate_rankings(await _collect_rankings(http, path, receipt, budget, passages, 9), 9)
            maximum = score + len(LEGACY_GAP)
            result = "inconclusive" if maximum >= 13 else "below target"
            evaluation = {"observed_hits": score, "observed_answerable": 8, "full_score": result,
                          "minimum_hits": score, "maximum_hits": maximum}
            _stamp(path, receipt, retrieval_evaluation=evaluation)
            print(f"Top-four labeled retrieval: {score}/8 observed. Full 13/16 result: {result} (cases 1-8 unscored).")
            require(score >= 7, "The observed top-four retrieval threshold (7/8) was not met. Planning was not started.")
            require(_resume_corpus(operator, atlas, receipt, snapshot(operator, atlas)) == passages,
                    "The exact corpus changed during the resumed evaluation.")
            await _execute_plan(http, initiation, revision, path, receipt, budget)


def _git(*arguments):
    return subprocess.run(["git", *arguments], cwd=REPO, check=True, capture_output=True, text=True, timeout=5).stdout.strip()


def _checkout() -> str:
    require(not _git("status", "--porcelain"), "Use the clean M4 commit that passed pinned CI.")
    _git("check-ignore", "--", ".cache/m4-hosted-verification/state.json")
    return _git("rev-parse", "HEAD")


def _reviewed_receipt(receipt, head, target, phase, resume_from):
    require(receipt.get("target") == target, "The reviewed M4 receipt target differs.")
    if phase == "resume":
        require(receipt.get("head") == resume_from == LEGACY_HEAD and head != LEGACY_HEAD
                and receipt.get("resume_head", head) == head, "Resume requires the reviewed successor to the legacy M4 checkout.")
        try:
            _git("merge-base", "--is-ancestor", LEGACY_HEAD, head)
        except subprocess.CalledProcessError:
            raise ManagerError("The resume checkout does not descend from the reviewed legacy commit.") from None
        changed = set(_git("diff", "--name-only", "--no-renames", LEGACY_HEAD, head).splitlines())
        require("backend/scripts/verify_m4.py" in changed and changed <= RESUME_FILES,
                "The reviewed successor contains changes outside the M4 resume files.")
    else:
        require(receipt.get("head") == head or phase == "inspect" and receipt.get("head") == LEGACY_HEAD
                and receipt.get("resume_head") == head, "The reviewed M4 receipt checkout differs.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--target", required=True, choices=(TARGET,))
    parser.add_argument("--phase", required=True, choices=("preflight", "apply", "postflight", "exercise", "resume", "inspect"))
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--confirm-pinned-ci", action="store_true")
    parser.add_argument("--confirm-free-tier", action="store_true")
    parser.add_argument("--apply-approved", action="store_true")
    parser.add_argument("--provider-interval-seconds", type=int)
    parser.add_argument("--resume-from", choices=(LEGACY_HEAD,))
    parser.add_argument("--confirm-legacy-retrieval-gap", action="store_true")
    args = parser.parse_args(argv)
    if not args.confirm_live or args.apply_approved != (args.phase == "apply"):
        parser.error("Explicit hosted approval is required. Only apply accepts --apply-approved, which it requires.")
    if args.phase == "preflight" and not (args.confirm_pinned_ci and args.confirm_free_tier):
        parser.error("Preflight requires confirmed pinned CI and project-specific Gemini Free-tier capacity.")
    if args.phase == "resume":
        if not (args.resume_from and args.confirm_legacy_retrieval_gap and args.confirm_pinned_ci):
            parser.error("Resume requires the source SHA, reviewed successor CI, and explicit legacy evidence-gap approval.")
    elif args.resume_from or args.confirm_legacy_retrieval_gap:
        parser.error("Only resume accepts --resume-from and --confirm-legacy-retrieval-gap.")
    if args.phase in ("exercise", "resume") and (
        not args.confirm_free_tier or not 1 <= (args.provider_interval_seconds or 0) <= 60
    ):
        parser.error("Exercise and resume require --confirm-free-tier and project-appropriate pacing from 1 to 60 seconds.")
    try:
        head = _checkout()
        original = bootstrap.private_env()
        config = target_config(args.target)
        settings = verified_runtime_settings(args.target)
        local = Settings(_env_file=REPO / ".env")
        if args.phase in ("preflight", "exercise", "resume"):
            require(local.planning_model == MODEL and (local.gemini_embedding_model, local.gemini_embedding_dimensions) ==
                    (EMBEDDING_MODEL, EMBEDDING_DIMENSIONS), "Configure the exact approved local planning and embedding models.")
            require(require_gemini_api_key(local).get_secret_value() == config.get("CLIENTLAUNCH_GEMINI_API_KEY"),
                    "The effective Gemini key must come from the reviewed root configuration.")
        settings = settings.model_copy(update={"generation_provider": "gemini", "groq_api_key": None,
                                               "planning_model": MODEL, "gemini_api_key": local.gemini_api_key,
                                               "supabase_secret_key": SecretStr(config.get("CLIENTLAUNCH_SUPABASE_SECRET_KEY") or ""),
                                               "langsmith_tracing": False})
        windows = REPO / ".cache"
        path = windows / "m4-hosted-verification" / args.target / "state.json"
        prior = windows / "m3-atlas-verification" / args.target / "state.json"
        require(path.resolve().is_relative_to(windows) and not path.is_symlink(), "The M4 receipt path is unsafe.")
        atlas = json.loads(prior.read_text(encoding="utf-8"))
        require(atlas.get("target") == args.target and atlas.get("pending") is None
                and atlas.get("recovery_state") == ["failed", "contract", "extraction_attempts_exhausted"],
                "The completed M3 Atlas receipt is required.")
        receipt = {} if args.phase == "preflight" else json.loads(path.read_text(encoding="utf-8"))
        if args.phase == "preflight":
            require(not path.exists(), "An M4 receipt already exists.")
        else:
            _reviewed_receipt(receipt, head, args.target, args.phase, args.resume_from)
        params = operator_parameters(args.target, settings)
        roles = bootstrap.custom_connections(params, config)
        migration = business_database_url(local, purpose="migration")
        approved = roles[bootstrap.MIGRATOR]
        require((migration.username, migration.host, migration.password, migration.query["sslrootcert"]) ==
                (approved["user"], approved["host"], approved["password"], approved["sslrootcert"]),
                "The effective migrator URL differs from the reviewed target.")
        os.chdir(REPO)
        with bootstrap.connect(params) as operator:
            bootstrap.verify_session(operator, params, "postgres")
            for role in (bootstrap.MIGRATOR, bootstrap.RUNTIME):
                with bootstrap.connect(roles[role]) as db, db.transaction(force_rollback=True):
                    db.execute("SET TRANSACTION READ ONLY")
                    bootstrap.verify_session(db, roles[role], role)
            if args.phase in ("apply", "postflight", "exercise", "resume"):
                require(operator.execute("SELECT pg_try_advisory_lock(hashtextextended('clientlaunch:m4:window',0))")
                        .fetchone() == (True,), "Another M4 phase holds the verification lock.")
                require(json.loads(path.read_text(encoding="utf-8")) == receipt,
                        "The M4 receipt changed while acquiring the verification lock. Use --phase inspect first.")
            observed = snapshot(operator, atlas)
            with bootstrap.connect(roles[bootstrap.RUNTIME]) as db, db.transaction(force_rollback=True):
                db.execute("SET TRANSACTION READ ONLY")
                require(db.execute("SELECT 1 - ('[1,0]'::extensions.vector "
                                   "OPERATOR(extensions.<=>) '[1,0]'::extensions.vector)").fetchone() == (1.0,),
                        "The runtime cannot use exact cosine retrieval.")
            require(bootstrap.private_env() == original, "The root configuration changed during preflight.")
            if args.phase in ("postflight", "exercise"):
                require(receipt["phase"] not in ("exercising", "exercised", "complete"),
                        "An M4 exercise already started. Use --phase inspect before any replay.")
            if args.phase == "preflight":
                require(observed["revision"] == PARENT and observed["counts"] == CLEAN_COUNTS
                        and observed["atlas_state"] == ATLAS_READY,
                        "The retained M3 baseline differs from the reviewed window.")
                path.parent.mkdir(parents=True, exist_ok=False)
                _stamp(path, receipt, head=head, target=args.target, phase="preflight", baseline=observed)
            elif args.phase == "apply":
                require(receipt["phase"] == "preflight" and observed == receipt["baseline"],
                        "The current state does not match the reviewed read-only preflight.")
                _stamp(path, receipt, phase="applying")
                command.upgrade(Config("backend/alembic.ini", cmd_opts=Namespace(
                    x=[f"target={args.target}", "apply=true"])), REVISION)
                _stamp(path, receipt, phase="applied")
            elif args.phase == "postflight":
                require(receipt["phase"] in ("applying", "applied", "verified"), "No reviewed migration attempt exists.")
                _verified_migration(observed, receipt["baseline"])
                require(observed["counts"] == CLEAN_COUNTS and observed["atlas_state"] == ATLAS_READY,
                        "Postflight inventory differs.")
                if receipt["phase"] != "verified":
                    _stamp(path, receipt, phase="verified")
            elif args.phase == "exercise":
                _verified_migration(observed, receipt["baseline"])
                require(receipt["phase"] == "verified" and receipt.get("step") is None
                        and not receipt.get("versions") and observed["counts"] == CLEAN_COUNTS
                        and observed["atlas_state"] == ATLAS_READY,
                        "Exercise requires a successful postflight and an untouched corpus.")
                supabase_api_key(settings, admin=True)
                asyncio.run(exercise(settings, operator, atlas, path, receipt, args.provider_interval_seconds))
                _final_check(operator, atlas, receipt)
                _stamp(path, receipt, phase="complete")
            elif args.phase == "resume":
                used = _resume_state(receipt, head)
                passages = _resume_corpus(operator, atlas, receipt, observed)
                asyncio.run(resume(settings, operator, atlas, path, receipt, head, args.provider_interval_seconds,
                                   passages, used))
                _final_check(operator, atlas, receipt)
                _stamp(path, receipt, phase="complete")
            else:
                print(f"Revision {observed['revision']}, receipt phase {receipt['phase']}, "
                      f"pending step {receipt.get('step')}, inventory {observed['counts']}.")
                if receipt["phase"] in ("exercised", "complete"):
                    _final_check(operator, atlas, receipt)
                if "retrieval_evaluation" in receipt:
                    evaluation = receipt["retrieval_evaluation"]
                    print(f"Observed top-four score {evaluation['observed_hits']}/{evaluation['observed_answerable']}. "
                          f"Full hosted retrieval result: {evaluation['full_score']}.")
                if "embedding_requests" in receipt:
                    print(f"Reserved embedding requests {receipt['embedding_requests']}, "
                          f"planning requests {receipt['planning_requests']}, output ceiling {receipt['output_ceiling']}.")
        print(f"M4 {args.phase} finished.")
        return 0
    except ManagerError as error:
        print(str(error))
    except Exception:
        print("M4 phase stopped. Preserve the ignored receipt and inspect the saved state before any replay.")
    return 1


def _final_check(operator, atlas, receipt):
    observed = snapshot(operator, atlas)
    _verified_migration(observed, receipt["baseline"])
    require(observed["counts"] == FINAL_COUNTS and observed["atlas_state"] == ["ready", "staffing", None, None],
            "The final hosted inventory differs from the approved window.")
    with operator.transaction(force_rollback=True):
        operator.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _checked_corpus(operator, atlas, receipt["versions"], planned=True)
        require(operator.execute("""
            SELECT id::text,contract_revision_id::text,revision_no,validation_status
            FROM clientlaunch.proposal_revisions WHERE initiation_id=%s
        """, (UUID(atlas["initiation_id"]),)).fetchall() ==
                [(receipt["plan_id"], atlas["corrected_revision_id"], 1, "valid")],
                "The persisted Atlas draft identity differs.")
        expected, matched = operator.execute("""
            SELECT count(*), count(c.id)
            FROM clientlaunch.proposal_revisions p
            CROSS JOIN LATERAL jsonb_array_elements(p.plan->'sources') AS source(value)
            LEFT JOIN clientlaunch.document_chunks c ON c.organization_id=p.organization_id
              AND c.id=(value->>'chunk_id')::uuid AND c.document_version_id=(value->>'version_id')::uuid
              AND c.page_start=(value->>'page_start')::integer AND c.page_end=(value->>'page_end')::integer
              AND c.section IS NOT DISTINCT FROM value->>'section'
            WHERE p.id=%s
        """, (UUID(receipt["plan_id"]),)).fetchone()
        require(expected > 0 and expected == matched, "Persisted citations do not match the scoped chunks.")
    print("Final inventory and exact draft verified. Review semantic citation support in the workspace.")


if __name__ == "__main__":
    raise SystemExit(main())
