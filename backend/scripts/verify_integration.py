"""Continue the retained synthetic Atlas initiation in separately approved Groq phases."""

import argparse
import asyncio
import json
import time
from contextlib import ExitStack
from datetime import date
from hashlib import sha256
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4, uuid5

import httpx

from app.allocation import GROQ_ASSIGNMENT_TOKENS, GROQ_TOOL_TOKENS as ALLOCATION_TOOL_CAP
from app.api.initiations import InitiationDetail, InitiationStatus
from app.communication import GROQ_PRESENTATION_TOKENS, OnboardingReport, Presentation, onboarding_report
from app.contract_analysis.review import Correction, correct_snapshot, validate_review_snapshot
from app.contract_analysis.schemas import AnalysisSuccess, ManagerInputsV1, Quotation, TrustedSourceV1
from app.contract_analysis.workflow import GROQ_EXTRACTION_TOKENS
from app.core.config import Settings
from app.db.clarification_records import ClarificationStatus, SavedQuestion
from app.db.communication_records import CommunicationStatus, EmailDelivery, EmailDraft
from app.db.contract_execution import MAX_EXTRACTION_ATTEMPTS, SAFE_FAILURES
from app.db.contract_records import RevisionSnapshot, _INITIATION_NAMESPACE
from app.db.document_records import DocumentError
from app.db.email_delivery import EmailDecision
from app.db.planning_records import MAX_PLANNING_ATTEMPTS, PLAN_FAILURES, PlanningStatus
from app.db.project_records import DecisionResult, ProjectDetail
from app.db.staffing_records import STAFFING_FAILURES, StaffedProposal, StaffingStatus
from app.integrations.brevo import BrevoValidationError, _mailbox, prepare_transactional_email
from app.integrations.groq import MODEL, URL as GROQ_URL, GroqGeneration
from app.integrations.supabase import SupabaseConfigurationError, supabase_api_key
from app.knowledge import knowledge_embedder
from app.pdf_parser import parse_pdf
from app.planning import GROQ_DRAFT_TOKENS, GROQ_SEARCHES, MAX_REPAIRS, GROQ_TOOL_TOKENS as PLANNING_TOOL_CAP
from backend.scripts import verify_m4 as m4
from backend.scripts import verify_m5 as m5
from backend.scripts.integration_knowledge import current_index, reindex, verify_schema as verify_bge_schema
from backend.scripts.atlas_evaluation import CLIENT, evaluation_summary
from backend.scripts.contract_analysis_evaluation import verify_evidence
from backend.scripts.document_upload_inspection import verify_runtime_tls
from backend.scripts.synthetic_sows import atlas_sow
from backend.scripts.verify_m4 import BGE_SCHEMA

M6 = "e31a9d4726bf"
BEFORE = [10, 11, 11, 2, 2, 39, 8, 16, 0]
FAILED_INVENTORY = [10, 11, 11, 3, 2, 42, 8, 16, 0]
EXHAUSTED_INVENTORY = [10, 11, 11, 3, 4, 52, 8, 16, 0]
HISTORICAL_HEAD = "99efee9913312c65f8cf22f2d679e1d6ffbf7f9a"
GROQ_BASE = "6267ea29848ad2dae0a31ebb20a40ae3515d9c18"
CLARIFICATION_BASE = "3a841415ede01eb1071dc769c4bbe4b55497649d"
PLANNING_BASE = "67ae687e0243a11bff78232df5e2663cdd5aae63"
EXHAUSTED_BASE = "4881abc20f1d256c8b52b533a4f7a002492355df"
STABILIZATION_BASE = "2284981625ff551328427cc37b72e4e87165328b"
DRAFT_BUDGET_BASE = "592250cd52a6e4e020ad73c0424d2342848dd242"
GROQ_INTERVAL = 61
OPERATION_TOKEN_BUDGET = 7500
PRIOR_AUDIT = {"planning_claimed": 2, "planning_failed": 2}
ENVELOPES = {
    "extract-retry": (GROQ_EXTRACTION_TOKENS,),
    "fresh-extract": (GROQ_EXTRACTION_TOKENS,),
    "plan": (PLANNING_TOOL_CAP,) + (GROQ_DRAFT_TOKENS,) * (1 + MAX_REPAIRS),
    "allocate": (ALLOCATION_TOOL_CAP, ALLOCATION_TOOL_CAP, GROQ_ASSIGNMENT_TOKENS),
    "draft-email": (GROQ_PRESENTATION_TOKENS,),
}
ORDER = (
    "extract-retry", "clarify", "retrieve", "plan", "allocate",
    "approve-project", "draft-email", "approve-email", "send-email", "confirm-delivery", "final",
)
REPORT_PHASES = {"inspect", "preflight"}
READ_ONLY = REPORT_PHASES | {"reconcile-fresh"}
FRESH_ORDER = ("fresh-extract", "confirm-fresh", *ORDER[3:])
require = m4.require
request = m4._request


def _sources(target):
    original_path, atlas_path, prior_path = m5._paths(target)
    paths = (original_path, atlas_path, prior_path)
    raw = [path.read_bytes() for path in paths]
    original, atlas, prior = map(json.loads, raw)
    m5._source_receipt(original)
    fingerprints = [sha256(item).hexdigest() for item in raw]
    require(atlas["target"] == prior["target"] == target and atlas["pending"] is None
            and prior["phase"] == "planning_pending" and prior["source_sha256"] == fingerprints[0]
            and prior["m4_budget"] == dict(embedding_requests=27, embedding_texts=35,
                                         planning_requests=3, output_ceiling=5800)
            and not prior.get("m5_budget"), "The retained receipts do not match the two exhausted attempts.")
    root = (m4.REPO / ".cache").resolve()
    history = root / "final-integration" / target / "state.json"
    path = root / "final-integration-groq" / target / "state.json"
    for receipt_path in (history, path, path.with_name("clarification-recovery.json"), path.with_name("planning-recovery.json"),
                         path.with_name("stabilization.json"), path.with_name("planning-budget-recovery.json")):
        require(receipt_path.resolve() == receipt_path and not receipt_path.is_symlink(), "Unsafe integration receipt path.")
        m4._git("check-ignore", "--", str(receipt_path.relative_to(m4.REPO)))
    journal = history.read_bytes()
    failed = json.loads(journal)
    require(failed.get("head") == HISTORICAL_HEAD and failed.get("phase") == "extract_pending"
            and failed.get("source_fingerprints") == fingerprints and not failed.get("contract_id")
            and failed.get("provider_debits") == {"extract": dict(embedding_requests=0, embedding_texts=0,
                                                                   planning_requests=1, output_ceiling=8192)}
            and UUID(failed["initiation_id"]) != UUID(atlas["initiation_id"]),
            "The final Gemini failure receipt does not match the reviewed continuation.")
    return original, atlas, failed, [*fingerprints, sha256(journal).hexdigest()], path


def _atlas_fingerprint(db, atlas):
    identity = UUID(atlas["initiation_id"])
    value = db.execute("""
        SELECT to_jsonb(i),
               (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.revision_no) FROM clientlaunch.contract_revisions r
                WHERE (r.organization_id,r.initiation_id)=(i.organization_id,i.id)),
               (SELECT jsonb_agg(to_jsonb(a) ORDER BY a.created_at,a.id) FROM clientlaunch.audit_events a
                WHERE (a.organization_id,a.initiation_id)=(i.organization_id,i.id))
        FROM clientlaunch.initiations i WHERE i.id=%s
    """, (identity,)).fetchone()
    require(value is not None, "The retained Atlas initiation is missing.")
    return m4._fingerprint(value)


def _m6_permissions(db):
    migration = import_module("backend.migrations.versions.e31a9d4726bf_add_clarifications_and_email")
    for table, columns in migration._INSERTS.items():
        expected = {("SELECT", "")} | {("INSERT", column) for column in columns.split(", ")}
        expected |= {("UPDATE", column) for column in migration._UPDATES.get(table, "").split(", ") if column}
        m4._require_runtime_grants(db, table, expected, "M6 runtime grants differ.")
    require(db.execute("""
        SELECT tgname FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
        WHERE t.tgenabled='O' AND t.tgtype=19 AND NOT p.prosecdef AND NOT t.tgisinternal
          AND p.pronamespace='clientlaunch'::regnamespace AND p.proname=t.tgname
          AND 'search_path=pg_catalog'=ANY(p.proconfig)
          AND ((t.tgrelid='clientlaunch.clarifications'::regclass AND tgname='guard_clarification_history')
            OR (t.tgrelid='clientlaunch.email_deliveries'::regclass AND tgname='guard_email_delivery_history'))
          AND NOT has_function_privilege('clientlaunch_runtime',p.oid,'EXECUTE')
        ORDER BY tgname
    """).fetchall() == [("guard_clarification_history",), ("guard_email_delivery_history",)],
            "M6 history guards differ.")
    require(db.execute("""
        SELECT conname FROM pg_constraint
        WHERE conrelid='clientlaunch.email_drafts'::regclass AND convalidated
          AND conname IN ('fk_email_drafts_clarification','fk_email_drafts_project') ORDER BY conname
    """).fetchall() == [("fk_email_drafts_clarification",), ("fk_email_drafts_project",)],
            "M6 exact-source foreign keys differ.")


