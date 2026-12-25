"""Verify LangGraph approval and PostgreSQL persistence with synthetic workflows."""

import argparse
import logging
import os
import subprocess
import sys
from collections import Counter
from typing import Literal
from uuid import UUID, uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, StateSnapshot
from psycopg.errors import InsufficientPrivilege, UndefinedTable

from app.core.config import Settings
from app.integrations.database import DatabaseConfigurationError
from app.integrations.langgraph_postgres import CHECKPOINT_SCHEMA, open_postgres_checkpointer
from backend.scripts.langgraph_workflow import DiagnosticFailure, WorkflowState, build_graph, require_decision

Case = Literal["approved", "rejected"]
CASES: tuple[Case, ...] = ("approved", "rejected")
PROJECTS = {"approved": "Harbor Forecast Pilot", "rejected": "Orchard Reporting Pilot"}
MILESTONES = ["data audit", "handover guide"]


def thread_config(run_id: UUID, case: Case) -> RunnableConfig:
    return {"configurable": {"thread_id": f"clientlaunch-langgraph-diag-{run_id.hex}-{case}"}}


def workflow_input(run_id: UUID, case: Case) -> WorkflowState:
    return {
        "contract": (
            f"Project: {PROJECTS[case]}\nDuration weeks: 6\n"
            f"Deliverables: {', '.join(MILESTONES)}"
        ),
        "operation_id": f"{run_id.hex}:{case}",
    }


def require(condition: bool, message: str) -> None:
    if not condition:
        raise DiagnosticFailure(message)


def verify_pending(graph: CompiledStateGraph, run_id: UUID, case: Case) -> StateSnapshot:
    snapshot = graph.get_state(thread_config(run_id, case))
    expected = workflow_input(run_id, case)
    proposal = {
        "id": expected["operation_id"],
        "title": f"{PROJECTS[case]} (6 weeks)",
        "milestones": MILESTONES,
    }
    require(
        snapshot.values == {
            **expected,
            "analysis": {"project": PROJECTS[case], "weeks": 6, "deliverables": MILESTONES},
            "proposal": proposal,
        },
        f"The {case} thread did not recover its expected contract and proposal.",
    )
    require(
        snapshot.next == ("approval",)
        and len(snapshot.tasks) == 1
        and len(snapshot.tasks[0].interrupts) == 1
        and snapshot.tasks[0].interrupts[0].value == {"proposal": proposal},
        f"The {case} thread did not recover its approval interrupt.",
    )
    return snapshot


def resume_workflow(
    graph: CompiledStateGraph, config: RunnableConfig, decision: object
) -> WorkflowState:
    validated = require_decision(decision)
    pending = graph.get_state(config)
    require(
        pending.next == ("approval",)
        and len(pending.tasks) == 1
        and bool(pending.tasks[0].interrupts),
        "The thread is not waiting for approval.",
    )
    return graph.invoke(Command(resume=validated), config, durability="sync")


def resume_threads(settings: Settings, run_id: UUID) -> None:
    calls: Counter[str] = Counter()
    receipts: dict[str, str] = {}
    approved_config = thread_config(run_id, "approved")
    with open_postgres_checkpointer(settings) as saver:
        graph = build_graph(saver, calls, receipts)
        waiting = {case: verify_pending(graph, run_id, case) for case in CASES}
        for invalid in ("Approve", True, {"decision": "approve"}):
            try:
                resume_workflow(graph, approved_config, invalid)
            except DiagnosticFailure:
                continue
            raise DiagnosticFailure("An invalid decision was accepted.")
        require(verify_pending(graph, run_id, "approved") == waiting["approved"] and not calls,
                "Invalid decisions changed the checkpoint or ran a node.")

        approved = resume_workflow(graph, approved_config, "approve")
        operation_id = workflow_input(run_id, "approved")["operation_id"]
        receipt = f"mock-receipt:{operation_id}"
        require(
            approved.get("decision") == "approve"
            and approved.get("outcome") == "executed"
            and approved.get("receipt") == receipt
            and not graph.get_state(approved_config).next
            and receipts == {operation_id: receipt},
            "The approval path did not finish with one mock receipt.",
        )
        require(verify_pending(graph, run_id, "rejected") == waiting["rejected"],
                "Approval changed the other thread's checkpoint.")
        rejected_config = thread_config(run_id, "rejected")
        rejected = resume_workflow(graph, rejected_config, "reject")
        require(
            rejected.get("decision") == "reject"
            and rejected.get("outcome") == "rejected"
            and "receipt" not in rejected
            and not graph.get_state(rejected_config).next
            and receipts == {operation_id: receipt},
            "The rejection path did not finish cleanly without execution.",
        )
        require(calls == {"approval": 2, "execute": 1, "reject": 1},
                "Normal resume ran unexpected nodes.")
        print(f"Resume process PID {os.getpid()}: recovered both contracts, proposals and interrupts.")
        print("Invalid decisions left the approval checkpoint unchanged. The two threads stayed isolated.")
        print("Approval executed once. Rejection executed zero times. Normal resume ran analysis "
              "and proposal zero times and re-entered approval once per thread.")

        # Deliberately replay from the approval decision's successor, not a normal resume.
        before_execute = next(
            (state for state in graph.get_state_history(approved_config) if state.next == ("execute",)),
            None,
        )
        if before_execute is None:
            raise DiagnosticFailure("Could not find the checkpoint before execution.")
        replayed = graph.invoke(None, before_execute.config, durability="sync")
        require(
            calls == {"approval": 2, "execute": 2, "reject": 1}
            and replayed.get("receipt") == receipt
            and receipts == {operation_id: receipt},
            "Replay produced a duplicate mock effect or ran unexpected nodes.",
        )
        print("Explicit replay re-entered execution. The process-local mock ledger still had one receipt.")


