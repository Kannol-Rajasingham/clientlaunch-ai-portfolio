"""Deterministic weekday scheduling and exact reservation validation."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from heapq import heapify, heappop, heappush
import re
from typing import Annotated
from uuid import UUID

from pydantic import Field

from app.contract_analysis.schemas import ContractFactsV1, StrictModel
from app.contract_analysis.validation import working_offset
from app.planning import Draft

MAX_WINDOW_DAYS = 366
DAY = timedelta(days=1)


class WorkWindow(StrictModel):
    start: date
    deadline: date


class Assignment(StrictModel):
    task: Annotated[int, Field(ge=1, le=32)]
    employee_id: Annotated[UUID, Field(strict=False)]


class DayMinutes(StrictModel):
    date: date
    minutes: int


class ScheduledTask(Assignment):
    start: date
    end: date
    reservations: list[DayMinutes]


class ScheduleIssue(StrictModel):
    code: str
    task: int | None = None


class Schedule(StrictModel):
    window: WorkWindow | None
    tasks: list[ScheduledTask]
    milestone_dates: dict[str, date]
    issues: list[ScheduleIssue]

    @property
    def feasible(self) -> bool:
        return not self.issues and self.window is not None


@dataclass(frozen=True, slots=True)
class Resource:
    id: UUID
    name: str
    skills: frozenset[str]
    weekly_minutes: int


def skill_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")


def workdays(start: date, end: date):
    for offset in range((end - start).days + 1):
        current = start + timedelta(days=offset)
        if current.weekday() < 5:
            yield current


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def daily_limit(weekly: int, day: date) -> int:
    regular, remainder = divmod(weekly, 5)
    return regular + int(day.weekday() < remainder) if day.weekday() < 5 else 0


def project_window(facts: ContractFactsV1) -> WorkWindow | None:
    starts = {facts.manager_inputs.commencement} - {None}
    deadlines = {facts.manager_inputs.deadline} - {None}
    project_times = [time for time in facts.timeline if time.target_id is None]
    starts.update(time.resolved_date for time in project_times if time.relation == "start" and time.resolved_date)
    deadlines.update(time.resolved_date for time in project_times if time.relation in ("due", "finish") and time.resolved_date)
    if len(starts) != 1:
        return None
    start = starts.pop()
    try:
        for time in project_times:
            if time.kind == "duration" and time.amount is not None:
                if time.unit == "weeks":
                    deadlines.add(start + timedelta(weeks=time.amount))
                elif time.unit == "calendar_days":
                    deadlines.add(start + timedelta(days=time.amount))
                elif time.unit == "working_days":
                    deadlines.add(working_offset(start, time.amount))
                else:
                    return None
        deadline = min(deadlines, default=None)
        if deadline is None or not 0 <= (deadline - start).days < MAX_WINDOW_DAYS or deadline == date.max:
            return None
    except OverflowError:
        return None
    return WorkWindow(start=start, deadline=deadline)


def ordered_tasks(draft: Draft) -> list[int] | None:
    parents = {number: set(task.prerequisites) for number, task in enumerate(draft.tasks, 1)}
    children: dict[int, list[int]] = {number: [] for number in parents}
    for number, required in parents.items():
        if not required <= parents.keys() or len(required) != len(draft.tasks[number - 1].prerequisites):
            return None
        for parent in required:
            children[parent].append(number)
    ready = [number for number, required in parents.items() if not required]
    heapify(ready)
    order = []
    while ready:
        number = heappop(ready)
        order.append(number)
        for child in children[number]:
            parents[child].remove(number)
            if not parents[child]:
                heappush(ready, child)
    return order if len(order) == len(parents) else None


def task_window(draft: Draft, number: int, window: WorkWindow) -> WorkWindow:
    task = draft.tasks[number - 1]
    targets = set(task.requirements)
    # A deliverable's due/finish date also bounds the tasks grouped with its implementation.
    milestone_targets = {item for related in draft.tasks if related.milestone == task.milestone
                         for item in related.requirements}
    start, end = window.start, window.deadline
    for time in draft.timeline:
        if time.resolved_date is None:
            continue
        if time.target_id in targets and time.relation == "start":
            start = max(start, time.resolved_date)
        if time.target_id in milestone_targets and time.relation in ("due", "finish"):
            end = min(end, time.resolved_date)
    return WorkWindow(start=start, deadline=end)


Reservations = dict[tuple[UUID, date], int]


def residual(resource: Resource, day: date, reservations: Reservations, weekly: dict[tuple[UUID, date], int]) -> int:
    return max(0, min(daily_limit(resource.weekly_minutes, day) - reservations.get((resource.id, day), 0),
                      resource.weekly_minutes - weekly.get((resource.id, monday(day)), 0)))


def weekly_totals(reservations: Reservations) -> Counter:
    totals = Counter()
    for (employee, day), minutes in reservations.items():
        totals[employee, monday(day)] += minutes
    return totals


@dataclass(frozen=True, slots=True)
class AllocationCandidates:
    by_task: dict[int, list[UUID]]
    truncated_tasks: frozenset[int]
    earliest_finish: bool = False


def _reserve(resource: Resource, start: date, deadline: date, effort: int,
             booked: Reservations, weekly: Counter) -> list[DayMinutes]:
    days: list[DayMinutes] = []
    task_weeks: Counter = Counter()
    for day in workdays(start, deadline):
        week = monday(day)
        minutes = min(effort, residual(resource, day, booked, weekly),
                      resource.weekly_minutes - weekly[resource.id, week] - task_weeks[week])
        if minutes > 0:
            days.append(DayMinutes(date=day, minutes=minutes))
            effort -= minutes
            task_weeks[week] += minutes
        if effort == 0:
            return days
    return []


def _recommend(candidates: AllocationCandidates, task: int, effort: int, start: date, deadline: date,
               resources: dict[UUID, Resource], booked: Reservations, weekly: Counter) -> tuple[UUID | None, list[DayMinutes]]:
    options = (
        (employee, days) for employee in candidates.by_task[task]
        if (days := _reserve(resources[employee], start, deadline, effort, booked, weekly))
    )
    if candidates.earliest_finish:
        return min(options, key=lambda option: option[1][-1].date, default=(None, []))
    return next(options, (None, []))


def schedule_plan(
    facts: ContractFactsV1, draft: Draft, assignments: list[Assignment], resources: dict[UUID, Resource],
    committed: Reservations, approved: Schedule | None = None, *, candidates: AllocationCandidates | None = None,
) -> Schedule:
    window = project_window(facts)
    order = ordered_tasks(draft)
    results: dict[int, ScheduledTask] = {}
    milestones: dict[str, date] = {}
    issues: list[ScheduleIssue] = []

    def issue(code: str, number: int | None = None) -> None:
        issues.append(ScheduleIssue(code=code, task=number))

    if (facts.gates.scheduling_blocked or window is None
            or any(time.state == "stated" and time.relation in ("start", "due", "finish") and time.resolved_date is None
                   for time in facts.timeline)
            or any(time.state == "stated" and time.kind == "duration" and time.target_id is not None
                   for time in facts.timeline)):
        issue("contract_dates_unresolved")
    for skill in facts.facts:
        if skill.kind != "explicit_skills" or skill.state != "stated" or skill.modality == "optional":
            continue
        task_skills = [{skill_key(name) for name in task.skills} for task in draft.tasks
                       if skill.target_id is None or skill.target_id in task.requirements]
        required = skill_key(skill.value or "")
        represented = any(required in keys for keys in task_skills) if skill.target_id is None else (
            bool(task_skills) and all(required in keys for keys in task_skills)
        )
        if not required or not represented:
            issue("contract_skill_unmapped")
    if order is None or not draft.tasks or any(not 1 <= task.milestone <= len(draft.milestones) for task in draft.tasks):
        issue("invalid_dependency_graph")
    chosen = {item.task: item.employee_id for item in assignments}
    if len(chosen) != len(assignments) or not chosen.keys() <= set(range(1, len(draft.tasks) + 1)):
        issue("invalid_assignment_reference")
    if issues or window is None or order is None:
        return Schedule(window=window, tasks=[], milestone_dates={}, issues=issues)

    booked = committed.copy()
    weekly = weekly_totals(booked)
    exact = {item.task: item.reservations for item in approved.tasks} if approved is not None else None
    for number in order:
        task = draft.tasks[number - 1]
        employee_id = chosen.get(number)
        resource = resources.get(employee_id) if employee_id is not None else None
        if candidates is None:
            if resource is None or employee_id is None:
                issue("unassigned" if employee_id is None else "employee_unavailable", number)
                continue
            if not {skill_key(skill) for skill in task.skills} <= resource.skills:
                issue("skill_gap", number)
                continue
        if not set(task.prerequisites) <= results.keys():
            issue("prerequisite_unresolved", number)
            continue
        bounds = task_window(draft, number, window)
        start = max([bounds.start, *(results[parent].end + DAY for parent in task.prerequisites)])
        if candidates is not None:
            employee_id, days = _recommend(candidates, number, task.effort_minutes, start, bounds.deadline,
                                           resources, booked, weekly)
            if employee_id is None:
                if not candidates.by_task[number]:
                    code = "no_active_skill_match"
                elif number in candidates.truncated_tasks:
                    code = "staffing_search_limit"
                else:
                    code = "insufficient_capacity_before_deadline"
                issue(code, number)
                continue
        elif exact is None:
            days = _reserve(resource, start, bounds.deadline, task.effort_minutes, booked, weekly)
        else:
            days = exact.get(number, [])
            task_weeks: Counter = Counter()
            for day in days:
                task_weeks[monday(day.date)] += day.minutes
            if (list(item.date for item in days) != sorted({item.date for item in days})
                    or any(not start <= item.date <= bounds.deadline
                           or not 1 <= item.minutes <= residual(resource, item.date, booked, weekly) for item in days)
                    or any(weekly[employee_id, week] + minutes > resource.weekly_minutes
                           for week, minutes in task_weeks.items())):
                issue("approved_reservation_conflict", number)
                continue
        if not days or sum(item.minutes for item in days) != task.effort_minutes:
            issue("insufficient_capacity_before_deadline" if exact is None else "invalid_approved_effort", number)
            continue
        for day in days:
            key = (employee_id, day.date)
            booked[key] = booked.get(key, 0) + day.minutes
            weekly[employee_id, monday(day.date)] += day.minutes
        results[number] = ScheduledTask(task=number, employee_id=employee_id, start=days[0].date, end=days[-1].date,
                                        reservations=days)
        milestone = str(task.milestone)
        milestones[milestone] = max(days[-1].date, milestones.get(milestone, days[-1].date))
    if not issues:
        for timing in facts.timeline:
            if timing.resolved_date is None or timing.relation not in ("start", "finish"):
                continue
            if timing.target_id is None:
                actual = window.start if timing.relation == "start" else max(item.end for item in results.values())
            else:
                affected = [item for number, item in results.items()
                            if timing.target_id in draft.tasks[number - 1].requirements]
                if not affected:
                    continue
                actual = min(item.start for item in affected) if timing.relation == "start" else max(item.end for item in affected)
            if actual != timing.resolved_date:
                issue("contract_fixed_date_mismatch")
    schedule = Schedule(window=window, tasks=sorted(results.values(), key=lambda item: item.task),
                        milestone_dates=milestones, issues=issues)
    if approved is not None and schedule != approved and not schedule.issues:
        issue("approved_schedule_changed")
        schedule.issues = issues
    return schedule