def _retry_state(db, atlas, failed):
    columns = ("status", "stage", "error", "attempts", "has_claim", "pending_action", "matching_source",
               "revisions", "running_extractions")
    row = db.execute("""
        SELECT i.workflow_status, i.stage, i.last_error_code, i.advance_attempts,
               (i.advance_id IS NOT NULL OR i.advance_started_at IS NOT NULL), i.pending_action,
               ((i.client_id,i.sow_version_id,i.organization_id)=(a.client_id,a.sow_version_id,a.organization_id)
                AND c.is_active AND i.requested_start IS NOT DISTINCT FROM %s::date AND i.requested_deadline IS NULL
                AND d.archived_at IS NULL AND v.status='parsed' AND v.page_count > 0 AND v.sha256=%s AND v.bucket=%s
                AND v.object_key=(i.organization_id::text || '/' || d.id::text || '/' || v.id::text || '.pdf')
                AND EXISTS (SELECT FROM storage.objects o WHERE o.bucket_id=v.bucket AND o.name=v.object_key)),
               (SELECT count(*) FROM clientlaunch.contract_revisions r WHERE r.initiation_id=i.id),
               (SELECT count(*) FROM clientlaunch.initiations WHERE workflow_status='running')
        FROM clientlaunch.initiations i JOIN clientlaunch.initiations a ON a.id=%s
        JOIN clientlaunch.clients c ON (c.organization_id,c.id)=(i.organization_id,i.client_id)
        JOIN clientlaunch.document_versions v ON (v.organization_id,v.id)=(i.organization_id,i.sow_version_id)
        JOIN clientlaunch.documents d ON (d.organization_id,d.id,d.kind)=(v.organization_id,v.document_id,'sow')
        WHERE i.id=%s
    """, (failed.get("requested_start"), atlas["sha256"], m4.BUCKET, UUID(atlas["initiation_id"]), UUID(failed["initiation_id"]))).fetchone()
    require(row is not None, "The exact Atlas continuation or source is missing.")
    state = dict(zip(columns, row, strict=True))
    state["error"] = state["error"] if state["error"] in SAFE_FAILURES | PLAN_FAILURES | STAFFING_FAILURES else None
    state["retry_eligible"] = (
        (state["status"], state["stage"], state["error"], state["attempts"], state["has_claim"],
         state["pending_action"], state["matching_source"], state["revisions"], state["running_extractions"])
        == ("failed", "contract", "model_unavailable", MAX_EXTRACTION_ATTEMPTS - 1, False, None, True, 0, 0)
    )
    return state


def _first_attempt(db, failed):
    rows = db.execute("""
        SELECT event_type,result,actor_profile_id,details,to_jsonb(a),i.organization_id,i.created_by
        FROM clientlaunch.audit_events a JOIN clientlaunch.initiations i ON (i.organization_id,i.id)=(a.organization_id,a.initiation_id)
        WHERE a.initiation_id=%s AND
          (event_type='initiation_created' OR (event_type IN ('extraction_claimed','extraction_failed')
           AND details->>'attempt'='1'))
        ORDER BY event_type
    """, (UUID(failed["initiation_id"]),)).fetchall()
    require([(row[0], row[1]) for row in rows] == [
        ("extraction_claimed", "success"), ("extraction_failed", "failed"), ("initiation_created", "success"),
    ], "The first extraction audit differs from the retained failure.")
    claim, failure, created = rows
    identity = uuid5(_INITIATION_NAMESPACE, f"{created[5]}:{created[6]}:{UUID(failed['initiation_key'])}")
    require(claim[2] == failure[2] == created[2] == created[6] and claim[3].get("advance_id")
            and claim[3]["advance_id"] == failure[3].get("advance_id")
            and failure[3].get("error_code") == "model_unavailable"
            and identity == UUID(failed["initiation_id"]), "The original extraction claim differs.")
    return m4._fingerprint([row[4] for row in rows])


def _baseline(db, atlas, source, snapshot):
    require(snapshot["revision"] == M6 and snapshot["counts"] == FAILED_INVENTORY
            and snapshot["atlas_state"] == ["failed", "planning", None, None],
            "Hosted inventory differs from the reviewed failed continuation.")
    grants = source["baseline"]["version_grants"] + [[operation, column, m4.bootstrap.RUNTIME, False]
                                                     for operation, column in m4.VERSION_GRANTS]
    require(sorted(snapshot["version_grants"]) == sorted(grants), "The source version grants differ from the reviewed baseline.")
    m5._migration_grants(db, True, email=True)
    passages = m4._checked_corpus(db, atlas, source["versions"], planning_audit=PRIOR_AUDIT)
    m4._ranked_sections(source["retrieval_rankings"], passages)
    require(m5._project_counts(db) == (0,) * len(m5.TABLES), "The staffed project tables are not empty.")
    require(db.execute("""
        SELECT (SELECT count(*) FROM clientlaunch.clarifications),
               (SELECT count(*) FROM clientlaunch.email_drafts),
               (SELECT count(*) FROM clientlaunch.email_deliveries)
    """).fetchone() == (0, 0, 0), "The communication tables are not empty.")


class PhaseBudget:
    def __init__(self, path, receipt, phase):
        self.caps = ENVELOPES[phase]
        self.groq_requests = 0
        self.debits = dict(groq_requests=0, groq_completion_ceiling=0)

        def stamp():
            m4._stamp(path, receipt, provider_debits=receipt.get("provider_debits", {}) | {phase: self.debits.copy()})

        self._stamp = stamp

    def reserve_groq(self, outgoing):
        require(outgoing.method == "POST" and str(outgoing.url) == GROQ_URL, "Unexpected Groq destination or method.")
        body = json.loads(outgoing.content)
        cap = body.get("max_completion_tokens")
        require(body.get("model") == MODEL and body.get("reasoning_effort") == "low" and body.get("stream") is False
                and body.get("include_reasoning") is False and self.groq_requests < len(self.caps)
                and type(cap) is int and cap == self.caps[self.groq_requests], "Groq profile or completion budget exceeded.")
        self.groq_requests += 1
        self.debits.update(groq_requests=self.groq_requests, groq_completion_ceiling=sum(self.caps[:self.groq_requests]),
                           last_groq_reservation=time.time())
        self._stamp()


def _provider_window(budget):
    class ReservedTransport(httpx.HTTPTransport):
        def handle_request(self, outgoing):
            budget.reserve_groq(outgoing)
            return super().handle_request(outgoing)

    class ReservedGeneration(GroqGeneration):
        def __init__(self, *args):
            super().__init__(*args, transport=ReservedTransport(trust_env=False, retries=0))

    return patch("app.integrations.generation.GroqGeneration", ReservedGeneration)


def _same_target_settings(args):
    config = m4.target_config(args.target)
    settings = m4.verified_runtime_settings(args.target)
    if args.phase in READ_ONLY:
        return settings.model_copy(update={"brevo_test_recipient": config.get("CLIENTLAUNCH_BREVO_TEST_RECIPIENT")})
    local = Settings(_env_file=m4.REPO / ".env")
    caps = ENVELOPES.get(args.phase, ())
    groq_key = local.groq_api_key if caps else None
    if caps:
        require(groq_key is not None and groq_key.get_secret_value().strip()
                and groq_key.get_secret_value() == config.get("GROQ_API_KEY"),
                "The effective Groq key must match the verified root configuration.")
    storage_key = None
    if args.phase in {"extract-retry", "clarify", "fresh-extract", "confirm-fresh", "reindex-bge"}:
        storage_key = local.supabase_secret_key
        require(storage_key is not None and storage_key.get_secret_value().strip()
                and storage_key.get_secret_value() == config.get("CLIENTLAUNCH_SUPABASE_SECRET_KEY"),
                "The effective Storage key must match the verified root configuration.")
        try:
            supabase_api_key(settings.model_copy(update={"supabase_secret_key": storage_key}), admin=True)
        except SupabaseConfigurationError:
            raise m4.ManagerError("Configure the verified private Storage service key.") from None
    if args.phase == "send-email":
        require(local.brevo_email_enabled, "Enable Brevo only for the separately approved invocation.")
        require(_mail_configuration_ready(local), "Configure the verified Brevo sender, key and controlled recipient.")
    return settings.model_copy(update={
        "generation_provider": "groq", "groq_api_key": groq_key, "groq_token_budget": OPERATION_TOKEN_BUDGET,
        "gemini_api_key": None, "supabase_secret_key": storage_key, "contract_analysis_timeout_seconds": 90,
        "bge_model_dir": local.bge_model_dir,
        "langsmith_tracing": False, "brevo_email_enabled": args.phase == "send-email",
        "brevo_api_key": local.brevo_api_key if args.phase == "send-email" else None,
        "brevo_sender_email": local.brevo_sender_email, "brevo_sender_name": local.brevo_sender_name,
        "brevo_test_recipient": local.brevo_test_recipient,
    })


def _new_identity(manager, key):
    return uuid5(_INITIATION_NAMESPACE, f"{manager.organization_id}:{manager.profile_id}:{UUID(key)}")


async def _retry_extract(http, route, atlas, receipt, budget):
    status = InitiationDetail.model_validate_json((await request(
        http, "POST", f"{route}/retry", json={"expected_attempt": MAX_EXTRACTION_ATTEMPTS - 1},
    )).content)
    return await _verify_extraction(http, route, atlas, receipt, budget, status, MAX_EXTRACTION_ATTEMPTS)


