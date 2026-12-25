"""Deterministic workflow used by the LangGraph feasibility diagnostic."""

from collections import Counter
from typing import Literal, NotRequired, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

Decision = Literal["approve", "reject"]


class ContractAnalysis(TypedDict):
    project: str
    weeks: int
    deliverables: list[str]


class Proposal(TypedDict):
    id: str
    title: str
    milestones: list[str]


class WorkflowState(TypedDict):
    contract: str
    operation_id: str
    analysis: NotRequired[ContractAnalysis]
    proposal: NotRequired[Proposal]
    decision: NotRequired[Decision]
    outcome: NotRequired[Literal["executed", "rejected"]]
    receipt: NotRequired[str]


class DiagnosticFailure(Exception):
    """A failed invariant with a safe diagnostic message."""


def require_decision(value: object) -> Decision:
    if value == "approve":
        return "approve"
    if value == "reject":
        return "reject"
    raise DiagnosticFailure("Decision must be exactly approve or reject.")


def build_graph(
    saver: BaseCheckpointSaver, calls: Counter[str], mock_receipts: dict[str, str]
) -> CompiledStateGraph:
    def analyze(state: WorkflowState) -> dict[str, ContractAnalysis]:
        calls["analyze"] += 1
        project, duration, deliverables = state["contract"].splitlines()
        return {
            "analysis": {
                "project": project.removeprefix("Project: "),
                "weeks": int(duration.removeprefix("Duration weeks: ")),
                "deliverables": deliverables.removeprefix("Deliverables: ").split(", "),
            }
        }

    def propose(state: WorkflowState) -> dict[str, Proposal]:
        calls["propose"] += 1
        analysis = state["analysis"]
        return {
            "proposal": {
                "id": state["operation_id"],
                "title": f"{analysis['project']} ({analysis['weeks']} weeks)",
                "milestones": analysis["deliverables"],
            }
        }

    def approval(state: WorkflowState) -> dict[str, Decision]:
        # This observation is process-local. The interrupted node starts again on resume.
        calls["approval"] += 1
        proposal = state["proposal"]
        return {"decision": require_decision(interrupt({"proposal": proposal}))}

    def execute(state: WorkflowState) -> dict[str, str]:
        calls["execute"] += 1
        operation_id = state["proposal"]["id"]
        # The diagnostic ledger has no external effect. The stable key deduplicates replay.
        receipt = mock_receipts.setdefault(operation_id, f"mock-receipt:{operation_id}")
        return {"outcome": "executed", "receipt": receipt}

    def reject(_state: WorkflowState) -> dict[str, str]:
        calls["reject"] += 1
        return {"outcome": "rejected"}

    def route(state: WorkflowState) -> Decision:
        return state["decision"]

    graph = StateGraph(WorkflowState)
    graph.add_node("analyze", analyze)
    graph.add_node("propose", propose)
    graph.add_node("approval", approval)
    graph.add_node("execute", execute)
    graph.add_node("reject", reject)
    graph.add_edge(START, "analyze")
    graph.add_edge("analyze", "propose")
    graph.add_edge("propose", "approval")
    graph.add_conditional_edges("approval", route, {"approve": "execute", "reject": "reject"})
    graph.add_edge("execute", END)
    graph.add_edge("reject", END)
    return graph.compile(checkpointer=saver)
