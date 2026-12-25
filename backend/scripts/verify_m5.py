"""Guarded continuation for the retained Atlas planning and staffed project."""

import argparse
import asyncio
import json
from argparse import Namespace
from hashlib import sha256
from importlib import import_module
from unittest.mock import patch
from uuid import UUID

from alembic import command
from alembic.config import Config

from app.core.config import Settings
from app.db.planning_records import PlanningStatus
from app.db.project_records import DecisionResult, ProjectDetail
from app.db.staffing_records import StaffedProposal, StaffingStatus
from app.integrations.database import business_database_url
from app.integrations.gemini import create_gemini_model, require_gemini_api_key
from backend.scripts import verify_m4 as m4

REVISION = "c7d2916ae4f0"
PINNED_BASE = "2987204ee18489fa5b6b40982aff1265029b0714"
M4_RESUME = "886f1d391ceca39714a7cc06f78e4544d2686e4b"
REVIEW_FILES = {
    "backend/scripts/verify_m4.py", "backend/scripts/verify_m5.py", "backend/tests/test_verify_m5.py",
    "PROJECT_HANDOFF.md", "docs/m4-hosted-verification.md", "docs/database-design.md",
}
FAILED_COUNTS = [10, 11, 11, 2, 2, 37, 8, 16, 0]
PLANNED_COUNTS = [10, 11, 11, 2, 2, 39, 8, 16, 1]
STAFFED_COUNTS = [10, 11, 11, 2, 2, 41, 8, 16, 2]
FINAL_COUNTS = [10, 11, 11, 2, 2, 43, 8, 16, 2]
M4_DEBIT = dict(embedding_requests=27, embedding_texts=35, planning_requests=2, output_ceiling=5000)
FAILED_AUDIT = {"planning_claimed": 1, "planning_failed": 1}
PLANNED_AUDIT = {"planning_claimed": 2, "planning_failed": 1, "planning_published": 1}
STAFFED_AUDIT = {"staffing_claimed": 1, "staffed_proposal_saved": 1}
PROJECT_AUDIT = {"proposal_approved": 1, "project_created": 1}
M5_AUDIT = tuple(STAFFED_AUDIT | PROJECT_AUDIT)
TABLES = ("approvals", "projects", "milestones", "tasks", "task_dependencies", "task_assignments", "capacity_reservations")
require = m4.require


def _source_receipt(receipt):
    require(receipt.get("target") == m4.TARGET and receipt.get("head") == m4.LEGACY_HEAD
            and receipt.get("resume_head") == M4_RESUME and receipt.get("phase") == "exercising"
            and receipt.get("step") == m4.PLANNING_STEP and "plan_id" not in receipt
            and all(receipt.get(key) == value for key, value in M4_DEBIT.items()),
            "The original M4 planning receipt differs from the reviewed failure.")
    evaluation = receipt.get("retrieval_evaluation", {})
    require(evaluation.get("observed_hits") == evaluation.get("observed_answerable") == 8
            and evaluation.get("full_score") == "inconclusive"
            and set(receipt.get("retrieval_rankings", {})) == {str(n) for n in range(9, 19)},
            "The retained retrieval evidence differs.")


def _reviewed_head():
    head = m4._checkout()
    m4._git("merge-base", "--is-ancestor", PINNED_BASE, head)
    changed = set(m4._git("diff", "--name-only", "--no-renames", PINNED_BASE, head).splitlines())
    require("backend/scripts/verify_m5.py" in changed and changed <= REVIEW_FILES,
            "Use a clean reviewed operator successor to the pinned application commit.")
    return head