async def _verify_extraction(http, route, atlas, receipt, budget, status, attempts):
    _check_source(status, atlas, receipt)
    require((status.workflow_status, status.stage, status.pending_action, status.advance_attempts, status.advance_id)
            == ("waiting", "contract", "contract_review", attempts, None)
            and status.current_revision_id is not None and budget.groq_requests == 1,
            "Contract Analysis did not reach exact-revision review with one Groq reservation.")
    current = await m4._revision(http, route, status.current_revision_id)
    source = TrustedSourceV1(UUID(atlas["version_id"]), parse_pdf(atlas_sow()),
                             ManagerInputsV1(client_name=CLIENT, commencement=status.requested_start))
    require(current.id == status.current_revision_id and current.revision_no == 1 and source.parsed.sha256 == atlas["sha256"]
            and verify_evidence(source, current.facts, current.evidence), "The saved extraction evidence differs from Atlas.")
    summary = evaluation_summary(m4.evaluate_atlas(current.facts, corrected=status.requested_start is not None))
    print(json.dumps({"extraction": summary, "verified_evidence_spans": len(current.evidence.spans),
                      "review_contract": str(current.id)}))
    if attempts != 1:
        require(summary["matched"] == summary["expected"] == 19 and not summary["unexpected_count"],
                "Review the saved extraction before continuation. The Atlas extraction gate did not pass.")
    return {"contract_id": str(current.id), "extraction_evaluation": summary}


async def _fresh_extract(http, route, atlas, receipt, budget):
    created = InitiationStatus.model_validate_json((await request(
        http, "POST", "/api/v1/initiations", 201, headers={"Idempotency-Key": receipt["initiation_key"]},
        json={"client_id": str(m4.CLIENT_ID), "sow_version_id": atlas["version_id"], "requested_start": receipt["requested_start"]},
    )).content)
    _check_source(created, atlas, receipt)
    require((created.workflow_status, created.stage, created.advance_attempts) == ("draft", "contract", 0),
            "The recovery initiation was not created in the expected initial state.")
    status = InitiationDetail.model_validate_json((await request(
        http, "POST", f"{route}/start", json={"expected_attempt": 0},
    )).content)
    return await _verify_extraction(http, route, atlas, receipt, budget, status, 1)


async def _clarify(http, route, current, retained_revision):
    review = m4.evaluate_atlas(current.facts)
    require(review.matched == review.expected == 19 and not review.unexpected_count,
            "The exact reviewed extraction does not meet the Atlas fixture gate.")
    await request(http, "POST", f"{route}/review", operation="Confirm extracted contract",
                  headers={"Idempotency-Key": str(uuid4())}, json={"expected_revision_id": str(current.id), "confirm": True})
    questions = ClarificationStatus.model_validate_json((await request(
        http, "GET", f"{route}/clarifications", operation="Read clarification questions",
    )).content)
    question = next((item for item in questions.questions if "commencement" in item.resolutions), None)
    day = retained_revision.facts.manager_inputs.commencement
    require(questions.can_record and questions.contract_revision_id == current.id and question is not None
            and day is not None and current.facts.manager_inputs.commencement is None,
            "The fresh contract does not have the expected real commencement question.")
    base = f"{route}/clarifications"
    saved = SavedQuestion.model_validate_json((await request(
        http, "POST", f"{base}/questions", operation="Save commencement question",
        json={"expected_revision_id": str(current.id), "question_key": question.key},
    )).content)
    answered = SavedQuestion.model_validate_json((await request(
        http, "POST", f"{base}/{saved.id}/reply", operation="Record commencement reply", headers={"Idempotency-Key": str(uuid4())}, json={
            "expected_revision_id": str(current.id), "reply": {
                "source": "recorded_client_reply", "response": f"For this synthetic verification, commencement is {day}.",
                "resolution": "commencement", "value": str(day), "confirm": True,
            },
        },
    )).content)
    require(answered.answer_revision_id is not None and answered.response_source == "recorded_client_reply",
            "The clarification was not attributed to the synthetic reply.")
    revision = await m4._revision(http, route, answered.answer_revision_id)
    evaluated = m4.evaluate_atlas(revision.facts, corrected=True)
    status = InitiationDetail.model_validate_json((await request(http, "GET", route, operation="Read clarified workflow")).content)
    require(revision.id != current.id and revision.evidence.sow_version_id == current.evidence.sow_version_id
            and all(span in revision.evidence.spans for span in current.evidence.spans)
            and evaluated.matched == evaluated.expected == 19
            and not evaluated.unexpected_count and not revision.facts.gates.approval_blocked
            and (status.current_revision_id, status.workflow_status, status.stage) == (revision.id, "ready", "planning"),
            "The fresh contract does not match the verified synthetic terms or resume planning.")
    return {"contract_id": str(revision.id), "clarification_id": str(saved.id)}


async def _project(http, route, receipt):
    proposal = StaffedProposal.model_validate_json((await request(
        http, "GET", f"{route}/proposals/{receipt['proposal_id']}",
    )).content)
    project = ProjectDetail.model_validate_json((await request(
        http, "GET", f"/api/v1/projects/{receipt['project_id']}",
    )).content)
    m5._verify_project(project, proposal, receipt)
    return project


def _check_source(status, atlas, receipt):
    commencement = date.fromisoformat(receipt["requested_start"]) if receipt.get("requested_start") else None
    require((status.id, status.client_id, status.sow_version_id, status.requested_start, status.requested_deadline) ==
            (UUID(receipt["initiation_id"]), m4.CLIENT_ID, UUID(atlas["version_id"]), commencement, None),
            "The authenticated initiation does not match the exact retained synthetic source.")


async def _check_scope(http, route, atlas, receipt, manager, *, retry=False, clarify=False):
    identity = UUID(receipt["initiation_id"])
    require(identity == _new_identity(manager, receipt["initiation_key"]) and identity != UUID(atlas["initiation_id"]),
            "The historical continuation does not belong to the authenticated manager.")
    status = InitiationDetail.model_validate_json((await request(http, "GET", route)).content)
    _check_source(status, atlas, receipt)
    require(status.advance_id is None and status.advance_started_at is None,
            "An active claim requires reconciliation.")
    if retry:
        require((status.workflow_status, status.stage, status.last_error_code, status.advance_attempts,
                 status.pending_action, status.current_revision_id) ==
                ("failed", "contract", "model_unavailable", MAX_EXTRACTION_ATTEMPTS - 1, None, None),
                "The authenticated workflow has no reviewed extraction retry available.")
    else:
        attempts = 1 if receipt.get("exhausted_parent_sha256") else MAX_EXTRACTION_ATTEMPTS
        require(status.advance_attempts == attempts and status.current_revision_id == UUID(receipt["contract_id"]),
                "The exact contract revision or extraction count changed.")
        if clarify:
            require((status.workflow_status, status.stage, status.pending_action) == ("waiting", "contract", "contract_review"),
                    "The extracted contract is no longer awaiting its first confirmation.")


async def _controlled_recipient(http, route, settings, receipt):
    try:
        allowed = _mailbox(settings.brevo_test_recipient, "Configured test recipient")
    except BrevoValidationError:
        raise m4.ManagerError("Configure a controlled test recipient before drafting.") from None
    communication = CommunicationStatus.model_validate_json((await request(
        http, "GET", f"{route}/communication",
    )).content)
    require(communication.recipient == allowed and communication.drafting_available,
            "The synthetic client must have a verified contact matching the controlled recipient.")
    require(communication.project_id == UUID(receipt["project_id"])
            and communication.contract_revision_id == UUID(receipt["contract_id"])
            and any(slot.purpose == "kickoff" and slot.latest_draft_id is None for slot in communication.slots),
            "The committed project does not have the exact unused kickoff draft slot.")
    return allowed


def _controlled_contact_ready(db, failed, settings):
    contact = db.execute("""
        SELECT c.contact_name,c.contact_email FROM clientlaunch.initiations i JOIN clientlaunch.clients c
          ON (c.organization_id,c.id)=(i.organization_id,i.client_id)
        WHERE i.id=%s AND c.is_active AND c.contact_verified_at IS NOT NULL
    """, (UUID(failed["initiation_id"]),)).fetchone()
    if not contact or not contact[0] or not contact[0].strip():
        return False
    try:
        return _mailbox(contact[1], "Verified client contact") == _mailbox(settings.brevo_test_recipient, "Test recipient")
    except BrevoValidationError:
        return False


def _mail_configuration_ready(settings):
    try:
        prepare_transactional_email(settings.model_copy(update={"brevo_email_enabled": True}),
                                    recipient=settings.brevo_test_recipient, subject="Configuration check", content="Configuration check")
    except BrevoValidationError:
        return False
    return True


def _preflight(db, args, atlas, source, parent, settings, *, schema_revision=BGE_SCHEMA, bge_ready=False):
    checks = {}
    for name, phase in (("private_storage_and_groq", "fresh-extract"), ("groq_and_local_bge", "plan")):
        try:
            effective = _same_target_settings(SimpleNamespace(target=args.target, phase=phase))
            if phase == "plan":
                knowledge_embedder(effective)
        except (m4.ManagerError, ValueError, DocumentError):
            checks[name] = False
        else:
            checks[name] = True
    snapshot = m4.snapshot(db, atlas, successor=schema_revision, in_read_only_transaction=args.phase == "preflight")
    m5._migration_grants(db, True, email=True)
    require(_retry_state(db, atlas, parent)["matching_source"], "The verified signed SOW or synthetic client changed.")
    roster = db.execute("""
        SELECT (SELECT count(*) FROM clientlaunch.profiles p JOIN clientlaunch.organizations o ON o.id=p.organization_id
                  WHERE p.organization_id=i.organization_id AND p.role='manager' AND p.is_active AND o.is_active
                  AND p.auth_user_id IS NOT NULL),
               EXISTS (SELECT FROM clientlaunch.employees e JOIN clientlaunch.employee_skills s
                       ON (s.organization_id,s.employee_id)=(e.organization_id,e.id)
                       WHERE e.organization_id=i.organization_id AND e.is_active AND e.weekly_capacity_minutes>0),
               NOT EXISTS (SELECT FROM clientlaunch.initiations WHERE workflow_status='running')
        FROM clientlaunch.initiations i WHERE i.id=%s
    """, (UUID(parent["initiation_id"]),)).fetchone()
    require(roster == (1, True, True), "Resolve the manager, staffing roster or active claim before recovery.")
    checks["manager_roster_and_claims"] = True
    passages = m4._checked_corpus(db, atlas, source["versions"], historical=True, check_audit=False)
    require(len(m4._ranked_sections(parent["retrieval_rankings"], passages)) == 18, "The saved retrieval coverage differs.")
    checks["historical_corpus_intact"] = True
    checks["bge_schema_ready"] = snapshot["revision"] == BGE_SCHEMA
    checks["bge_hosted_retrieval_qualified"] = bge_ready
    checks["controlled_verified_contact"] = _controlled_contact_ready(db, parent, settings)
    checks["brevo_payload_configuration"] = _mail_configuration_ready(Settings(_env_file=m4.REPO / ".env"))
    print(json.dumps({"preflight": checks, "provider_credentials_checked_locally": True}))
    require(checks["private_storage_and_groq"] and checks["groq_and_local_bge"],
            "Resolve the failed local configuration checks before starting the recovery.")


