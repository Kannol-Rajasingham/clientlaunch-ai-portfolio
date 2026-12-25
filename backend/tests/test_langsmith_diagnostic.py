import sys
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage
from langsmith.schemas import Run

from backend.scripts import langsmith_diagnostic as diagnostic


def test_privacy_whitelists_only_fixture_values_and_usage() -> None:
    secret = diagnostic.FAKE_SECRET
    result = diagnostic.synthetic_only({
        **diagnostic.ARGUMENTS,
        "available_hours": 16,
        "ls_model_name": secret,
        "nested": {"token": secret},
        "usage_metadata": {"input_tokens": 3, "output_tokens": True, "total_tokens": -1, "details": secret},
    })
    assert result == {**diagnostic.ARGUMENTS, "available_hours": 16, "usage_metadata": {"input_tokens": 3}}
    runs = []
    diagnostic.trace_error(runs)
    assert runs[0]["error"] == diagnostic.SANITIZED_ERROR
    assert secret not in runs[0]["error"]
    assert diagnostic.synthetic_only(runs[0]["inputs"]) == {}
    assert diagnostic.synthetic_only(runs[0]["outputs"]) == {}
    assert diagnostic.synthetic_only(runs[0]["extra"]["metadata"]) == {}


def test_graph_and_tool_traces_preserve_actual_hierarchy(capsys: pytest.CaptureFixture[str]) -> None:
    model = Mock()
    model.bind_tools.return_value.invoke.side_effect = [
        AIMessage(
            content="",
            tool_calls=[{"name": diagnostic.TOOL_NAME, "args": diagnostic.ARGUMENTS, "id": "fake-call"}],
            usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        ),
        AIMessage(content="16"),
    ]
    runs = []
    diagnostic.trace_graph(runs)
    diagnostic.trace_tool_exchange(model, runs)
    diagnostic.trace_error(runs)
    assert len(runs) == 12
    assert model.bind_tools.return_value.invoke.call_count == 2
    returned = {
        str(run["id"]): Run(
            id=run["id"],
            trace_id=run["trace_id"],
            name=run["name"],
            run_type=run["run_type"],
            parent_run_id=run["parent_run_id"],
            start_time=run["start_time"],
            inputs=diagnostic.synthetic_only(run["inputs"]),
            outputs=diagnostic.synthetic_only(run["outputs"]),
            tags=run["tags"],
            extra={"metadata": {
                **diagnostic.synthetic_only(run.get("extra", {}).get("metadata", {})),
                "ls_run_depth": int(run["parent_run_id"] is not None),
            }},
            error=run.get("error"),
        )
        for run in runs
    }
    diagnostic.verify_traces(runs, returned)
    assert "node hierarchies" in capsys.readouterr().out
    tool = next(run for run in returned.values() if run.run_type == "tool")
    assert tool.inputs == diagnostic.ARGUMENTS
    assert tool.outputs == {**diagnostic.ARGUMENTS, "available_hours": 16}
    tool.outputs["unexpected"] = diagnostic.FAKE_SECRET
    with pytest.raises(diagnostic.DiagnosticFailure, match="unexpected payload"):
        diagnostic.verify_traces(runs, returned)


def test_polling_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.list_runs.return_value = []
    pause = Mock()
    monkeypatch.setattr(diagnostic, "sleep", pause)
    with pytest.raises(diagnostic.DiagnosticFailure, match="five polls"):
        diagnostic.read_traces(client, "fake-project", [diagnostic.new_run("root", "chain")])
    assert client.list_runs.call_count == 5
    assert pause.call_count == 4


def test_cli_requires_confirmation_before_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Mock()
    monkeypatch.setattr(diagnostic, "Settings", settings)
    monkeypatch.setattr(sys, "argv", ["langsmith_diagnostic"])
    with pytest.raises(SystemExit) as error:
        diagnostic.main()
    assert error.value.code == 2
    settings.assert_not_called()