def _migration_grants(operator, migrated, *, email=False):
    candidate = import_module("backend.migrations.versions.c7d2916ae4f0_add_staffed_projects")
    guard = operator.execute("""
        SELECT a.attnotnull,pg_get_expr(d.adbin,d.adrelid)
        FROM pg_attribute a LEFT JOIN pg_attrdef d ON (d.adrelid,d.adnum)=(a.attrelid,a.attnum)
        WHERE a.attrelid='clientlaunch.employees'::regclass AND a.attname='capacity_lock_guard'
              AND a.atttypid='boolean'::regtype AND NOT a.attisdropped
    """).fetchall()
    require(guard == ([(True, "true")] if migrated else []), "The employee lock guard differs.")
    grants = {("SELECT", "")}
    if migrated:
        grants.add(("UPDATE", "capacity_lock_guard"))
    m4._require_runtime_grants(operator, "employees", grants, "The employee grants differ.")
    if migrated:
        check = operator.execute("""
            SELECT pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid='clientlaunch.employees'::regclass AND convalidated
              AND conname='ck_employees_capacity_lock_guard'
        """).fetchall()
        require(check == [("CHECK (capacity_lock_guard)",)], "The employee lock guard constraint differs.")
    for statement in candidate._INSERTS:
        table, columns = statement.split(" ", 1)
        present = operator.execute("SELECT to_regclass(%s) IS NOT NULL", (f"clientlaunch.{table}",)).fetchone()
        require(present == (migrated,), "The hosted M5 relations do not match the verified migration phase.")
        if migrated:
            expected = {("SELECT", "")} | {("INSERT", column) for column in columns[1:-1].split(", ")}
            if email and table == "approvals":
                expected.add(("INSERT", "email_draft_id"))
            m4._require_runtime_grants(operator, table, expected, "A staffed-project table has unexpected grants.")


def _events(operator, atlas, pattern):
    return operator.execute("""
        SELECT event_type,result,details->>'error_code',details->>'contract_revision_id',
               details->>'advance_id',object_id,object_type
        FROM clientlaunch.audit_events
        WHERE initiation_id=%s AND event_type LIKE %s ORDER BY created_at,id
    """, (UUID(atlas["initiation_id"]), pattern)).fetchall()


def _planning_audit(operator, atlas, plan_id):
    rows = _events(operator, atlas, "planning%")
    expected = [("planning_claimed", "success", None), ("planning_failed", "failed", "planning_unavailable")]
    if plan_id:
        expected.extend([("planning_claimed", "success", None), ("planning_published", "success", None)])
    revision_id = atlas["corrected_revision_id"]
    require([row[:3] for row in rows] == expected and all(row[3] == revision_id for row in rows)
            and bool(rows[0][4]) and rows[0][4] == rows[1][4]
            and all(row[5:] == (UUID(revision_id), "contract_revision") for row in rows[:3]),
            "Atlas planning audit differs from the reviewed attempt.")
    if plan_id:
        require(bool(rows[2][4]) and rows[2][4] != rows[0][4] and rows[2][4] == rows[3][4]
                and rows[3][5:] == (UUID(plan_id), "proposal_revision"),
                "The second planning audit does not bind the saved proposal.")


def _check_state(operator, atlas, source, counts, state, *, migrated=False, plan_id=None):
    revision = REVISION if migrated else m4.REVISION
    observed = m4.snapshot(operator, atlas, successor=REVISION, extra_audits=M5_AUDIT)
    m4._verified_migration(observed, source["baseline"], revision=revision)
    pending = "proposal_review" if state[1] == "proposal_review" else None
    require(observed["counts"] == counts and observed["atlas_state"] == [*state, pending, None],
            "The hosted inventory or Atlas workflow differs from the reviewed phase.")
    _planning_audit(operator, atlas, plan_id)
    if plan_id:
        require(operator.execute("""
            SELECT contract_revision_id,revision_no,schema_version,validation_status
            FROM clientlaunch.proposal_revisions WHERE id=%s AND initiation_id=%s
        """, (UUID(plan_id), UUID(atlas["initiation_id"]))).fetchall() ==
                [(UUID(atlas["corrected_revision_id"]), 1, 1, "valid")], "The saved grounded draft differs.")
    passages = m4._checked_corpus(operator, atlas, source["versions"],
                                  planning_audit=PLANNED_AUDIT if plan_id else FAILED_AUDIT)
    saved = m4._ranked_sections(source["retrieval_rankings"], passages)
    require(all(expected is None or expected in saved[str(index)]
                for index, (_, expected) in enumerate(m4.RETRIEVAL_CASES[8:], 9)),
            "The retained ranking score differs from the reviewed run.")
    _migration_grants(operator, migrated)


