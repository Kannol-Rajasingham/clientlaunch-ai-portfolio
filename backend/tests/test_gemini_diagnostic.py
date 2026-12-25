import json
from unittest.mock import Mock

import pytest
from langchain_core.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelInvalidRequestError,
    ModelRateLimitError,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from backend.scripts import gemini_diagnostic as diagnostic

ARGS = {"employee_id": "demo-employee-01", "week_start": "2026-12-07"}


def test_diagnostic_exercises_all_capabilities_with_fake_model(
    capsys: pytest.CaptureFixture[str],
) -> None:
    model = Mock()
    model.invoke.return_value = AIMessage(content="READY")
    model.with_structured_output.return_value.invoke.return_value = diagnostic.ContractSummary(
        project_name="Harbor Forecast Pilot",
        duration_weeks=6,
        deliverables=["data audit", "forecast prototype", "handover guide"],
    )
    first_reply = AIMessage(
        content="",
        tool_calls=[{"name": "check_employee_availability", "id": "demo-call", "args": ARGS}],
    )
    tool_model = model.bind_tools.return_value
    tool_model.invoke.side_effect = [first_reply, AIMessage(content="16")]

    assert diagnostic.run_diagnostic(model) == 0

    model.invoke.assert_called_once()
    model.with_structured_output.assert_called_once_with(
        diagnostic.ContractSummary, method="json_schema"
    )
    model.bind_tools.assert_called_once_with([diagnostic.check_employee_availability])
    assert tool_model.invoke.call_count == 2
    first_messages = tool_model.invoke.call_args_list[0].args[0]
    assert len(first_messages) == 1
    assert isinstance(first_messages[0], HumanMessage)
    prompt, carried_reply, tool_result = tool_model.invoke.call_args_list[1].args[0]
    assert prompt is first_messages[0]
    assert carried_reply is first_reply
    assert isinstance(tool_result, ToolMessage)
    assert tool_result.name == "check_employee_availability"
    assert tool_result.tool_call_id == "demo-call"
    assert json.loads(tool_result.content) == {**ARGS, "available_hours": 16}

    output = capsys.readouterr().out
    assert output.count("PASS") == 3
    assert "demo-call" not in output


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "other_tool"}, "tool name or call ID"),
        ({"id": None}, "tool name or call ID"),
        ({"args": {"employee_id": "demo-employee-01"}}, "tool arguments were invalid"),
        ({"args": {**ARGS, "employee_id": "unknown"}}, "synthetic record"),
        ({"args": {**ARGS, "extra": True}}, "tool arguments were invalid"),
    ],
)
def test_rejects_untrusted_tool_calls(overrides: dict, message: str) -> None:
    call = {"name": "check_employee_availability", "id": "demo-call", "args": ARGS}
    reply = AIMessage(content="", tool_calls=[call | overrides])

    with pytest.raises(diagnostic.DiagnosticFailure, match=message):
        diagnostic.execute_availability_call(reply)


def test_rejects_no_tool_call() -> None:
    reply = AIMessage(content="I can guess.")

    with pytest.raises(diagnostic.DiagnosticFailure, match="exactly one valid"):
        diagnostic.execute_availability_call(reply)


def test_contract_schema_rejects_invalid_duration() -> None:
    with pytest.raises(ValidationError):
        diagnostic.ContractSummary.model_validate(
            {"project_name": "Example", "duration_weeks": "6", "deliverables": ["guide"]}
        )


def test_rejects_wrong_extracted_facts() -> None:
    model = Mock()
    model.with_structured_output.return_value.invoke.return_value = diagnostic.ContractSummary(
        project_name="Harbor Forecast Pilot",
        duration_weeks=5,
        deliverables=["data audit", "forecast prototype", "handover guide"],
    )

    with pytest.raises(diagnostic.DiagnosticFailure, match="synthetic contract"):
        diagnostic.check_structured(model)


@pytest.mark.parametrize(
    ("error_type", "detail", "expected"),
    [
        (ModelRateLimitError, "unused", "HTTP 429"),
        (ModelAuthenticationError, "unused", "HTTP 401/403"),
        (ModelInvalidRequestError, "API_KEY_INVALID", "rejected the API key"),
    ],
)
def test_provider_failures_are_sanitized_and_stop_further_requests(
    error_type: type[Exception], detail: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    model = Mock()
    model.invoke.side_effect = error_type(f"{detail} untrusted-provider-detail")

    assert diagnostic.run_diagnostic(model) == 1
    model.invoke.assert_called_once()
    model.with_structured_output.assert_not_called()
    model.bind_tools.assert_not_called()
    output = capsys.readouterr().out
    assert expected in output
    assert output.count("SKIPPED") == 2
    assert "untrusted-provider-detail" not in output


def test_can_run_only_the_basic_check() -> None:
    model = Mock()
    model.invoke.return_value = AIMessage(content="READY")

    assert diagnostic.run_diagnostic(model, "basic") == 0
    model.with_structured_output.assert_not_called()
    model.bind_tools.assert_not_called()


def test_reports_only_the_numeric_server_error_status() -> None:
    error = ModelAPIError("untrusted-provider-detail")
    error.code = 503

    assert diagnostic.provider_error_message(error) == (
        "Google returned a server error (HTTP 503). Check provider status."
    )
