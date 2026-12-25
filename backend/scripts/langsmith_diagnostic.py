"""Opt-in LangSmith trace verification using only synthetic workflows."""

import argparse
import json
import logging
import warnings
from collections import Counter
from datetime import UTC, datetime
from time import sleep
from uuid import UUID, uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.types import Command
from langsmith import Client
from langsmith.schemas import Run
from langsmith.utils import LangSmithNotFoundError

from app.core.config import Settings
from app.integrations.gemini import create_gemini_model
from app.integrations.langsmith import (
    SANITIZED_ERROR,
    LangSmithConfigurationError,
    Payload,
    create_langsmith_client,
    new_run,
    publish_runs,
    record_run,
)
from backend.scripts import gemini_diagnostic as gemini
from backend.scripts.langgraph_diagnostic import thread_config, verify_pending, workflow_input
from backend.scripts.langgraph_workflow import build_graph

MODEL = "gemini-3.1-flash-lite"
FAKE_SECRET = "synthetic-secret-canary-do-not-export"
TOOL_NAME = "check_employee_availability"
ARGUMENTS = {"employee_id": gemini.EMPLOYEE_ID, "week_start": gemini.WEEK_START}
TOKEN_KEYS = ("input_tokens", "output_tokens", "total_tokens")
GRAPH_NODES = {"analyze", "propose", "approval", "execute", "reject"}
MODEL_METADATA = {"ls_provider": "google_genai", "ls_model_name": MODEL}


