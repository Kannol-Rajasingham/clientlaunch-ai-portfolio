"""Opt-in, synthetic Gemini Developer API feasibility checks."""

import argparse
import json
import logging
import os
import warnings
from typing import Annotated

from langchain_core.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelInvalidRequestError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
    OutputParserException,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.core.config import Settings
from app.integrations.gemini import GeminiConfigurationError, create_gemini_model

EMPLOYEE_ID = "demo-employee-01"
WEEK_START = "2026-12-07"
AVAILABLE_HOURS = 16
PROJECT_NAME = "Harbor Forecast Pilot"
DELIVERABLES = ["data audit", "forecast prototype", "handover guide"]
SYNTHETIC_CONTRACT = (
    "The Harbor Forecast Pilot will run for six weeks from kickoff. "
    "The signed scope requires a data audit, a forecast prototype, and a handover guide."
)


class ContractSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    project_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    duration_weeks: Annotated[int, Field(gt=0)]
    deliverables: Annotated[
        list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]],
        Field(min_length=1),
    ]


class AvailabilityArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    employee_id: str
    week_start: str = Field(description="Monday of the requested week in YYYY-MM-DD format.")


class DiagnosticFailure(Exception):
    """An expected response failed a deterministic check."""


@tool(args_schema=AvailabilityArgs)
def check_employee_availability(employee_id: str, week_start: str) -> dict[str, str | int]:
    """Look up available work hours for a synthetic employee and week."""
    if (employee_id, week_start) != (EMPLOYEE_ID, WEEK_START):
        raise DiagnosticFailure("The tool call did not match the requested synthetic record.")
    return {
        "employee_id": employee_id,
        "week_start": week_start,
        "available_hours": AVAILABLE_HOURS,
    }


def check_basic(model: ChatGoogleGenerativeAI) -> str:
    reply = model.invoke("Reply with exactly READY and nothing else.")
    if reply.tool_calls or reply.invalid_tool_calls or reply.text.strip() != "READY":
        raise DiagnosticFailure("Expected the text READY.")
    return "READY"


def check_structured(model: ChatGoogleGenerativeAI) -> str:
    structured = model.with_structured_output(ContractSummary, method="json_schema")
    result = structured.invoke(
        "Extract the project name, duration in weeks as an integer, and the three "
        "deliverables. Use the exact project and deliverable names in the passage "
        "without their articles.\n\n"
        f"Synthetic contract:\n{SYNTHETIC_CONTRACT}"
    )
    if (
        not isinstance(result, ContractSummary)
        or result.project_name != PROJECT_NAME
        or result.duration_weeks != 6
        or sorted(result.deliverables) != sorted(DELIVERABLES)
    ):
        raise DiagnosticFailure("Structured output did not match the synthetic contract.")
    return result.model_dump_json()


def execute_availability_call(reply: AIMessage) -> tuple[AvailabilityArgs, ToolMessage]:
    if reply.invalid_tool_calls or len(reply.tool_calls) != 1:
        raise DiagnosticFailure("Expected exactly one valid availability tool call.")

    call = reply.tool_calls[0]
    call_id = call.get("id")
    if call["name"] != check_employee_availability.name or not call_id or not call_id.strip():
        raise DiagnosticFailure("The tool name or call ID was invalid.")

    try:
        args = AvailabilityArgs.model_validate(call["args"])
    except ValidationError:
        raise DiagnosticFailure("The availability tool arguments were invalid.") from None

    result = check_employee_availability.invoke(args.model_dump())
    message = ToolMessage(
        content=json.dumps(result),
        tool_call_id=call_id,
        name=check_employee_availability.name,
    )
    return args, message


def availability_prompt() -> HumanMessage:
    return HumanMessage(
        content=f"How many work hours is {EMPLOYEE_ID} available the week starting {WEEK_START}? "
        "Look up the hours using the available tool. Once you have the result, reply "
        "with only the integer number of available hours."
    )