def _project_counts(operator):
    return tuple(operator.execute("SELECT " + ",".join(
        f"(SELECT count(*) FROM clientlaunch.{table})" for table in TABLES
    )).fetchone())


def _budget(path, receipt, interval, *, planning):
    def record(**counts):
        charge = {key: M4_DEBIT[key] + value if key in ("planning_requests", "output_ceiling") else value
                  for key, value in counts.items()} if planning else counts
        m4._stamp(path, receipt, **({"m4_budget": charge} if planning else {"m5_budget": charge}))

    if planning:
        return m4.ProviderBudget(interval, record, embeddings=27, embedding_texts=35, generation_caps=(800, 4200))
    return m4.ProviderBudget(interval, record, generation_caps=(800, 800, 2200), allow_embeddings=False)


async def _plan(settings, operator, atlas, source, path, receipt, interval):
    async with m4._authenticated_window(settings, operator, atlas) as (http, initiation, revision, _):
        route = f"{initiation}/planning"
        current = PlanningStatus.model_validate_json((await m4._request(http, "GET", route)).content)
        require(current.available and current.contract_revision_id == revision.id and current.attempts == 1
                and current.stage == "planning" and current.workflow_status == "failed"
                and current.error_code == "planning_unavailable" and current.plan is None and current.advance_id is None,
                "The authorized API does not report the reviewed first failure.")
        budget = _budget(path, receipt, interval, planning=True)
        m4._stamp(path, receipt, phase="planning_pending")
        # Leave draft repair disabled and reject a fourth tool query before embedding anything for it.
        with m4._hook_provider(budget), patch("app.planning.MAX_REPAIRS", 0), patch("app.planning.MAX_TOOL_CALLS", 3):
            response = await m4._request(http, "POST", route,
                                         json={"expected_revision_id": str(revision.id), "expected_attempt": 1})
        status = PlanningStatus.model_validate_json(response.content)
        m4._check_planning_failure(status, revision.id, attempt=2)
        plan_id = await m4._verify_plan(http, initiation, revision, set(source["versions"]), attempt=2)
        require(status.plan is not None and str(status.plan.id) == plan_id
                and budget.planning == 2 and budget.embeddings - 27 == status.plan.validation.retrieval_calls
                and budget.embedding_texts - 35 == status.plan.validation.retrieval_calls,
                "Saved Atlas draft differs from this planning call or its reserved budget.")
        _check_state(operator, atlas, source, PLANNED_COUNTS, ("ready", "staffing"), plan_id=plan_id)
        m4._stamp(path, receipt, phase="planned", plan_id=plan_id)


