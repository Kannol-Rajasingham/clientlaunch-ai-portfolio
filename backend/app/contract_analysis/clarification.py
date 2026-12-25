"""Ask grounded questions and rebuild readiness after an attributed reply."""

from datetime import date, datetime
from hashlib import sha256
from re import escape, search
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.contract_analysis.schemas import (
    MAX_QUOTES, AnalysisSuccess, ClarificationEvidence, ContractFact, ContractFactsV1, ExplicitConfirmation, InformationIssue,
)
from app.contract_analysis.validation import (
    _UNRESOLVED, AnalysisError, collect_conflicts, collect_gaps, explicit_dates, ordered_issues, readiness,
    resolve_timing,
)

Resolution = Literal["record_only", "commencement", "deadline", "objective", "scope", "timing", "term", "alternative", "prerequisite"]
ReplySource = Literal["manager_input", "recorded_client_reply"]


class ClarificationError(ValueError):
    pass


class Question(BaseModel):
    key: str
    issue: InformationIssue
    question: str
    evidence_ids: list[str]
    resolutions: list[Resolution]


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    source: ReplySource
    response: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    resolution: Resolution = "record_only"
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)] | None = None
    confirm: ExplicitConfirmation


_WORDING = {
    "objective_missing": "What objective should this project achieve?",
    "actionable_scope_missing": "What deliverable or work is required under this contract?",
    "deadline_or_duration_missing": "What is the confirmed project deadline?",
    "commencement_missing": "What date confirms project commencement?",
    "relative_timing_unresolved": "Which date resolves the timing referenced by the contract?",
    "binding_timing_unresolved": "What is the confirmed date for the unresolved contractual timing?",
    "acceptance_unresolved": "What acceptance criterion fills the unresolved term in the contract?",
    "budget_unresolved": "What amount and currency fill the unresolved budget term?",
    "binding_term_unresolved": "What wording fills the unresolved contractual term?",
    "scope_dependency_unresolved": "Which contractual obligation is the required prerequisite?",
    "timing_dependency_unresolved": "Which contractual timing event is the required prerequisite?",
    "client_identity_conflict": "Which client identity is correct for this signed agreement?",
    "project_identity_conflict": "Which project or agreement identifier is correct?",
    "conflicting_values": "Which of the stated alternatives applies to this contract?",
}
_SIMPLE_MODES: dict[str, Resolution] = {
    "objective_missing": "objective", "actionable_scope_missing": "scope", "deadline_or_duration_missing": "deadline",
    "commencement_missing": "commencement", "scope_dependency_unresolved": "prerequisite",
    "timing_dependency_unresolved": "prerequisite",
}


def questions(facts: ContractFactsV1) -> list[Question]:
    items = {item.id: item for item in (*facts.facts, *facts.timeline)}
    result = []
    for issue in ordered_issues([*facts.missing_information, *facts.contradictions]):
        if issue.blocks is None:
            continue
        code, members = issue.code, issue.item_ids
        key = sha256(issue.model_dump_json().encode()).hexdigest()
        evidence = [ref for member in members if member in items for ref in items[member].evidence_ids]
        evidence += [ref for link in facts.dependencies if link.dependent_id in members for ref in link.evidence_ids]
        if code in {"client_identity_conflict", "project_identity_conflict"}:
            evidence += [ref for name in type(facts.identity).model_fields
                         for ref in getattr(facts.identity, name).evidence_ids]
        modes: list[Resolution] = ["record_only"]
        if code in _SIMPLE_MODES:
            modes += [_SIMPLE_MODES[code]]
        item = items.get(members[0]) if len(members) == 1 else None
        if code == "relative_timing_unresolved" and item is not None and not isinstance(item, ContractFact):
            if item.anchor == "commencement" and facts.manager_inputs.commencement is None:
                modes += ["commencement"]
        if code == "binding_timing_unresolved" and item is not None and not isinstance(item, ContractFact):
            if item.relation in {"start", "finish", "due"}:
                modes += ["timing"]
        if isinstance(item, ContractFact):
            if code == "conflicting_values" and item.alternatives:
                modes += ["alternative"]
            if code in {"binding_term_unresolved", "acceptance_unresolved", "budget_unresolved", "scope_prerequisite_unresolved"}:
                if sum(len(_UNRESOLVED.findall(text or "")) for text in (item.value, item.qualifier)) == 1:
                    modes += ["term"]
        wording = _WORDING.get(code, "Can you clarify the unresolved or conflicting terms in the signed agreement?")
        if members:
            wording += " Contract references: " + ", ".join(members) + "."
        result.append(Question(key=key, issue=issue, question=wording, evidence_ids=list(dict.fromkeys(evidence)),
                               resolutions=modes))
    return result


def _derived(facts: ContractFactsV1) -> tuple[list[InformationIssue], list[InformationIssue]]:
    return (
        collect_gaps(facts.manager_inputs, None, {}, facts.facts, facts.timeline, facts.dependencies, facts.sections),
        collect_conflicts(facts.manager_inputs, None, {}, {}, facts.identity, facts.facts, facts.timeline,
                          facts.bounds, facts.dependencies),
    )