async def _exercise(args, http, db, atlas, source, retained_revision, path, receipt, budget, recipient):
    phase = args.phase
    identity = UUID(receipt["initiation_id"])
    route = f"/api/v1/initiations/{identity}"
    if phase == "extract-retry":
        return await _retry_extract(http, route, atlas, receipt, budget)
    if phase == "fresh-extract":
        return await _fresh_extract(http, route, atlas, receipt, budget)
    revision_id = UUID(receipt["contract_id"])
    revision = await m4._revision(http, route, revision_id)
    if phase == "clarify":
        return await _clarify(http, route, revision, retained_revision)
    if phase == "confirm-fresh":
        result = (await request(http, "POST", f"{route}/review", operation="Confirm recovered Atlas contract",
                                headers={"Idempotency-Key": str(uuid4())},
                                json={"expected_revision_id": str(revision_id), "confirm": True})).json()
        require((result.get("revision_id"), result.get("workflow_status"), result.get("stage"), result.get("pending_action"))
                == (str(revision_id), "ready", "planning", None), "The reviewed recovery contract is not ready for Planning.")
        return {}
    if phase == "plan":
        prior_attempts = int("failed_planning_debit" in receipt)
        expected_status = "failed" if prior_attempts else "ready"
        current = PlanningStatus.model_validate_json((await request(http, "GET", f"{route}/planning")).content)
        require(current.available and current.plan is None and current.attempts == prior_attempts and current.advance_id is None
                and current.stage == "planning"
                and current.contract_revision_id == revision_id and current.workflow_status == expected_status,
                "The exact revision has no authorized planning attempt in the reviewed state.")
        result = PlanningStatus.model_validate_json((await request(
            http, "POST", f"{route}/planning", json={"expected_revision_id": str(revision_id), "expected_attempt": prior_attempts},
        )).content)
        plan_id = await m4._verify_plan(http, route, revision, set(receipt["bge_versions"]), attempt=prior_attempts + 1)
        require(result.plan is not None and str(result.plan.id) == plan_id
                and budget.groq_requests == 2 + result.plan.validation.repair_rounds
                and result.plan.validation.retrieval_calls in range(1, GROQ_SEARCHES + 1),
                "The Planning Groq debits or local retrieval counts differ.")
        print(f"Review the exact grounded plan {plan_id} before allocation.")
        return {"plan_id": plan_id, "planning_repairs": result.plan.validation.repair_rounds}
    if phase == "allocate":
        result = StaffingStatus.model_validate_json((await request(
            http, "POST", f"{route}/staffing", json={"expected_revision_id": receipt["plan_id"], "expected_attempt": 0},
        )).content)
        require(result.attempts == 1 and result.latest is not None and result.latest.approvable
                and result.latest.plan.schedule.feasible and result.latest.contract_revision_id == revision_id
                and str(result.latest.plan.base_plan_id) == receipt["plan_id"] and budget.groq_requests in (1, 3),
                "Staffing did not publish a feasible proposal from the exact base plan.")
        print(f"Review the exact proposal {result.latest.id} in the workspace.")
        return {"proposal_id": str(result.latest.id)}
    if phase == "approve-project":
        result = DecisionResult.model_validate_json((await request(
            http, "POST", f"{route}/decision", json={"decision": "approve", "expected_revision_id": args.proposal},
        )).content)
        require(result.project_id is not None and str(result.proposal_revision_id) == args.proposal
                and result.decision == "approve", "The project approval differs from the reviewed proposal.")
        project = await _project(http, route, receipt | {"project_id": str(result.project_id)})
        m5._staffing_audit(db, {"initiation_id": receipt["initiation_id"]}, receipt, str(project.id))
        return {"project_id": str(project.id)}
    email = f"{route}/communication/drafts"
    if phase == "draft-email":
        project = await _project(http, route, receipt)
        report = OnboardingReport.model_validate_json((await request(
            http, "GET", f"/api/v1/projects/{project.id}/onboarding-report",
        )).content)
        contract = RevisionSnapshot(revision.id, revision.revision_no, revision.facts, revision.evidence)
        require(report == onboarding_report(project, contract, Presentation()), "The exact onboarding report differs.")
        draft = EmailDraft.model_validate_json((await request(
            http, "POST", email, json={"expected_revision_id": str(revision_id), "purpose": "kickoff"},
        )).content)
        require(budget.groq_requests == 1 and draft.project_id == project.id and draft.contract_revision_id == revision_id
                and draft.recipient == recipient,
                "The saved draft does not match the exact project and controlled recipient.")
        saved = CommunicationStatus.model_validate_json((await request(http, "GET", f"{route}/communication")).content)
        require(draft in saved.drafts and any(slot.purpose == "kickoff" and slot.latest_draft_id == draft.id for slot in saved.slots)
                and not any(delivery.draft_id == draft.id for delivery in saved.deliveries),
                "The saved kickoff draft or its delivery boundary differs.")
        print(f"Review the exact kickoff draft {draft.id} in the workspace.")
        return {"draft_id": str(draft.id)}
    draft_id = receipt["draft_id"]
    if phase == "approve-email":
        decision = EmailDecision.model_validate_json((await request(
            http, "POST", f"{email}/{draft_id}/decision", json={"decision": "approve", "confirm": True},
        )).content)
        require(str(decision.draft_id) == draft_id and decision.delivery is not None
                and decision.delivery.status == "pending", "The exact draft was not approved.")
        return {"delivery_id": str(decision.delivery.id)}
    if phase == "send-email":
        result = EmailDelivery.model_validate_json((await request(
            http, "POST", f"{email}/{draft_id}/send", json={"confirm": True},
        )).content)
        require(str(result.id) == receipt["delivery_id"] and result.status == "provider_accepted",
                "Acceptance is unconfirmed. Inspect the saved delivery without resending.")
        return {}
    if phase == "confirm-delivery":
        confirmed = EmailDelivery.model_validate_json((await request(
            http, "POST", f"{email}/{draft_id}/reconcile", json={
                "delivery_id": receipt["delivery_id"], "expected_status": "provider_accepted",
                "outcome": "delivered", "evidence": "recipient_confirmation", "confirm": True,
            },
        )).content)
        require(str(confirmed.id) == receipt["delivery_id"] and confirmed.status == "delivered", "Delivery is unconfirmed.")
        return {}
    await _verify_final(http, db, route, receipt, atlas)
    return {}