async def _allocate(settings, operator, atlas, source, path, receipt, interval):
    async with m4._authenticated_window(settings, operator, atlas) as (http, initiation, revision, _):
        route = f"{initiation}/staffing"
        current = StaffingStatus.model_validate_json((await m4._request(http, "GET", route)).content)
        require(current.can_allocate and current.attempts == 0 and current.advance_id is None
                and current.latest is None and current.project_id is None
                and current.base_plan is not None and str(current.base_plan.id) == receipt["plan_id"]
                and current.base_plan.contract_revision_id == revision.id, "Staffing source or attempt has changed.")
        budget = _budget(path, receipt, interval, planning=False)

        def build_model(*args, **kwargs):
            model = create_gemini_model(*args, **kwargs)
            budget.hook(model.client)
            return model

        m4._stamp(path, receipt, phase="allocation_pending", m5_budget={})
        with m4._hook_provider(budget), patch("app.allocation_processing.create_gemini_model", build_model):
            response = await m4._request(http, "POST", route, json={"expected_revision_id": receipt["plan_id"],
                                                                    "expected_attempt": 0})
        staffed = StaffingStatus.model_validate_json(response.content)
        require(staffed.latest is not None and staffed.latest.approvable and staffed.latest.plan.schedule.feasible
                and staffed.attempts == 1 and budget.planning == 3 and budget.embeddings == 0
                and staffed.latest.contract_revision_id == revision.id
                and str(staffed.latest.plan.base_plan_id) == receipt["plan_id"],
                "Allocation did not save a feasible proposal. Inspect saved status and preserve the receipt.")
        proposal_id = str(staffed.latest.id)
        _check_state(operator, atlas, source, STAFFED_COUNTS, ("waiting", "proposal_review"),
                     migrated=True, plan_id=receipt["plan_id"])
        _staffing_audit(operator, atlas, receipt | {"proposal_id": proposal_id})
        m4._stamp(path, receipt, phase="staffed", proposal_id=proposal_id)
        schedule = staffed.latest.plan.schedule
        print(f"Review proposal {staffed.latest.id} in Staffing and Scheduling before approval.")
        print(f"Feasible schedule: {len(schedule.tasks)} tasks and "
              f"{sum(len(task.reservations) for task in schedule.tasks)} daily reservations.")


def _verify_project(project, proposal, atlas):
    schedule, draft = proposal.plan.schedule, proposal.plan.draft
    require(project.initiation_id == UUID(atlas["initiation_id"]) and project.proposal_revision_id == proposal.id
            and schedule.window is not None and (project.start_date, project.deadline) ==
            (schedule.window.start, schedule.window.deadline), "Project source or dates differ.")
    phases = {row.local_key: row for row in project.milestones}
    tasks = {row.local_key: row for row in project.tasks}
    require(len(project.tasks) == len(tasks) == len(draft.tasks)
            and len(project.milestones) == len(phases) == len(draft.milestones), "Project task or milestone counts differ.")
    for number, title in enumerate(draft.milestones, 1):
        row = phases[str(number)]
        require((row.title, row.due_date) == (title, schedule.milestone_dates[str(number)]), "Project milestone differs.")
    for task in schedule.tasks:
        row, original = tasks[str(task.task)], draft.tasks[task.task - 1]
        require((row.title, row.employee_id, row.planned_start, row.planned_end, row.effort_minutes, row.reservations,
                 row.milestone_id, row.requirements, row.source_refs) ==
                (original.title, task.employee_id, task.start, task.end, original.effort_minutes, task.reservations,
                 phases[str(original.milestone)].id, original.requirements,
                 [draft.sources[index - 1].chunk_id for index in original.sources])
                and set(row.prerequisites) == {tasks[str(index)].id for index in original.prerequisites}
                and sum(day.minutes for day in row.reservations) == original.effort_minutes,
                "The committed task, evidence, dependency or approved reservations differ.")


async def _approve(settings, operator, atlas, source, path, receipt, proposal_id):
    async with m4._authenticated_window(settings, operator, atlas) as (http, initiation, revision, _):
        route = f"{initiation}/proposals/{proposal_id}"
        saved = StaffedProposal.model_validate_json((await m4._request(http, "GET", route)).content)
        require(saved.id == proposal_id and saved.approvable and saved.contract_revision_id == revision.id
                and str(saved.plan.base_plan_id) == receipt["plan_id"], "The reviewed exact proposal cannot be approved.")
        m4._stamp(path, receipt, phase="approval_pending")
        response = await m4._request(http, "POST", f"{initiation}/decision",
                                     json={"expected_revision_id": str(proposal_id), "decision": "approve"})
        outcome = DecisionResult.model_validate_json(response.content)
        require(outcome.project_id is not None and outcome.proposal_revision_id == proposal_id
                and outcome.decision == "approve", "Approval did not return the exact project.")
        project = ProjectDetail.model_validate_json((await m4._request(http, "GET", f"/api/v1/projects/{outcome.project_id}")).content)
        require(project.id == outcome.project_id, "Project readback identity differs.")
        _verify_project(project, saved, atlas)
        expected = (1, 1, len(project.milestones), len(project.tasks), sum(len(t.prerequisites) for t in project.tasks),
                    len(project.tasks), sum(len(t.reservations) for t in project.tasks))
        _check_state(operator, atlas, source, FINAL_COUNTS, ("ready", "communication"),
                     migrated=True, plan_id=receipt["plan_id"])
        require(_project_counts(operator) == expected, "Final project inventory differs.")
        _staffing_audit(operator, atlas, receipt, str(project.id))
        m4._stamp(path, receipt, phase="complete", project_id=str(project.id), project_counts=list(expected))