def check_tool_calling(model: ChatGoogleGenerativeAI) -> str:
    tools_model = model.bind_tools([check_employee_availability])
    prompt = availability_prompt()
    first_reply = tools_model.invoke([prompt])
    args, tool_result = execute_availability_call(first_reply)
    print(f"  Tool arguments: {args.model_dump_json()}")
    print(f"  Tool result: {tool_result.content}")

    final_reply = tools_model.invoke([prompt, first_reply, tool_result])
    if (
        final_reply.tool_calls
        or final_reply.invalid_tool_calls
        or final_reply.text.strip() != str(AVAILABLE_HOURS)
    ):
        raise DiagnosticFailure("The final response did not return the available hours from the tool.")
    return f"{AVAILABLE_HOURS} available hours"


def provider_error_message(error: Exception) -> str:
    if isinstance(error, ModelRateLimitError):
        return "Rate limit or quota exhausted (HTTP 429). Check Free-tier limits in Google AI Studio."
    if isinstance(error, (ModelAuthenticationError, ModelPermissionDeniedError)):
        return "Authentication or access failed (HTTP 401/403). Check the API key and project permissions."
    if isinstance(error, ModelNotFoundError):
        return "The configured model was not found or is not available to this project (HTTP 404)."
    if isinstance(error, ModelInvalidRequestError):
        # Google can report an invalid API key as a bad request.
        detail = str(error).upper()
        if "API_KEY_INVALID" in detail or "API KEY NOT VALID" in detail:
            return "Google rejected the API key (HTTP 400). Check the Free-tier project key."
        return "Google rejected the request (HTTP 400). Check model access and request compatibility."
    if isinstance(error, ModelAPIError):
        code = getattr(error, "code", None)
        if isinstance(code, int) and 500 <= code <= 599:
            return f"Google returned a server error (HTTP {code}). Check provider status."
        return "Google returned an API error. Check Google AI Studio or provider status."
    return f"Cannot complete the request. Check network access or SDK compatibility ({type(error).__name__})."


def run_diagnostic(model: ChatGoogleGenerativeAI, selected_check: str | None = None) -> int:
    checks = {
        "basic": ("Basic invocation", check_basic),
        "structured": ("Structured output", check_structured),
        "tool": ("Tool calling", check_tool_calling),
    }
    selected = checks.values() if selected_check is None else (checks[selected_check],)
    exit_code = 0
    blocked = False
    for label, check in selected:
        if blocked:
            print(f"{label}: SKIPPED after a provider or transport error.")
            continue
        try:
            result = check(model)
        except DiagnosticFailure as error:
            print(f"{label}: FAIL. {error}")
            exit_code = 1
        except (OutputParserException, ValidationError):
            print(f"{label}: FAIL. Gemini output could not be parsed or validated.")
            exit_code = 1
        except Exception as error:
            print(f"{label}: BLOCKED. {provider_error_message(error)}")
            blocked = True
            exit_code = 1
        else:
            print(f"{label}: PASS. {result}")
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--confirm-free-tier",
        action="store_true",
        help="Confirm the configured key belongs to a Free-tier Google AI Studio project.",
    )
    parser.add_argument("--check", choices=("basic", "structured", "tool"), help="Run just one check.")
    args = parser.parse_args()
    if not args.confirm_free_tier:
        parser.error("Verify the project is Free tier, then pass --confirm-free-tier.")

    # Keep raw SDK diagnostics and tracing out of this standalone command.
    logging.disable(logging.CRITICAL)
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            model = create_gemini_model(Settings())
        except GeminiConfigurationError as error:
            print(f"Configuration: BLOCKED. {error}")
            return 1
        except Exception:
            print("Configuration: BLOCKED. Check the root .env and Gemini SDK installation.")
            return 1
        return run_diagnostic(model, args.check)


if __name__ == "__main__":
    raise SystemExit(main())