async def _verify_final(http, db, route, receipt, atlas):
    debits = receipt.get("provider_debits", {})
    fresh = bool(receipt.get("exhausted_parent_sha256"))
    expected_phases = {"plan", "allocate", "draft-email"} | ({"fresh-extract"} if fresh else {"extract-retry"})
    require(debits.keys() == expected_phases, "The provider ledger does not cover the expected phases.")
    for phase in expected_phases:
        caps = ENVELOPES[phase]
        spent = debits[phase]
        calls = spent["groq_requests"]
        allowed_calls = (2 + receipt["planning_repairs"],) if phase == "plan" else (1, 3) if phase == "allocate" else (len(caps),)
        require(calls in allowed_calls and 0 <= calls <= len(caps)
                and spent["groq_completion_ceiling"] == sum(caps[:calls]),
                "Final provider debits differ from the approved envelopes.")
    project = await _project(http, route, receipt)
    m5._staffing_audit(db, {"initiation_id": receipt["initiation_id"]}, receipt, str(project.id))
    comm = CommunicationStatus.model_validate_json((await request(http, "GET", f"{route}/communication")).content)
    require(len(comm.drafts) == len(comm.deliveries) == 1, "Final communication counts differ.")
    draft, delivery = comm.drafts[0], comm.deliveries[0]
    require(str(draft.id) == receipt["draft_id"] and draft.project_id == project.id and draft.decision == "approve"
            and delivery.draft_id == draft.id and str(delivery.id) == receipt["delivery_id"]
            and delivery.status == "delivered" and delivery.provider_message_id
            and delivery.dispatch_claimed_at is not None and delivery.accepted_at is not None
            and delivery.delivered_at is not None and delivery.dispatch_claimed_at <= delivery.accepted_at <= delivery.delivered_at,
            "Approved draft and delivery proof differ.")
    inventory = (2, 1, len(project.milestones), len(project.tasks), sum(len(t.prerequisites) for t in project.tasks),
                 len(project.tasks), sum(len(t.reservations) for t in project.tasks))
    require(m5._project_counts(db) == inventory, "Committed records or reservations differ.")
    prior_planning_failure = int("failed_planning_debit" in receipt)
    events = {"initiation_created": 1, "extraction_claimed": 2, "extraction_completed": 1,
              "contract_confirmed": 2, "clarification_question_saved": 1, "clarification_reply_recorded": 1,
              "planning_claimed": 1 + prior_planning_failure, "planning_published": 1, "staffing_claimed": 1, "staffed_proposal_saved": 1,
              "proposal_approved": 1, "project_created": 1, "email_draft_saved": 1, "email_approved": 1,
              "email_dispatch_claimed": 1, "email_provider_outcome": 1, "email_delivery_reconciled": 1}
    if fresh:
        events.update(extraction_claimed=1, contract_confirmed=1)
        del events["clarification_question_saved"], events["clarification_reply_recorded"]
        if "extracted_contract_id" in receipt:
            events["contract_corrected"] = 1
    observed = db.execute("""
        SELECT event_type,result,count(*) FROM clientlaunch.audit_events
        WHERE initiation_id=%s GROUP BY event_type,result
    """, (UUID(receipt["initiation_id"]),)).fetchall()
    expected_audit = {(event, "success", count) for event, count in events.items()}
    if not fresh:
        expected_audit.add(("extraction_failed", "failed", 1))
    if prior_planning_failure:
        expected_audit.add(("planning_failed", "failed", 1))
    require(set(observed) == expected_audit,
            "The fresh initiation audit differs from the reviewed workflow.")
    snapshot = m4.snapshot(db, atlas, successor=BGE_SCHEMA)
    expected = ([10, 19, 19, 4, 5 + events.get("contract_corrected", 0),
                 receipt.get("baseline_audit_count", EXHAUSTED_INVENTORY[5]) + sum(events.values()) + prior_planning_failure,
                 8, 32, 2] if fresh else
                [10, 11, 11, 3, 4, BEFORE[5] + sum(events.values()) + 1 + prior_planning_failure, 8, 16, 2])
    counts = snapshot["counts"]
    # The controlled-contact administrator may record a separate audit after project creation.
    inventory_matches = counts == expected if not fresh else (
        counts[:5] + counts[6:] == expected[:5] + expected[6:] and counts[5] >= expected[5]
    )
    require(inventory_matches and snapshot["revision"] == BGE_SCHEMA, "Final hosted inventory differs.")
    require(db.execute("""
        SELECT (SELECT count(*) FROM clientlaunch.clarifications WHERE state='answered'),
               (SELECT count(*) FROM clientlaunch.email_drafts),
               (SELECT count(*) FROM clientlaunch.email_deliveries WHERE status='delivered')
    """).fetchone() == (1, 1, 1), "The final clarification or delivery differs.")
    print("Verified exact project schedule, reservations, workflow audit and confirmed delivery.")


def _continuation_receipt(args, path, scope):
    original_bytes = path.read_bytes() if path.exists() else None
    original = json.loads(original_bytes) if original_bytes is not None else None
    recovery = path.with_name("clarification-recovery.json")
    planning = path.with_name("planning-recovery.json")
    pending_scope = scope | {"head": CLARIFICATION_BASE}
    if not (args.resume_clarification or args.resume_planning or recovery.exists() or planning.exists()):
        expected = pending_scope if (args.phase == "inspect" and original and original.get("phase") == "clarify_pending"
                                     and original.get("head") == CLARIFICATION_BASE) else scope
        if original is not None:
            require(all(original.get(name) == value for name, value in expected.items()), "The checkout or retained evidence changed.")
        return path, original

    require(original is not None and original.get("phase") == "clarify_pending"
            and all(original.get(name) == value for name, value in pending_scope.items()),
            "The reviewed clarification journal or its retained evidence changed.")
    binding = scope | {"clarification_parent_sha256": sha256(original_bytes).hexdigest()}
    if recovery.exists():
        require(not args.resume_clarification, "Clarification recovery already started. Use inspect to reconcile it.")
        recovery_bytes = recovery.read_bytes()
        receipt = json.loads(recovery_bytes)
        if args.resume_planning or planning.exists():
            return _planning_receipt(args, planning, receipt, binding, sha256(recovery_bytes).hexdigest())
        expected = binding | {"head": PLANNING_BASE} if (args.phase == "inspect" and receipt.get("phase") == "plan_pending"
                                                         and receipt.get("head") == PLANNING_BASE) else binding
        require(all(receipt.get(name) == value for name, value in expected.items()), "The recovery checkout or retained evidence changed.")
        return recovery, receipt

    require(not args.resume_planning and not planning.exists(), "The retained clarification and retrieval journal is missing.")
    debits = original.get("provider_debits", {})
    expected_debit = dict(groq_requests=1, groq_completion_ceiling=GROQ_EXTRACTION_TOKENS,
                          gemini_embedding_requests=0, gemini_embedding_texts=0)
    require(args.contract == original.get("contract_id") and original.get("extraction_evaluation") == {
        "matched": 19, "expected": 19, "missing": [], "incorrect": [], "unexpected_count": 0,
    } and set(debits) == {"extract-retry"} and all(debits["extract-retry"].get(name) == value
                                                for name, value in expected_debit.items()),
            "The exact reviewed extraction or provider reservations differ.")
    return recovery, original | binding


def _planning_receipt(args, path, parent, binding, parent_sha):
    expected = binding | {"head": PLANNING_BASE, "phase": "plan_pending", "retrieval_hits": 16}
    require(all(parent.get(name) == value for name, value in expected.items()), "The saved Planning failure or retrieval evidence changed.")
    binding |= {"planning_parent_sha256": parent_sha}
    if path.exists():
        require(not args.resume_planning, "Planning recovery already started. Use inspect to reconcile it.")
        receipt = json.loads(path.read_bytes())
        require(all(receipt.get(name) == value for name, value in binding.items()), "The recovery checkout or retained evidence changed.")
        return path, receipt

    debits = parent["provider_debits"].copy()
    failed = debits.pop("plan", {})
    expected_debit = dict(groq_requests=1, groq_completion_ceiling=PLANNING_TOOL_CAP,
                          gemini_embedding_requests=0, gemini_embedding_texts=0)
    rankings = parent.get("retrieval_rankings", {})
    require(args.contract == parent.get("contract_id") and set(debits) == {"extract-retry", "retrieve"}
            and set(rankings) == {str(case) for case in range(1, 19)}
            and debits["retrieve"] == dict(groq_requests=0, groq_completion_ceiling=0,
                                           gemini_embedding_requests=8, gemini_embedding_texts=8)
            and all(failed.get(name) == value for name, value in expected_debit.items())
            and type(failed.get("last_groq_reservation")) in (float, int),
            "The exact Planning revision or first-attempt provider reservations differ.")
    finished = parent.get("provider_finished_at", {}).copy()
    finished["groq"] = max(finished.get("groq", 0), failed["last_groq_reservation"])
    return path, parent | binding | {"failed_planning_debit": failed, "provider_debits": debits, "provider_finished_at": finished}


def _require_failed_planning(db, receipt):
    identity, contract = UUID(receipt["initiation_id"]), UUID(receipt["contract_id"])
    events = db.execute("""
        SELECT event_type, result, details->>'advance_id', details->>'error_code', details#>>'{provider_failure,phase}',
               details#>>'{provider_failure,category}', details#>>'{provider_failure,http_status}'
        FROM clientlaunch.audit_events WHERE initiation_id=%s AND details->>'contract_revision_id'=%s
          AND event_type IN ('planning_claimed','planning_recovered','planning_failed','planning_published')
        ORDER BY created_at,id
    """, (identity, str(contract))).fetchall()
    require(len(events) == 2 and events[0][:2] == ("planning_claimed", "success") and events[0][2]
            and events[1] == ("planning_failed", "failed", events[0][2], "planning_unavailable", "tool_selection",
                              "request_rejected", "400"), "The first Planning claim and failure differ from the reviewed attempt.")


def _require_exhausted_planning(db, receipt):
    identity, contract = UUID(receipt["initiation_id"]), UUID(receipt["contract_id"])
    row = db.execute("""
        SELECT i.workflow_status,i.stage,i.advance_id,i.pending_action,i.last_error_code,
               (SELECT id FROM clientlaunch.contract_revisions WHERE initiation_id=i.id ORDER BY revision_no DESC LIMIT 1),
               (SELECT count(*) FROM clientlaunch.proposal_revisions WHERE initiation_id=i.id)
        FROM clientlaunch.initiations i WHERE i.id=%s
    """, (identity,)).fetchone()
    require(row == ("failed", "planning", None, None, "planning_retrieval_unavailable", contract, 0),
            "The exhausted Planning workflow or its confirmed revision changed.")
    rows = db.execute("""
        SELECT event_type, result, details->>'advance_id', details->>'error_code', details#>>'{provider_failure,phase}'
        FROM clientlaunch.audit_events WHERE initiation_id=%s AND details->>'contract_revision_id'=%s
          AND event_type IN ('planning_claimed','planning_recovered','planning_failed','planning_published')
        ORDER BY created_at,id
    """, (identity, str(contract))).fetchall()
    expected = [("planning_claimed", "success", None, None), ("planning_failed", "failed", "planning_unavailable", "tool_selection"),
                ("planning_claimed", "success", None, None),
                ("planning_failed", "failed", "planning_retrieval_unavailable", "retrieval_embedding")]
    require([(event, result, code, phase) for event, result, _, code, phase in rows] == expected
            and len(rows) == 2 * MAX_PLANNING_ATTEMPTS and rows[0][2] and rows[2][2] and rows[0][2] != rows[2][2]
            and rows[0][2] == rows[1][2] and rows[2][2] == rows[3][2], "The closed Planning attempts differ from the retained audit.")