def _staffing_audit(operator, atlas, receipt, project_id=None):
    expected = {("staffing_claimed", UUID(receipt["plan_id"]), "proposal_revision"),
                ("staffed_proposal_saved", UUID(receipt["proposal_id"]), "proposal_revision")}
    rows = _events(operator, atlas, "%")
    if project_id:
        expected |= {("proposal_approved", UUID(receipt["proposal_id"]), "proposal_revision"),
                     ("project_created", UUID(project_id), "project")}
        approved = operator.execute("""
            SELECT a.decision,a.proposal_revision_id FROM clientlaunch.projects p
            JOIN clientlaunch.approvals a ON (a.organization_id,a.initiation_id,a.id)=(p.organization_id,p.initiation_id,p.approval_id)
            WHERE p.id=%s AND p.initiation_id=%s
        """, (UUID(project_id), UUID(atlas["initiation_id"]))).fetchall()
        require(approved == [("approve", UUID(receipt["proposal_id"]))], "Saved approval differs from the project.")
    actual = [(row[0], *row[5:]) for row in rows if row[0] in M5_AUDIT and row[1] == "success"]
    require(len(actual) == len(expected) and set(actual) == expected, "The staffed project audit differs.")


def _paths(target):
    root = (m4.REPO / ".cache").resolve()
    paths = (root / "m4-hosted-verification" / target / "state.json",
             root / "m3-atlas-verification" / target / "state.json",
             root / "m5-hosted-verification" / target / "state.json")
    for path in paths:
        require(path.resolve().is_relative_to(root) and not path.is_symlink(), "Unsafe operator receipt path.")
    m4._git("check-ignore", "--", str(paths[2].relative_to(m4.REPO)))
    return paths


def _inspect(operator, atlas, source, receipt):
    observed = m4.snapshot(operator, atlas, successor=REVISION, extra_audits=M5_AUDIT)
    print(f"Revision {observed['revision']}, Atlas state {observed['atlas_state'][:3]}, "
          f"inventory {observed['counts']}, receipt phase {receipt['phase']}.")
    print(f"Provider reservations: M4 {receipt['m4_budget']}, M5 {receipt.get('m5_budget', {})}.")
    planning = [(row[0], row[1], row[2] if row[2] in m4.PLAN_FAILURES else None)
                for row in _events(operator, atlas, "planning%")]
    print(f"Atlas planning audit: {planning}.")
    if observed["revision"] == REVISION:
        print(f"M5 counts by {TABLES}: {_project_counts(operator)}.")
    if receipt["phase"] == "complete":
        _check_state(operator, atlas, source, FINAL_COUNTS, ("ready", "communication"),
                     migrated=True, plan_id=receipt["plan_id"])
        require(list(_project_counts(operator)) == receipt["project_counts"], "Final committed inventory drifted.")
        _staffing_audit(operator, atlas, receipt, receipt["project_id"])
        print(f"Verified committed project {receipt['project_id']} and proposal {receipt['proposal_id']}.")