class DiagnosticFailure(Exception):
    """A failed diagnostic invariant with a safe message."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise DiagnosticFailure(message)


def synthetic_only(payload: Payload) -> Payload:
    """Allowlist exact fixture values and nonnegative token counters."""
    allowed = {
        **ARGUMENTS,
        "available_hours": gemini.AVAILABLE_HOURS,
        "requested_tool": TOOL_NAME,
        "ls_provider": "google_genai",
        "ls_model_name": MODEL,
    }
    result = {
        key: value for key, value in allowed.items()
        if type(payload.get(key)) is type(value) and payload[key] == value
    }
    if payload.get("status") in ("interrupted", "executed"):
        result["status"] = payload["status"]
    usage = payload.get("usage_metadata")
    if isinstance(usage, dict):
        result["usage_metadata"] = {
            key: usage[key] for key in TOKEN_KEYS
            if type(usage.get(key)) is int and usage[key] >= 0
        }
    return result


def llm_output(reply: AIMessage) -> Payload:
    return {"usage_metadata": reply.usage_metadata or {}}


def trace_tool_exchange(model: ChatGoogleGenerativeAI, runs: list[Payload]) -> None:
    with record_run(runs, new_run("Gemini tool exchange", "chain")) as root:
        tools_model = model.bind_tools([gemini.check_employee_availability])
        prompt = gemini.availability_prompt()
        with record_run(runs, new_run("Gemini requests tool", "llm", parent=root)) as request:
            request["extra"] = {"metadata": MODEL_METADATA.copy()}
            first = tools_model.invoke([prompt])
            request["outputs"] = llm_output(first)
        with record_run(runs, new_run(TOOL_NAME, "tool", parent=root)) as tool:
            args, message = gemini.execute_availability_call(first)
            tool["inputs"] = args.model_dump()
            # Read the actual tool response. The privacy filter checks all fixture values.
            tool["outputs"] = json.loads(message.content)
            request["outputs"].update(requested_tool=TOOL_NAME, **tool["inputs"])
        with record_run(runs, new_run("Gemini uses tool result", "llm", parent=root)) as final:
            final["extra"] = {"metadata": MODEL_METADATA.copy()}
            answer = tools_model.invoke([prompt, first, message])
            final["outputs"] = llm_output(answer)
            require(
                not answer.tool_calls and not answer.invalid_tool_calls
                and answer.text.strip() == str(gemini.AVAILABLE_HOURS),
                "Gemini did not return the expected synthetic answer.",
            )


class GraphNodes(BaseCallbackHandler):
    """Capture actual top-level node calls with no graph state or ambient metadata."""

    def __init__(self, root: Payload, runs: list[Payload]) -> None:
        self.root = root
        self.runs = runs
        self.active: dict[UUID, Payload] = {}

    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, name=None, **kwargs):
        if parent_run_id == self.root["id"] and name in GRAPH_NODES:
            run = new_run(name, "chain", parent=self.root, run_id=run_id)
            self.runs.append(run)
            self.active[run_id] = run

    def on_chain_end(self, outputs, *, run_id, **kwargs):
        self._finish(run_id)

    def on_chain_error(self, error, *, run_id, **kwargs):
        self._finish(run_id, failed=not isinstance(error, GraphInterrupt))

    def _finish(self, run_id: UUID, *, failed: bool = False) -> None:
        run = self.active.pop(run_id, None)
        if run is not None:
            run["end_time"] = datetime.now(UTC)
            if failed:
                run["error"] = SANITIZED_ERROR


def trace_graph(runs: list[Payload]) -> None:
    graph = build_graph(InMemorySaver(), Counter(), {})
    run_id = uuid4()
    config = thread_config(run_id, "approved")
    with record_run(runs, new_run("LangGraph start", "chain")) as root:
        graph.invoke(workflow_input(run_id, "approved"), {
            **config, "run_id": root["id"], "callbacks": [GraphNodes(root, runs)],
        })
        verify_pending(graph, run_id, "approved")
        root["outputs"] = {"status": "interrupted"}
    with record_run(runs, new_run("LangGraph resume", "chain")) as root:
        result = graph.invoke(Command(resume="approve"), {
            **config, "run_id": root["id"], "callbacks": [GraphNodes(root, runs)],
        })
        require(result.get("outcome") == "executed", "The resumed graph did not execute.")
        root["outputs"] = {"status": "executed"}


def trace_error(runs: list[Payload]) -> None:
    try:
        with record_run(runs, new_run("Controlled failure", "chain")) as root:
            root["inputs"] = {"nested": {"password": FAKE_SECRET}}
            root["outputs"] = {"employee_id": FAKE_SECRET}
            root["extra"] = {"metadata": {"ls_model_name": FAKE_SECRET}}
            raise ArithmeticError(FAKE_SECRET)
    except ArithmeticError:
        pass


def read_traces(client: Client, project_id: str, runs: list[Payload]) -> dict[str, Run]:
    ids = {str(run["id"]) for run in runs}
    for attempt in range(5):
        with warnings.catch_warnings():
            # This workspace's v2 response did not match the pinned SDK's page model.
            warnings.filterwarnings("ignore", category=DeprecationWarning)
            found = {
                str(run.id): run for run in client.list_runs(
                    project_id=project_id, run_ids=sorted(ids), limit=len(ids)
                )
            }
        if found.keys() == ids:
            return found
        if attempt < 4:
            sleep(1)
    raise DiagnosticFailure("LangSmith did not return all uploaded runs within five polls.")


def verify_traces(runs: list[Payload], found: dict[str, Run]) -> None:
    graph_expected = {
        "LangGraph start": {"analyze", "propose", "approval"},
        "LangGraph resume": {"approval", "execute"},
    }
    graph_children: dict[str, set[str]] = {
        run["name"]: set() for run in runs if run["name"] in graph_expected
    }
    expected_by_id = {str(run["id"]): run for run in runs}
    for run_id, expected in expected_by_id.items():
        run = found[run_id]
        parent = expected["parent_run_id"]
        metadata = dict((run.extra or {}).get("metadata") or {})
        # LangSmith adds a depth counter when it indexes traces.
        if type(metadata.get("ls_run_depth")) is int and metadata["ls_run_depth"] in (0, 1):
            metadata.pop("ls_run_depth")
        require(run.name == expected["name"] and run.run_type == expected["run_type"]
                and run.trace_id == expected["trace_id"] and run.parent_run_id == parent,
                "A returned run had an unexpected identity or trace hierarchy.")
        require(
            (run.inputs or {}) == synthetic_only(expected["inputs"])
            and (run.outputs or {}) == synthetic_only(expected["outputs"])
            and metadata == synthetic_only(expected.get("extra", {}).get("metadata", {}))
            and run.tags == ["clientlaunch-synthetic"]
            and run.error == expected.get("error"),
            "A returned run had unexpected payload, metadata, tags, or error details.",
        )
        if parent:
            parent_name = expected_by_id[str(parent)]["name"]
            if parent_name in graph_children:
                graph_children[parent_name].add(run.name)
        if run.run_type == "llm":
            usage = (run.outputs or {}).get("usage_metadata", {})
            latency = (run.end_time - run.start_time).total_seconds() if run.end_time and run.start_time else None
            elapsed = f"{latency:.3f} s" if latency is not None else "unavailable"
            print(f"{run.name} [{run_id}] | {MODEL} | latency {elapsed} | "
                  f"provider usage {usage or 'unavailable'} | LangSmith token fields "
                  f"{run.prompt_tokens}/{run.completion_tokens}/{run.total_tokens}")
    if graph_children:
        require(graph_children == graph_expected, "LangSmith did not record the expected LangGraph nodes.")
        print("Verified the LangGraph start and resume node hierarchies.")
    print("Verified the recorded run relationships, sanitized payloads and error details.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--tool-only", action="store_true", help="Repeat only the Gemini tool trace.")
    args = parser.parse_args()
    if not args.confirm_live:
        parser.error("Confirm the LangSmith Developer and Gemini Free tiers before running.")

    previous_log_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    client = None
    try:
        settings = Settings()
        require(settings.gemini_model == MODEL, f"This diagnostic requires {MODEL}.")
        model = create_gemini_model(settings)
        client = create_langsmith_client(
            settings.model_copy(update={"langsmith_tracing": True}), synthetic_filter=synthetic_only
        )
        if client is None:
            raise DiagnosticFailure("The explicitly requested LangSmith client is unavailable.")
        try:
            project = client.read_project(project_name=settings.langsmith_project)
        except LangSmithNotFoundError:
            project = client.create_project(settings.langsmith_project)
        print("LangSmith connectivity: authenticated to the tracing project.")

        runs: list[Payload] = []
        if not args.tool_only:
            trace_graph(runs)
            trace_error(runs)
        gemini_failed = False
        try:
            trace_tool_exchange(model, runs)
        except Exception as error:
            gemini_failed = True
            print(f"Gemini tool exchange FAILED ({type(error).__name__}). Verifying the runs captured so far.")
        delivered = publish_runs(client, settings.langsmith_project, runs)
        if delivered:
            for run in runs:
                if run["parent_run_id"] is None:
                    print(f"Trace ID {run['name']}: {run['id']}")
        else:
            print("Trace upload unconfirmed. Workflow results remain independent of trace delivery.")
        require(delivered, "LangSmith upload or flush could not be verified.")
        verify_traces(runs, read_traces(client, str(project.id), runs))
        attempted = sum(run["run_type"] == "llm" for run in runs)
        roots = sum(run["parent_run_id"] is None for run in runs)
        print(f"Verified {len(runs)} runs across {roots} traces with {attempted} Gemini request attempts.")
        require(not gemini_failed, "The Gemini tool exchange did not complete.")
        print("Verified actual Gemini tool selection and separate tool execution.")
    except (DiagnosticFailure, LangSmithConfigurationError) as error:
        print(f"LangSmith diagnostic FAILED. {error}")
        return 1
    except Exception as error:
        print(f"LangSmith diagnostic FAILED ({type(error).__name__}).")
        return 1
    finally:
        if client is not None:
            try:
                client.close(timeout=5)
            except Exception:
                print("LangSmith client closure could not be confirmed.")
        logging.disable(previous_log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