def _stabilization_receipt(args, path, scope):
    exhausted_path = path.with_name("planning-recovery.json")
    require(exhausted_path.is_file(), "The exhausted Planning journal is missing.")
    exhausted_bytes = exhausted_path.read_bytes()
    path, parent = _continuation_receipt(args, path, scope | {"head": EXHAUSTED_BASE})
    require(path.name == "planning-recovery.json" and parent is not None and parent.get("phase") == "plan_pending"
            and parent.get("retrieval_hits") == 16 and path.read_bytes() == exhausted_bytes,
            "The exhausted Planning journal is missing or its retrieval result changed.")
    expected = {"groq_requests": 1, "groq_completion_ceiling": PLANNING_TOOL_CAP,
                "gemini_embedding_requests": 1, "gemini_embedding_texts": 1}
    stopped = parent.get("provider_debits", {}).get("plan", {})
    require(all(stopped.get(key) == value for key, value in expected.items())
            and type(stopped.get("last_groq_reservation")) in (int, float), "The second Planning reservation differs.")
    fresh_path = path.with_name("stabilization.json")
    budget_path = fresh_path.with_name("planning-budget-recovery.json")
    binding = {key: value for key, value in scope.items() if key not in {"initiation_id", "initiation_key"}}
    binding["exhausted_parent_sha256"] = sha256(exhausted_bytes).hexdigest()
    receipt = None
    if fresh_path.exists():
        fresh_bytes = fresh_path.read_bytes()
        receipt = json.loads(fresh_bytes)
        if receipt.get("head") != scope["head"]:
            require(receipt.get("head") == STABILIZATION_BASE and (
                args.phase in READ_ONLY or receipt.get("continuation_head") == scope["head"]
                or args.resume_draft_budget or budget_path.exists()
            ), "Use the reviewed checkout or reconcile the saved Atlas correction on this pinned successor.")
            m4._git("merge-base", "--is-ancestor", STABILIZATION_BASE, scope["head"])
            binding["head"] = STABILIZATION_BASE
        require(all(receipt.get(key) == value for key, value in binding.items()), "The new checkout or recovery evidence changed.")
        if args.resume_draft_budget or budget_path.exists():
            return budget_path, parent, _draft_budget_receipt(args, budget_path, receipt, fresh_bytes)
    elif args.phase == "fresh-extract":
        finished = max(parent.get("provider_finished_at", {}).get("groq", 0), stopped["last_groq_reservation"])
        receipt = binding | {"provider_finished_at": {"groq": finished}}
    return fresh_path, parent, receipt


def _draft_budget_receipt(args, path, original, original_bytes):
    debits = original.get("provider_debits", {})
    failed = debits.get("plan", {})
    reserved = failed.get("last_groq_reservation")
    require(original.get("phase") == "plan_pending" and original.get("continuation_head") == DRAFT_BUDGET_BASE
            and original.get("extracted_contract_id") and set(debits) == {"fresh-extract", "plan"}
            and failed.get("groq_requests") == 1 and failed.get("groq_completion_ceiling") == PLANNING_TOOL_CAP
            and type(reserved) in (int, float) and 0 < reserved <= time.time(),
            "The retained Planning reservation or corrected Atlas receipt differs.")
    require(args.ci_sha != DRAFT_BUDGET_BASE, "Use the pinned CI successor with the Planning budget correction.")
    m4._git("merge-base", "--is-ancestor", DRAFT_BUDGET_BASE, args.ci_sha)
    binding = {key: original[key] for key in (
        "head", "initiation_id", "initiation_key", "requested_start", "contract_id", "extracted_contract_id",
        "baseline_audit_count", "bge_versions", "exhausted_parent_sha256", "source_fingerprints", "atlas_sha",
        "original_attempt_sha", "generation_model",
    )} | {"continuation_head": args.ci_sha, "failed_planning_debit": failed,
         "draft_budget_parent_sha256": sha256(original_bytes).hexdigest()}
    if path.exists():
        require(not args.resume_draft_budget, "The remaining Planning attempt already started. Use inspect.")
        saved = json.loads(path.read_bytes())
        require(all(saved.get(key) == value for key, value in binding.items())
                and saved.get("provider_debits", {}).get("fresh-extract") == debits["fresh-extract"],
                "The recovery checkout, prior extraction debit or retained evidence changed.")
        return saved
    finished = original.get("provider_finished_at", {})
    return original | binding | {"provider_debits": {"fresh-extract": debits["fresh-extract"]},
                                 "provider_finished_at": finished | {"groq": max(finished.get("groq", 0), reserved)}}


def _require_failed_draft_budget(db, receipt):
    identity, contract = UUID(receipt["initiation_id"]), UUID(receipt["contract_id"])
    row = db.execute("""
        SELECT i.workflow_status,i.stage,i.pending_action,i.advance_id,i.advance_started_at,i.last_error_code,
               (SELECT id FROM clientlaunch.contract_revisions WHERE initiation_id=i.id ORDER BY revision_no DESC LIMIT 1),
               EXISTS(SELECT FROM clientlaunch.audit_events a WHERE a.initiation_id=i.id AND a.organization_id=i.organization_id
                    AND a.event_type='contract_confirmed' AND a.result='success' AND a.actor_profile_id=i.created_by AND a.object_id=%s),
               (SELECT count(*) FROM clientlaunch.proposal_revisions WHERE initiation_id=i.id)
        FROM clientlaunch.initiations i WHERE i.id=%s
    """, (contract, identity)).fetchone()
    require(row == ("failed", "planning", None, None, None, "planning_unavailable", contract, True, 0),
            "The confirmed Planning failure is not closed on the exact revision.")
    rows = db.execute("""
        SELECT event_type,result,object_id,details->>'contract_revision_id',details->>'advance_id',
               details->>'error_code',details->'provider_failure'
        FROM clientlaunch.audit_events WHERE initiation_id=%s AND event_type IN
            ('planning_claimed','planning_recovered','planning_failed','planning_published') ORDER BY created_at,id
    """, (identity,)).fetchall()
    require(len(rows) == 2 and rows[0][:4] == ("planning_claimed", "success", contract, str(contract))
            and rows[0][4] and rows[0][5:] == (None, None) and rows[1] == (
                "planning_failed", "failed", contract, str(contract), rows[0][4], "planning_unavailable",
                {"phase": "draft", "category": "local_budget", "exception_class": "GroqProviderError",
                 "http_status": None, "provider_status": None},
            ), "The first Planning claim and budget failure differ from the reviewed audit.")


def _reconcile_fresh(db, args, atlas, receipt):
    require(receipt is not None and receipt.get("phase") in {"fresh-extract_pending", "fresh-extract"},
            "The saved extraction is not awaiting reconciliation.")
    debits = receipt.get("provider_debits", {})
    spent = debits.get("fresh-extract", {})
    reserved = spent.get("last_groq_reservation")
    require(set(debits) == {"fresh-extract"} and spent.get("groq_requests") == 1
            and spent.get("groq_completion_ceiling") == GROQ_EXTRACTION_TOKENS
            and type(reserved) in (int, float) and 0 < reserved <= time.time(),
            "The saved extraction reservation differs from the reviewed budget.")
    identity, corrected_id = UUID(receipt["initiation_id"]), UUID(args.contract)
    start, sow = date.fromisoformat(receipt["requested_start"]), UUID(atlas["version_id"])
    row = db.execute("""
        SELECT organization_id,created_by,client_id,sow_version_id,requested_start,requested_deadline,
               workflow_status,stage,pending_action,advance_attempts,advance_id,advance_started_at
        FROM clientlaunch.initiations WHERE id=%s
    """, (identity,)).fetchone()
    require(row is not None and row[2:] == (m4.CLIENT_ID, sow, start, None, "ready", "planning", None, 1, None, None)
            and identity == _new_identity(SimpleNamespace(organization_id=row[0], profile_id=row[1]), receipt["initiation_key"])
            and identity != UUID(atlas["initiation_id"]), "Confirm the corrected revision of the exact saved initiation first.")
    org, actor = row[:2]
    revisions = db.execute("""
        SELECT id,revision_no,source,created_by,facts,evidence FROM clientlaunch.contract_revisions
        WHERE (organization_id,initiation_id)=(%s,%s) ORDER BY revision_no
    """, (org, identity)).fetchall()
    require(len(revisions) == 2 and revisions[0][1:4] == (1, "extraction", None)
            and revisions[1][:4] == (corrected_id, 2, "manager_edit", actor)
            and receipt.get("contract_id", str(revisions[0][0])) == str(revisions[0][0]),
            "The exact extraction and its manager correction are required.")
    original, corrected = [AnalysisSuccess.model_validate_json(json.dumps({"facts": r[4], "evidence": r[5]})) for r in revisions]
    audit = db.execute("""
        SELECT event_type,result,actor_kind,actor_profile_id,object_id,details->>'advance_id',details->>'attempt'
        FROM clientlaunch.audit_events WHERE (organization_id,initiation_id)=(%s,%s) ORDER BY created_at,id
    """, (org, identity)).fetchall()
    expected = [("initiation_created", identity), ("extraction_claimed", identity),
                ("extraction_completed", revisions[0][0]), ("contract_corrected", corrected_id), ("contract_confirmed", corrected_id)]
    require([(event, object_id) for event, _, _, _, object_id, _, _ in audit] == expected
            and all(entry[1:4] == ("success", "manager", actor) for entry in audit)
            and audit[1][5] is not None and audit[1][5:] == audit[2][5:] and audit[1][6] == "1",
            "Extraction, correction, or exact-revision confirmation audit differs.")
    trusted = TrustedSourceV1(sow, parse_pdf(atlas_sow()), ManagerInputsV1(client_name=CLIENT, commencement=start))
    initial_eval = evaluation_summary(m4.evaluate_atlas(original.facts, corrected=True))
    require(trusted.parsed.sha256 == atlas["sha256"] and verify_evidence(trusted, original.facts, original.evidence)
            and initial_eval == {"matched": 18, "expected": 19, "missing": ["duration"], "incorrect": [], "unexpected_count": 0},
            "The saved extraction is not the verified Atlas duration omission.")
    correction = Correction(project_duration=Quotation(page=1, text="The project duration is six weeks."))
    require(correct_snapshot(trusted, original, correction, corrected_id, actor) == corrected
            and verify_evidence(trusted, corrected.facts, corrected.evidence) and not corrected.facts.gates.planning_blocked,
            "The confirmed revision differs from the signed duration correction.")
    validate_review_snapshot(trusted, corrected)
    finished = receipt.get("provider_finished_at", {})
    return dict(phase="confirm-fresh", contract_id=str(corrected_id), extracted_contract_id=str(revisions[0][0]),
                extraction_evaluation=initial_eval, continuation_head=args.ci_sha,
                provider_finished_at=finished | {"groq": max(finished.get("groq", 0), reserved)})


