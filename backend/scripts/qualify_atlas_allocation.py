"""Exercise isolated Allocation against an injected snapshot in offline regression tests."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID


from app.allocation import MAX_EMPLOYEES, AllocationProviderError, propose_assignments
from app.contract_analysis.schemas import ContractFactsV1
from app.core.config import Settings
from app.db.staffing_records import availability_snapshot, recommend_schedule
from app.integrations.generation import create_generation_model, generation_available
from app.planning import Draft
from app.scheduling import Assignment, Reservations, Resource, Schedule, WorkWindow
from backend.scripts.verify_integration import PhaseBudget, _provider_window
from backend.scripts.verify_m4 import ManagerError, REPO, _git, _stamp, require


ATLAS_SKILLS = ("data-engineering", "machine-learning", "business-analysis", "ui-ux-design", "data-engineering")


@dataclass(frozen=True)
class AtlasSnapshot:
    facts: ContractFactsV1
    draft: Draft
    window: WorkWindow
    directory: dict[UUID, Resource]
    booked: Reservations

    def roster(self, skills: list[str], limit: int) -> dict[UUID, Resource]:
        required = set(skills)
        resources = (item for item in self.directory.values() if required <= item.skills)
        return {item.id: item for item in list(resources)[:limit]}

    def find(self, skills: list[str]) -> list[dict]:
        return [{"id": str(item.id), "skills": sorted(item.skills)} for item in self.roster(skills, MAX_EMPLOYEES).values()]

    def capacity(self, employees: list[UUID], window: WorkWindow) -> list[dict]:
        directory = {identity: self.directory[identity] for identity in employees}
        return [{"id": str(item.id), "weekly_minutes": item.weekly_minutes,
                 "remaining_minutes_by_workday": [day.minutes for day in item.remaining]}
                for item in availability_snapshot(directory, window, self.booked)]

    def schedule(self, preferences: list[Assignment]) -> Schedule:
        return recommend_schedule(self.facts, self.draft, preferences, self.roster, lambda _employees, _window: self.booked)


def _qualify(snapshot: AtlasSnapshot, settings: Settings, path: Path) -> bool:
    require(settings.generation_provider == "groq" and generation_available(settings, None), "Configure the Groq generation key.")
    require(path.resolve() == path and not path.with_suffix(".tmp").is_symlink(), "Unsafe qualification receipt path.")
    _git("check-ignore", "--", str(path.relative_to(REPO)))
    path.parent.mkdir(parents=True, exist_ok=True)
    receipt = {"phase": "started", "checkout_head": _git("rev-parse", "HEAD"),
               "working_tree_dirty": bool(_git("status", "--porcelain")),
               "plan_sha256": sha256(snapshot.draft.model_dump_json().encode()).hexdigest()}
    try:
        with path.open("x", encoding="utf-8") as file:
            json.dump(receipt, file)
    except FileExistsError:
        raise ManagerError("A qualification receipt already exists. Review its saved outcome before authorizing another attempt.") from None
    budget = PhaseBudget(path, receipt, "allocate")
    settings = settings.model_copy(update={"groq_token_budget": min(settings.groq_token_budget, 7500)})
    try:
        # The snapshot is immutable for this run and the database transaction has closed.
        with _provider_window(budget):
            model = create_generation_model(settings, None, 30, None)
            preferences = propose_assignments(snapshot.draft, snapshot.window, model, snapshot.find, snapshot.capacity, lambda: None)
        schedule = snapshot.schedule(preferences)
    except Exception as error:
        failure = error.details if isinstance(error, AllocationProviderError) else {"exception_class": type(error).__name__}
        _stamp(path, receipt, phase="failed", failure=failure)
        print("Qualification stopped. Review the sanitized local receipt before authorizing another attempt.")
        return False
    scheduled = len(schedule.tasks)
    passed = scheduled == len(ATLAS_SKILLS) and schedule.feasible
    _stamp(path, receipt, phase="passed" if passed else "needs_review", model_preferences=len(preferences),
           scheduled=scheduled, issues=[issue.model_dump(mode="json") for issue in schedule.issues])
    print(f"Allocation scheduled {scheduled}/{len(ATLAS_SKILLS)} tasks with {budget.groq_requests} Groq requests. "
          f"Feasible: {schedule.feasible}. Local receipt saved.")
    return passed