def recalculate_readiness(before: ContractFactsV1, facts: ContractFactsV1, *, filled_term: list[str] | None = None) -> None:
    old_gaps, old_conflicts = _derived(before)
    facts.timeline = resolve_timing(facts.timeline, facts.dependencies, facts.manager_inputs)
    missing, conflicts = _derived(facts)
    kept_gaps = [item for item in before.missing_information if item not in old_gaps]
    if filled_term is not None:
        kept_gaps = [item for item in kept_gaps if not (
            item.item_ids == filled_term and item.code in {
                "scope_prerequisite_unresolved", "acceptance_unresolved", "budget_unresolved", "binding_term_unresolved",
            }
        )]
    facts.missing_information = ordered_issues(missing + kept_gaps)
    facts.contradictions = ordered_issues(conflicts + [item for item in before.contradictions if item not in old_conflicts])
    facts.gates = readiness(facts.missing_information, facts.contradictions)


def _verified_value(reply: Reply) -> str:
    if not reply.value or not quotes_value(reply.response, reply.value) or _UNRESOLVED.search(reply.value):
        raise ClarificationError("clarification_value_unsupported")
    return reply.value


def quotes_value(quotation: str, value: str) -> bool:
    return search(rf"(?<!\w){escape(value)}(?!\w)", quotation) is not None


def apply_reply(snapshot: AnalysisSuccess, question: Question, reply: Reply, question_id: UUID, actor: UUID,
                recorded_at: datetime) -> AnalysisSuccess:
    if reply.resolution not in question.resolutions or (reply.resolution == "record_only" and reply.value is not None):
        raise ClarificationError("clarification_value_unsupported")
    if len(snapshot.evidence.spans) >= MAX_QUOTES:
        raise ClarificationError("output_limit")
    mode = reply.resolution
    evidence_id = f"E{max((int(span.id[1:]) for span in snapshot.evidence.spans), default=0) + 1:03}"
    evidence = ClarificationEvidence(
        source=reply.source, id=evidence_id, clarification_id=question_id, recorded_by=actor,
        recorded_at=recorded_at, quotation=reply.response,
        date_field=mode if mode in {"commencement", "deadline"} else None,
    )
    facts = snapshot.facts.model_copy(deep=True)
    try:
        if mode != "record_only":
            value = _verified_value(reply)
            _apply_resolution(facts, question, mode, value, evidence_id)
            recalculate_readiness(snapshot.facts, facts, filled_term=question.issue.item_ids if mode == "term" else None)
        envelope = snapshot.evidence.model_copy(update={"spans": [*snapshot.evidence.spans, evidence]})
        return AnalysisSuccess.model_validate_json(AnalysisSuccess(facts=facts, evidence=envelope).model_dump_json())
    except (AnalysisError, ValidationError, ValueError, KeyError, StopIteration):
        raise ClarificationError("clarification_value_unsupported") from None


def _apply_resolution(facts: ContractFactsV1, question: Question, mode: Resolution, value: str,
                      evidence_id: str) -> None:
    members = question.issue.item_ids
    if mode in {"commencement", "deadline", "timing"}:
        day = date.fromisoformat(value)
        if value != day.isoformat() or explicit_dates(value, ("reply",), []) != {day}:
            raise ValueError("Expected an exact calendar date.")
        if mode != "timing":
            setattr(facts.manager_inputs, mode, day)
            first, last = facts.manager_inputs.commencement, facts.manager_inputs.deadline
            if first and last and first > last:
                raise ValueError("Reversed project dates.")
            return
        target = next(item for item in facts.timeline if item.id == members[0] and item.kind == "unresolved")
        target.kind, target.state, target.value = "absolute", "stated", value
        target.absolute_date, target.alternatives = day, []
        target.evidence_ids = [*target.evidence_ids, evidence_id]
        return
    if mode in {"objective", "scope"}:
        section = next(item for item in facts.sections if item.kind == ("objectives" if mode == "objective" else "deliverables"))
        if section.state in {"not_applicable", "conflicting"}:
            raise ValueError("The signed section requires review.")
        prefix = "F" if mode == "objective" else "D"
        previous = max((int(item.id[1:]) for item in facts.facts if item.id.startswith(prefix)), default=0)
        item_id = f"{prefix}{previous + 1:03}"
        facts.facts.append(ContractFact(id=item_id, kind=section.kind, state="stated", value=value,
                                        evidence_ids=[evidence_id], alternatives=[], modality="required",
                                        qualifier=None, target_id=None))
        section.state, section.item_ids = "stated", [*section.item_ids, item_id]
        section.evidence_ids = section.evidence_ids or [evidence_id]
        return
    if mode == "prerequisite":
        related = [item for item in facts.dependencies if item.dependent_id == members[0]
                   and item.required and item.prerequisite_id is None
                   and item.kind == ("scope" if question.issue.code.startswith("scope") else "timing")]
        pool = facts.facts if question.issue.code.startswith("scope") else facts.timeline
        if len(related) != 1 or value == members[0] or not any(item.id == value and item.state == "stated" for item in pool):
            raise ValueError("Expected one known prerequisite.")
        related[0].prerequisite_id = value
        related[0].evidence_ids = [*related[0].evidence_ids, evidence_id]
        return
    item = next(item for item in facts.facts if item.id == members[0])
    if mode == "alternative":
        if value not in item.alternatives or any(bound.item_id == item.id for bound in facts.bounds):
            raise ValueError("Expected an unambiguous stated alternative.")
        item.state, item.value, item.alternatives = "stated", value, []
    else:
        if item.value and _UNRESOLVED.search(item.value):
            item.value = _UNRESOLVED.sub(lambda _: value, item.value, count=1)
        elif item.qualifier and _UNRESOLVED.search(item.qualifier):
            item.qualifier = _UNRESOLVED.sub(lambda _: value, item.qualifier, count=1)
        else:
            raise ValueError("Expected a stated placeholder.")
    item.evidence_ids = [*item.evidence_ids, evidence_id]
