"""Compose communications from validated facts and an allowlisted presentation choice."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from json import loads
from typing import Literal, TypedDict
from unicodedata import category
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict

from app.contract_analysis.clarification import Question
from app.contract_analysis.provider_errors import describe_provider_error
from app.contract_analysis.schemas import ContractEvidenceV1, ContractFact
from app.contract_analysis.validation import AnalysisError
from app.contract_analysis.workflow import _private_model_call, _unique_fields, generation_failure
from app.db.contract_records import ContractError, RevisionSnapshot
from app.db.project_records import ProjectDetail
from app.integrations.generation import bind_json

Purpose = Literal["clarification", "project_confirmation", "kickoff"]
Section = Literal["requirements", "milestones", "assignments"]
PRESENTATION_TOKENS = 800
GROQ_PRESENTATION_TOKENS = 512
EMAIL_FORMAT_VERSION = 2
_logger = logging.getLogger(__name__)


def communication_provider_failure(error: Exception, phase: Literal["configuration", "presentation"]) -> ContractError:
    _logger.warning("Communication provider failure %s", describe_provider_error(error).audit_fields(phase))
    return ContractError("communication_unavailable")


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tone: Literal["standard", "formal"] = "standard"
    detail: Literal["summary", "detailed"] = "summary"
    first: Section = "milestones"


class OnboardingReport(BaseModel):
    project: ProjectDetail
    contract_revision_id: UUID
    contract_revision_no: int
    evidence: ContractEvidenceV1
    requirements: list[ContractFact]
    sections: list[Section]


@dataclass(frozen=True)
class Message:
    subject: str
    body: str


class _CommunicationState(TypedDict, total=False):
    selection: Presentation
    report: OnboardingReport | None
    message: Message | None


def _plain(text: str) -> str:
    return " ".join("".join(" " if category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} else char
                            for char in text).split())


def onboarding_report(project: ProjectDetail, contract: RevisionSnapshot, selection: Presentation) -> OnboardingReport:
    by_id = {item.id: item for item in contract.facts.facts}
    referenced = {identity for task in project.tasks for identity in task.requirements}
    if any(identity not in by_id or by_id[identity].state != "stated" for identity in referenced):
        raise ContractError("source_snapshot_mismatch")
    chosen = [item for item in by_id.values() if item.state == "stated" and (item.id in referenced or item.kind in {
        "objectives", "scope_inclusions", "scope_exclusions", "client_responsibilities", "deliverables",
        "requirements", "acceptance_criteria", "constraints",
    })]
    sections: list[Section] = [selection.first]
    sections.extend(section for section in ("requirements", "milestones", "assignments") if section != selection.first)
    return OnboardingReport(project=project, contract_revision_id=contract.id, contract_revision_no=contract.revision_no,
                            evidence=contract.evidence, requirements=chosen, sections=sections)


def render_email(purpose: Purpose, contact_name: str, selection: Presentation, *,
                 question: Question | None = None, report: OnboardingReport | None = None,
                 organization_name: str | None = None, contract: RevisionSnapshot | None = None,
                 format_version: Literal[1, 2] = 1) -> Message:
    if format_version == 2:
        return _render_client_email(purpose, contact_name, selection, question, report, organization_name, contract)
    greeting = f"{'Dear' if selection.tone == 'formal' else 'Hello'} {_plain(contact_name)},"
    closing = "Kind regards," if selection.tone == "formal" else "Thank you,"
    if purpose == "clarification" and question is not None:
        subject = "Request for contractual clarification" if selection.tone == "formal" else "Clarification on the signed statement of work"
        body = ["Could you confirm the following contractual information?", question.question]
    elif report is not None and purpose != "clarification":
        project = report.project
        name = _plain(project.name)
        subject_label = "Project confirmation" if purpose == "project_confirmation" else "Project kickoff overview"
        if selection.tone == "formal":
            subject_label = "Confirmed project plan" if purpose == "project_confirmation" else "Approved project onboarding plan"
        subject = f"{subject_label} — {name}"
        body = [f"Here is the approved delivery plan for {name}.",
                f"Project window: {project.start_date.isoformat()} to {project.deadline.isoformat()}."]
        groups = {
            "requirements": ("Contract scope and requirements", [
                f"{item.id} {_plain(item.value)}" for item in report.requirements if item.value
            ]),
            "milestones": ("Approved milestones", [
                f"{_plain(item.title)} — {item.due_date.isoformat()}" for item in project.milestones
            ]),
            "assignments": ("Scheduled assignments", [
                f"{_plain(item.title)} — {_plain(item.employee_name)}, {item.planned_start.isoformat()} to {item.planned_end.isoformat()}"
                for item in project.tasks
            ]),
        }
        for section in report.sections:
            if selection.detail == "summary" and section != "milestones":
                continue
            title, entries = groups[section]
            if entries:
                lines = [f"- {entry}" for entry in entries[:3] if len(entry) <= 680]
                if len(lines) < len(entries):
                    lines.append("See the approved onboarding report for the complete list.")
                body.append("\n".join([title, *lines]))
        if purpose == "kickoff":
            body.append("Please reply with any questions about onboarding.")
    else:
        raise ContractError("communication_not_ready")
    return Message(subject[:240], "\n\n".join([greeting, *body, closing]))


def _contract_dates(contract: RevisionSnapshot) -> list[str]:
    targets = {item.id: _plain(item.value) for item in contract.facts.facts if item.state == "stated" and item.value}
    terms: dict[tuple[str, str, str], str] = {}
    for item in contract.facts.timeline:
        if item.state != "stated":
            continue
        if item.relation in ("due", "finish") and item.resolved_date:
            target = targets.get(item.target_id, "") if item.target_id else "Project"
            if not target or len(target) > 100:
                target = f"Contract item {item.target_id}"
            date = item.resolved_date.isoformat()
            terms[(target, item.relation, date)] = f"{target} — {'due' if item.relation == 'due' else 'fixed finish'} {date}"
        elif item.kind == "duration" and item.target_id is None and item.amount is not None and item.unit:
            duration = f"{item.amount} {item.unit.replace('_', ' ')}"
            terms[("Project", "duration", duration)] = f"Project duration — {duration}"
    return list(terms.values())


def _render_client_email(purpose: Purpose, contact_name: str, selection: Presentation, question: Question | None,
                         report: OnboardingReport | None, organization_name: str | None,
                         contract: RevisionSnapshot | None) -> Message:
    organization = _plain(organization_name or "")
    if not organization or len(organization) > 240:
        raise ContractError("communication_not_ready")
    formal = selection.tone == "formal"
    greeting = f"{'Dear' if formal else 'Hello'} {_plain(contact_name)},"
    closing = f"{'Kind regards' if formal else 'Thank you'},\n{organization}"
    if purpose == "clarification" and question:
        subject = "Clarification on the signed statement of work"
        paragraphs = ["Could you confirm the following contractual information?", question.question]
    elif purpose != "clarification" and report and contract:
        project = report.project
        name = _plain(project.name)
        subject = f"{'Project kickoff' if purpose == 'kickoff' else 'Project confirmation'} — {name}"
        completion = max((task.planned_end for task in project.tasks), default=None)
        paragraphs = [f"Here is the approved delivery plan for {name}."]
        terms = _contract_dates(contract)
        if terms:
            paragraphs.append("Contractual dates and duration\n" + "\n".join(f"- {item}" for item in terms))
        if completion is not None:
            paragraphs.append(f"Scheduled delivery: {project.start_date.isoformat()} to {completion.isoformat()}.")
        groups = {
            "milestones": ("Scheduled milestone completions", [
                f"{_plain(item.title)} — {item.due_date.isoformat()}" for item in project.milestones
            ]),
            "requirements": ("Scope highlights", [_plain(item.value) for item in report.requirements if item.value]),
            "assignments": ("Assignment highlights", [
                f"{_plain(item.title)} — {_plain(item.employee_name)}, {item.planned_start.isoformat()} to {item.planned_end.isoformat()}"
                for item in project.tasks
            ]),
        }
        for section in report.sections:
            if selection.detail == "summary" and section != "milestones":
                continue
            title, entries = groups[section]
            entries = [entry for entry in entries if entry and len(entry) <= 680]
            if section != "milestones":
                entries = entries[:3]
            if entries:
                paragraphs.append("\n".join([title, *(f"- {entry}" for entry in entries)]))
        if purpose == "kickoff":
            paragraphs.append("Please reply with any questions about the kickoff or delivery schedule.")
    else:
        raise ContractError("communication_not_ready")
    body = "\n\n".join([greeting, *paragraphs, closing])
    if len(body) > 8000:
        raise ContractError("communication_not_ready")
    return Message(subject[:240], body)


def run_communication_agent(
    model, purpose: Purpose, project: ProjectDetail | None, contract: RevisionSnapshot, *,
    contact_name: str | None = None, question: Question | None = None, organization_name: str | None = None,
    check_active: Callable[[], None],
) -> _CommunicationState:
    """Use one bounded model selection, then render all facts and wording in code."""

    def select_presentation(_state: _CommunicationState) -> _CommunicationState:
        check_active()
        context = (
            f"Purpose={purpose}. Approved milestones={len(project.milestones) if project else 0}. "
            f"Scheduled assignments={len(project.tasks) if project else 0}. "
            f"Contract references on clarification={len(question.evidence_ids) if question else 0}."
        )
        try:
            with _private_model_call():
                reply = bind_json(model, Presentation, gemini_tokens=PRESENTATION_TOKENS,
                                  groq_tokens=GROQ_PRESENTATION_TOKENS).invoke([
                    SystemMessage(content="Select the presentation of a client communication. "
                                  "Supply only tone, detail and the first section. The server supplies all wording and facts. "
                                  "Prefer detailed for kickoff if there are assignments and summary for clarification."),
                    HumanMessage(content=context),
                ])
        except Exception as error:
            raise communication_provider_failure(error, "presentation") from None
        if (not isinstance(reply, AIMessage) or generation_failure(reply) is not None or reply.tool_calls
                or reply.invalid_tool_calls or len(reply.text.encode()) > 4096):
            raise ContractError("communication_unavailable")
        try:
            selection = Presentation.model_validate(loads(reply.text, object_pairs_hook=_unique_fields))
        except (ValueError, AnalysisError, RecursionError):
            raise ContractError("communication_unavailable") from None
        check_active()
        return {"selection": selection}

    def render(state: _CommunicationState) -> _CommunicationState:
        selection = state["selection"]
        report = onboarding_report(project, contract, selection) if project is not None else None
        message = render_email(purpose, contact_name, selection, question=question, report=report, contract=contract,
                               organization_name=organization_name,
                               format_version=EMAIL_FORMAT_VERSION if organization_name is not None else 1) if contact_name else None
        return {"report": report, "message": message}

    graph = StateGraph(_CommunicationState)
    graph.add_node("select_presentation", select_presentation)
    graph.add_node("render_grounded_communication", render)
    graph.add_edge(START, "select_presentation")
    graph.add_edge("select_presentation", "render_grounded_communication")
    graph.add_edge("render_grounded_communication", END)
    with tracing_context(enabled=False):
        return graph.compile().invoke({})