def _run(args, operator, settings, head, paths, original):
    source_path, prior_path, path = paths
    source_bytes = source_path.read_bytes()
    fingerprint = sha256(source_bytes).hexdigest()
    source = json.loads(source_bytes)
    _source_receipt(source)
    atlas = json.loads(prior_path.read_bytes())
    require(atlas.get("target") == args.target and atlas.get("pending") is None
            and atlas.get("recovery_state") == ["failed", "contract", "extraction_attempts_exhausted"],
            "The reviewed retained Atlas receipt is required.")
    if args.phase != "inspect":
        require(operator.execute("SELECT pg_try_advisory_lock(hashtextextended('clientlaunch:m4:window',0))")
                .fetchone() == (True,), "Another verification phase holds the operator lock.")
        require(source_path.read_bytes() == source_bytes, "The original M4 receipt changed.")
        require(m4.bootstrap.private_env() == original, "The reviewed root configuration changed.")
    if args.phase == "preflight":
        require(not path.exists(), "A consolidated receipt already exists. Use inspect.")
        _check_state(operator, atlas, source, FAILED_COUNTS, ("failed", "planning"))
        path.parent.mkdir(parents=True, exist_ok=True)
        m4._stamp(path, {}, head=head, target=args.target, source_sha256=fingerprint,
                  phase="preflight", m4_budget=M4_DEBIT)
        return
    if args.phase == "inspect" and not path.exists():
        _inspect(operator, atlas, source, {"phase": "not_started", "m4_budget": M4_DEBIT})
        return
    receipt = json.loads(path.read_bytes())
    require((receipt.get("head"), receipt.get("target"), receipt.get("source_sha256")) ==
            (head, args.target, fingerprint), "The consolidated receipt or its original M4 evidence differs.")
    if args.phase == "inspect":
        _inspect(operator, atlas, source, receipt)
        return
    expected_phase = {"plan": "preflight", "apply": "planned", "postflight": "applying",
                      "allocate": "migrated", "approve": "staffed"}[args.phase]
    require(receipt["phase"] == expected_phase, "The requested phase has already started or its prerequisite is missing. Inspect.")
    if args.phase == "plan":
        require(receipt["m4_budget"] == M4_DEBIT, "The original provider debits changed.")
        _check_state(operator, atlas, source, FAILED_COUNTS, ("failed", "planning"))
        asyncio.run(_plan(settings, operator, atlas, source, path, receipt, args.provider_interval_seconds))
    elif args.phase in ("apply", "postflight", "allocate"):
        migrated = args.phase != "apply"
        _check_state(operator, atlas, source, PLANNED_COUNTS, ("ready", "staffing"),
                     migrated=migrated, plan_id=receipt["plan_id"])
        if args.phase == "apply":
            m4._stamp(path, receipt, phase="applying")
            command.upgrade(Config(str(m4.REPO / "backend/alembic.ini"), cmd_opts=Namespace(
                x=[f"target={args.target}", "apply=true"],
            )), REVISION)
        elif args.phase == "postflight":
            require(_project_counts(operator) == (0,) * len(TABLES), "New staffed-project relations are not empty.")
            m4._stamp(path, receipt, phase="migrated")
        else:
            require(_project_counts(operator) == (0,) * len(TABLES), "Unexpected committed staffing inventory.")
            asyncio.run(_allocate(settings, operator, atlas, source, path, receipt, args.provider_interval_seconds))
    else:
        require(str(args.proposal) == receipt["proposal_id"], "The supplied proposal is not the saved verification proposal.")
        _check_state(operator, atlas, source, STAFFED_COUNTS, ("waiting", "proposal_review"),
                     migrated=True, plan_id=receipt["plan_id"])
        _staffing_audit(operator, atlas, receipt)
        require(_project_counts(operator) == (0,) * len(TABLES), "A project or prior approval already exists. Inspect.")
        asyncio.run(_approve(settings, operator, atlas, source, path, receipt, args.proposal))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--target", choices=(m4.TARGET,), required=True)
    parser.add_argument("--phase", choices=("preflight", "plan", "apply", "postflight", "allocate", "approve", "inspect"),
                        required=True)
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--confirm-pinned-ci", action="store_true")
    parser.add_argument("--apply-approved", action="store_true")
    parser.add_argument("--provider-approved", action="store_true")
    parser.add_argument("--confirm-free-tier", action="store_true")
    parser.add_argument("--provider-interval-seconds", type=int)
    parser.add_argument("--proposal", type=UUID)
    args = parser.parse_args(argv)
    provider = args.phase in ("plan", "allocate")
    if (not args.confirm_live or not args.confirm_pinned_ci or args.apply_approved != (args.phase == "apply")
            or (args.proposal is not None) != (args.phase == "approve")):
        parser.error("Live and pinned CI confirmations are required. Apply and approval require their exact phase arguments.")
    if args.provider_approved != provider or args.confirm_free_tier != provider or (
        provider and not 1 <= (args.provider_interval_seconds or 0) <= 60
    ) or (not provider and args.provider_interval_seconds is not None):
        parser.error("Only model phases accept separate provider approval, Free-tier confirmation and pacing from 1 to 60 seconds.")
    try:
        head = _reviewed_head()
        paths = _paths(args.target)
        original = m4.bootstrap.private_env()
        config = m4.target_config(args.target)
        settings = m4.verified_runtime_settings(args.target)
        local = Settings(_env_file=m4.REPO / ".env")
        params = m4.operator_parameters(args.target, settings)
        roles = m4.bootstrap.custom_connections(params, config)
        migration = business_database_url(local, purpose="migration")
        approved = roles[m4.bootstrap.MIGRATOR]
        require((migration.username, migration.host, migration.password, migration.query["sslrootcert"]) ==
                (approved["user"], approved["host"], approved["password"], approved["sslrootcert"]),
                "The effective migrator URL differs from the reviewed target.")
        if provider:
            require(require_gemini_api_key(local).get_secret_value() == config.get("CLIENTLAUNCH_GEMINI_API_KEY"),
                    "The effective Gemini key must come from the reviewed root configuration.")
            require((local.planning_model if args.phase == "plan" else local.allocation_model) == m4.MODEL,
                    "Configure the reviewed planning or allocation model.")
            if args.phase == "plan":
                require((local.gemini_embedding_model, local.gemini_embedding_dimensions) ==
                        (m4.EMBEDDING_MODEL, m4.EMBEDDING_DIMENSIONS), "Configure the exact M4 embedding profile.")
        settings = settings.model_copy(update={"generation_provider": "gemini", "groq_api_key": None,
                                               "planning_model": m4.MODEL, "allocation_model": m4.MODEL,
                                               "gemini_api_key": local.gemini_api_key if provider else None,
                                               "gemini_embedding_model": m4.EMBEDDING_MODEL,
                                               "gemini_embedding_dimensions": m4.EMBEDDING_DIMENSIONS,
                                               "langsmith_tracing": False})
        with m4.bootstrap.connect(params) as operator:
            m4.bootstrap.verify_session(operator, params, "postgres")
            for role in (m4.bootstrap.MIGRATOR, m4.bootstrap.RUNTIME):
                with m4.bootstrap.connect(roles[role]) as db, db.transaction(force_rollback=True):
                    db.execute("SET TRANSACTION READ ONLY")
                    m4.bootstrap.verify_session(db, roles[role], role)
                    if role == m4.bootstrap.RUNTIME:
                        require(db.execute("SELECT 1 - ('[1,0]'::extensions.vector "
                                           "OPERATOR(extensions.<=>) '[1,0]'::extensions.vector)").fetchone() == (1.0,),
                                "The runtime cannot use exact cosine retrieval.")
            _run(args, operator, settings, head, paths, original)
        print(f"M5 operator phase {args.phase} finished.")
        return 0
    except m4.ManagerError as error:
        print(str(error))
    except Exception:
        print("Verification stopped. Preserve both receipts and reconcile in the read-only inspect phase.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