def run_diagnostic(settings: Settings) -> None:
    run_id = uuid4()
    configs = [thread_config(run_id, case) for case in CASES]
    owned: list[RunnableConfig] = []
    try:
        with open_postgres_checkpointer(settings) as saver:
            calls: Counter[str] = Counter()
            graph = build_graph(saver, calls, {})
            for case, config in zip(CASES, configs, strict=True):
                require(saver.get_tuple(config) is None, "A generated diagnostic thread already exists.")
                owned.append(config)
                graph.invoke(workflow_input(run_id, case), config, durability="sync")
                verify_pending(graph, run_id, case)
            require(calls == {"analyze": 2, "propose": 2, "approval": 2},
                    "The start phase ran unexpected nodes.")
            del graph
        print(f"Start process PID {os.getpid()}: persisted two approval interrupts and closed its connection.",
              flush=True)
        result = subprocess.run(
            [sys.executable, "-m", "backend.scripts.langgraph_diagnostic",
             "--confirm-free-tier", "--resume-run", run_id.hex],
            check=False,
            timeout=90,
        )
        require(result.returncode == 0, "The separate resume process failed.")
    finally:
        if owned:
            cleanup(settings, owned)


def cleanup(settings: Settings, configs: list[RunnableConfig]) -> None:
    failed: list[str] = []
    try:
        with open_postgres_checkpointer(settings) as saver:
            for config in configs:
                thread_id = config["configurable"]["thread_id"]
                try:
                    saver.delete_thread(thread_id)
                    require(saver.get_tuple(config) is None, "The deleted thread is still present.")
                except Exception:
                    failed.append(thread_id)
    except Exception:
        failed = [config["configurable"]["thread_id"] for config in configs]
    if failed:
        raise DiagnosticFailure(f"Checkpoint cleanup unconfirmed for {', '.join(failed)}.") from None
    print(f"Cleanup verified: removed checkpoints for {len(configs)} diagnostic threads.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-free-tier", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--setup", action="store_true", help="Run explicitly authorized checkpoint schema setup.")
    modes.add_argument("--resume-run", type=UUID, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.confirm_free_tier:
        parser.error("Confirm that the configured session pooler belongs to the Free-tier development project.")

    logging.disable(logging.CRITICAL)
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    try:
        settings = Settings()
        if args.setup:
            with open_postgres_checkpointer(settings, setup=True):
                print(f"Checkpoint setup complete in {CHECKPOINT_SCHEMA}.")
        elif args.resume_run is not None:
            resume_threads(settings, args.resume_run)
        else:
            run_diagnostic(settings)
    except (DiagnosticFailure, DatabaseConfigurationError) as error:
        print(f"LangGraph diagnostic FAILED. {error}")
        return 1
    except UndefinedTable:
        print("LangGraph diagnostic FAILED. Checkpoint tables are missing. Run authorized setup first.")
        return 1
    except InsufficientPrivilege:
        print("LangGraph diagnostic FAILED. The configured database role lacks the required privileges.")
        return 1
    except Exception as error:
        print(f"LangGraph diagnostic FAILED. Check PostgreSQL access and package configuration ({type(error).__name__}).")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