def _require_unstarted_clarification(db, receipt):
    identity, contract = UUID(receipt["initiation_id"]), UUID(receipt["contract_id"])
    row = db.execute("""
        SELECT (i.workflow_status, i.stage, i.pending_action, i.advance_attempts) = ('waiting','contract','contract_review',%s)
               AND i.advance_id IS NULL AND i.advance_started_at IS NULL
               AND (SELECT count(*) FROM clientlaunch.contract_revisions r WHERE r.initiation_id=i.id)=1
               AND EXISTS (SELECT FROM clientlaunch.contract_revisions r WHERE r.initiation_id=i.id
                           AND r.id=%s AND r.revision_no=1 AND r.source='extraction')
               AND NOT EXISTS (SELECT FROM clientlaunch.clarifications c WHERE c.initiation_id=i.id)
               AND NOT EXISTS (SELECT FROM clientlaunch.audit_events a WHERE a.initiation_id=i.id
                               AND (a.event_type IN ('contract_confirmed','contract_corrected')
                                    OR left(a.event_type,14)='clarification_'))
        FROM clientlaunch.initiations i WHERE i.id=%s
    """, (MAX_EXTRACTION_ATTEMPTS, contract, identity)).fetchone()
    require(row == (True,), "The original confirmation or clarification may have persisted. Inspect before another request.")


async def _run(args, settings, db, source, atlas, failed, fingerprints, path):
    phase = args.phase
    atlas_sha = _atlas_fingerprint(db, atlas)
    require(atlas_sha == failed["atlas_sha"], "The original Atlas history differs from the reviewed failure receipt.")
    original_attempt_sha = _first_attempt(db, failed)
    scope = {"head": args.ci_sha, "source_fingerprints": fingerprints, "atlas_sha": atlas_sha,
             "original_attempt_sha": original_attempt_sha, "initiation_id": failed["initiation_id"],
             "initiation_key": failed["initiation_key"], "generation_model": MODEL}
    staging_path = path.with_name("stabilization.json")
    exhausted_path = path.with_name("planning-recovery.json")
    known_exhaustion = (phase == "inspect" and exhausted_path.exists()
                        and json.loads(exhausted_path.read_bytes()).get("head") == EXHAUSTED_BASE)
    fresh = phase in {"preflight", "reindex-bge", "retrieve", "fresh-extract", "confirm-fresh", "reconcile-fresh"} or staging_path.exists() or known_exhaustion
    parent = None
    if fresh:
        path, parent, receipt = _stabilization_receipt(args, path, scope)
        _require_exhausted_planning(db, parent)
    else:
        path, receipt = _continuation_receipt(args, path, scope)
    revisions = db.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall()
    require(revisions == [(BGE_SCHEMA,)] or phase in REPORT_PHASES and revisions == [(M6,)],
            "Apply the pinned BGE migration before executing this phase.")
    _m6_permissions(db)
    if revisions == [(BGE_SCHEMA,)]:
        verify_bge_schema(db)
    knowledge_path = exhausted_path.with_name("bge-knowledge.json")
    knowledge_binding = {"head": receipt.get("head", args.ci_sha) if fresh and receipt is not None else args.ci_sha,
                         "schema": BGE_SCHEMA, "source_fingerprints": fingerprints}
    knowledge_receipt = json.loads(knowledge_path.read_bytes()) if knowledge_path.exists() else {}
    if knowledge_receipt:
        require(all(knowledge_receipt.get(key) == value for key, value in knowledge_binding.items()),
                "The BGE journal belongs to a different pinned checkout or evidence set.")
    if phase in {"reindex-bge", "retrieve"}:
        require(fresh and receipt is None, "Complete BGE qualification before creating the fresh initiation.")
        m4.snapshot(db, atlas, successor=BGE_SCHEMA)
        knowledge_embedder(settings)
        if phase == "reindex-bge":
            require(not knowledge_receipt.get("retrieval_rankings"), "The re-index is already qualified.")
        async with m4._authenticated_window(settings, db, atlas) as (http, _, _, manager):
            if phase == "reindex-bge":
                versions, _ = await reindex(http, db, atlas, source, manager)
                knowledge_path.parent.mkdir(parents=True, exist_ok=True)
                m4._stamp(knowledge_path, knowledge_binding, versions=versions)
                print("Published eight BGE versions with 16 chunks. Run retrieve next.")
            else:
                versions, passages = current_index(db, atlas, source)
                require(knowledge_receipt.get("versions") == versions, "Use the verified re-index journal.")
                sections = await m4._collect_rankings(http, knowledge_path, knowledge_receipt, None, passages, 1)
                hits = m4._evaluate_rankings(sections, 1)
                require(hits >= 13, "The BGE top-four answerable retrieval gate failed.")
                m4._stamp(knowledge_path, knowledge_receipt, retrieval_hits=hits)
                print(f"BGE top-four answerable hits: {hits}/16. Review both no-answer cases before Planning.")
        _require_exhausted_planning(db, parent)
        return
    bge_ready = type(knowledge_receipt.get("retrieval_hits")) is int and 13 <= knowledge_receipt["retrieval_hits"] <= 16
    if bge_ready and phase in {"preflight", "fresh-extract", "reconcile-fresh", "plan", "final"}:
        versions, passages = current_index(db, atlas, source)
        require(knowledge_receipt["versions"] == versions
                and m4._evaluate_rankings(m4._ranked_sections(knowledge_receipt["retrieval_rankings"], passages), 1)
                == knowledge_receipt["retrieval_hits"], "The active BGE corpus or retrieval evidence changed.")
        if receipt is not None and "bge_versions" in receipt:
            require(receipt["bge_versions"] == versions, "The approved recovery corpus changed.")
    if phase == "preflight":
        _preflight(db, args, atlas, source, parent, settings, schema_revision=revisions[0][0], bge_ready=bge_ready)
        return
    if phase == "reconcile-fresh":
        require(bge_ready and receipt is not None and receipt.get("bge_versions") == versions,
                "The reviewed BGE corpus is required to reconcile the saved extraction.")
        m4._stamp(path, receipt, **_reconcile_fresh(db, args, atlas, receipt))
        print("Confirmed correction reconciled in the local journal. Review the BGE no-answer cases before authorizing plan.")
        return
    if phase == "inspect":
        receipt = receipt or parent
        snapshot = m4.snapshot(db, atlas, successor=BGE_SCHEMA if revisions == [(BGE_SCHEMA,)] else M6,
                               in_read_only_transaction=True)
        active = receipt if receipt and receipt.get("exhausted_parent_sha256") else failed
        state = _retry_state(db, atlas, active)
        if receipt is None and state["retry_eligible"]:
            _baseline(db, atlas, source, snapshot)
        else:
            m5._migration_grants(db, True, email=True)
        print(json.dumps({"hosted_revision": snapshot["revision"], "inventory": snapshot["counts"],
                          "retained_atlas": snapshot["atlas_state"], "continuation": state,
                          "controlled_contact_ready": _controlled_contact_ready(db, failed, settings),
                          "phase": receipt["phase"] if receipt and "phase" in receipt else "awaiting_retry",
                          "recovery_workflow_started": staging_path.exists(),
                          "bge_retrieval_hits": knowledge_receipt.get("retrieval_hits"),
                          "historical_provider_debits": failed["provider_debits"],
                          "provider_debits": receipt.get("provider_debits", {}) if receipt else {}}))
        delivery = db.execute("SELECT status FROM clientlaunch.email_deliveries WHERE initiation_id=%s",
                              (UUID(active["initiation_id"]),)).fetchall()
        failure = db.execute("""
            SELECT event_type,details->>'error_code',details#>>'{provider_failure,phase}',
                   details#>>'{provider_failure,category}',details#>>'{provider_failure,http_status}',
                   details#>>'{provider_failure,exception_class}',details#>>'{provider_failure,provider_status}',
                   details#>'{provider_failure,budget}'
            FROM clientlaunch.audit_events WHERE initiation_id=%s
              AND event_type IN ('extraction_failed','planning_failed','staffing_failed')
            ORDER BY created_at DESC LIMIT 1
        """, (UUID(active["initiation_id"]),)).fetchone()
        output = {"delivery_statuses": delivery, "latest_failure": failure[:7] if failure else None}
        if failure and isinstance(failure[-1], dict):
            names = ("estimated_prompt_tokens", "completion_cap", "operation_spent", "minute_budget", "operation_budget")
            output["latest_budget"] = {name: failure[-1][name] for name in names if type(failure[-1].get(name)) is int}
        print(json.dumps(output))
        return
    if phase == "fresh-extract":
        require(bge_ready, "Qualify the published BGE corpus before starting recovery.")
        require(receipt is not None and "phase" not in receipt, "The stabilization workflow already started. Use inspect.")
        counts = m4.snapshot(db, atlas, successor=BGE_SCHEMA)["counts"]
        require(counts[:5] + counts[6:] == [10, 19, 19, 3, 4, 8, 32, 0]
                and counts[5] >= EXHAUSTED_INVENTORY[5],
                "The hosted inventory differs from the reviewed exhausted workflow.")
        receipt["baseline_audit_count"] = counts[5]
        receipt["bge_versions"] = versions
        _preflight(db, args, atlas, source, parent, settings, bge_ready=True)
    elif phase == "extract-retry" and not fresh:
        require(receipt is None, "The Groq window already started. Use inspect and reconcile before continuing.")
        require(_retry_state(db, atlas, failed)["retry_eligible"], "The retained initiation has no reviewed extraction retry.")
        _baseline(db, atlas, source, m4.snapshot(db, atlas, successor=M6))
        receipt = scope.copy()
    else:
        order = FRESH_ORDER if fresh else ORDER
        require(phase in order, "Use only the remaining phases for this recovery journal.")
        require(receipt is not None and (args.resume_clarification or args.resume_planning
                                        or args.resume_draft_budget and receipt.get("draft_budget_parent_sha256")
                                        or receipt["phase"] == order[order.index(phase) - 1]
                                        or phase == receipt["phase"] == "final"),
                "The prerequisite is missing or this phase already started. Use inspect and reconcile before continuing.")
    if phase in {"clarify", "confirm-fresh"}:
        require(args.contract == receipt["contract_id"], "Review and identify the exact extracted contract first.")
        if args.resume_clarification:
            _require_unstarted_clarification(db, receipt)
        if phase == "confirm-fresh":
            require(receipt.get("extraction_evaluation") == {
                "matched": 19, "expected": 19, "missing": [], "incorrect": [], "unexpected_count": 0,
            }, "Resolve the Atlas findings in the workspace, then confirm and reconcile the corrected revision.")
    if args.resume_planning:
        _require_failed_planning(db, receipt)
        planning_audit = {event: count + 1 for event, count in PRIOR_AUDIT.items()}
        passages = m4._checked_corpus(db, atlas, source["versions"], planning_audit=planning_audit)
        m4._ranked_sections(receipt["retrieval_rankings"], passages)
    if args.resume_draft_budget:
        _require_failed_draft_budget(db, receipt)
    if phase in {"plan", "final"}:
        require(bge_ready and receipt.get("bge_versions") == versions,
                "The reviewed BGE recovery corpus is required.")
    if phase == "plan":
        knowledge_embedder(settings)
    if phase == "approve-project":
        require(args.proposal == receipt["proposal_id"], "Review and identify the exact staffed proposal first.")
    if phase in {"approve-email", "send-email"}:
        require(args.draft == receipt["draft_id"], "Review and identify the exact email draft first.")
    caps = ENVELOPES.get(phase, ())
    last_finished = receipt.get("provider_finished_at", {})
    pacing = {"groq": GROQ_INTERVAL} if caps else {}
    wait = max((last_finished.get(provider, 0) + interval - time.time() for provider, interval in pacing.items()), default=0)
    if wait > 0:
        require(wait <= max(pacing.values()), "Provider pacing clock changed. Inspect the retained journal.")
        await asyncio.sleep(wait)
    async with m4._authenticated_window(settings, db, atlas) as (http, _, original, manager):
        if phase == "fresh-extract":
            prior_route = f"/api/v1/initiations/{parent['initiation_id']}"
            confirmed = await m4._revision(http, prior_route, UUID(parent["contract_id"]))
            reviewed = m4.evaluate_atlas(confirmed.facts, corrected=True)
            commencement = confirmed.facts.manager_inputs.commencement
            require(str(confirmed.id) == parent["contract_id"] and commencement is not None
                    and reviewed.matched == reviewed.expected == 19 and not reviewed.unexpected_count,
                    "The existing confirmed synthetic contract or commencement differs.")
            key = str(uuid4())
            receipt.update(initiation_key=key, initiation_id=str(_new_identity(manager, key)), requested_start=commencement.isoformat())
        route = f"/api/v1/initiations/{receipt['initiation_id']}"
        if phase != "fresh-extract":
            await _check_scope(http, route, atlas, receipt, manager, retry=phase == "extract-retry",
                               clarify=phase in {"clarify", "confirm-fresh"})
        recipient = await _controlled_recipient(http, route, settings, receipt) if phase == "draft-email" else None
        if phase != "final":
            path.parent.mkdir(parents=True, exist_ok=True)
            m4._stamp(path, receipt, phase=f"{phase}_pending")
        with ExitStack() as provider_window:
            budget = PhaseBudget(path, receipt, phase) if phase in ENVELOPES else None
            if budget is not None:
                provider_window.enter_context(_provider_window(budget))
            changes = await _exercise(args, http, db, atlas, source, original, path, receipt, budget, recipient)
    require(_atlas_fingerprint(db, atlas) == atlas_sha and _first_attempt(db, failed) == original_attempt_sha,
            "The original Atlas records or historical extraction attempt changed during verification.")
    if fresh:
        _require_exhausted_planning(db, parent)
    if pacing:
        changes["provider_finished_at"] = last_finished | dict.fromkeys(pacing, time.time())
    m4._stamp(path, receipt, **changes, phase=phase)
    print(f"{phase} passed.")


def _arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--target", required=True, choices=(m4.TARGET,))
    parser.add_argument("--ci-sha", required=True, help="Successful exact-commit pinned disposable CI SHA.")
    parser.add_argument("--phase", required=True, choices=("reindex-bge", "retrieve", *FRESH_ORDER, *sorted(READ_ONLY)))
    for flag in ("confirm-live", "provider-approved", "confirm-free-tier", "confirm-no-answer-review", "approve-reindex",
                 "approve-brevo-send", "confirm-inbox", "resume-draft-budget"):
        parser.add_argument(f"--{flag}", action="store_true")
    parser.set_defaults(resume_clarification=False, resume_planning=False)
    parser.add_argument("--contract")
    parser.add_argument("--proposal")
    parser.add_argument("--draft")
    args = parser.parse_args(argv)
    provider = args.phase in ENVELOPES
    if not args.confirm_live or args.provider_approved != provider or args.confirm_free_tier != provider:
        parser.error("Confirm the live phase and authorize provider use only for a Groq phase.")
    if ((args.contract is not None) != (args.phase in {"confirm-fresh", "reconcile-fresh"})
            or args.approve_reindex != (args.phase == "reindex-bge")
            or args.confirm_no_answer_review != (args.phase == "plan")
            or args.resume_draft_budget and args.phase != "plan"
            or (args.proposal is not None) != (args.phase == "approve-project")
            or (args.draft is not None) != (args.phase in {"approve-email", "send-email"})
            or args.approve_brevo_send != (args.phase == "send-email")
            or args.confirm_inbox != (args.phase == "confirm-delivery")):
        parser.error("Supply the exact review, approval or confirmed inbox flag only in its own phase.")
    return args


def main(argv=None):
    args = _arguments(argv)
    try:
        head = m4._git("rev-parse", "HEAD") if args.phase in REPORT_PHASES else m4._checkout()
        require(head == args.ci_sha, "Use the exact checkout that passed pinned CI.")
        m4._git("merge-base", "--is-ancestor", GROQ_BASE, head)
        if args.resume_clarification:
            require(head != CLARIFICATION_BASE, "Use a pinned CI successor with the clarification correction.")
            m4._git("merge-base", "--is-ancestor", CLARIFICATION_BASE, head)
        if args.resume_planning:
            require(head != PLANNING_BASE, "Use a pinned CI successor with the Planning correction.")
            m4._git("merge-base", "--is-ancestor", PLANNING_BASE, head)
        if args.phase == "fresh-extract":
            require(head != EXHAUSTED_BASE, "Use the pinned CI successor with the stabilization corrections.")
            m4._git("merge-base", "--is-ancestor", EXHAUSTED_BASE, head)
        source, atlas, failed, fingerprints, path = _sources(args.target)
        settings = _same_target_settings(args)
        params = m4.operator_parameters(args.target, settings)
        if args.phase == "preflight":
            verify_runtime_tls(settings)
        with m4.bootstrap.connect(params) as db:
            m4.bootstrap.verify_session(db, params, "postgres")
            db.execute("SET default_transaction_read_only=on")
            if args.phase in READ_ONLY:
                with db.transaction(force_rollback=True):
                    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    asyncio.run(_run(args, settings, db, source, atlas, failed, fingerprints, path))
            else:
                require(db.execute("SELECT pg_try_advisory_lock(hashtextextended('clientlaunch:m4:window',0))").fetchone() == (True,),
                        "Another verification phase holds the operator lock.")
                asyncio.run(_run(args, settings, db, source, atlas, failed, fingerprints, path))
    except m4.GrantMismatch as error:
        if args.phase == "inspect":
            print(json.dumps({"permission_mismatch": error.summary}))
        print(str(error))
        return 1
    except m4.ManagerError as error:
        print(str(error))
        return 1
    except Exception as error:
        print(f"Verification stopped ({type(error).__name__}). Preserve receipts and run read-only inspect.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
