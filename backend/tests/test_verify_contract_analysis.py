import json
import logging
import socket
from dataclasses import replace
from unittest.mock import Mock

import pytest
from google.genai.errors import ClientError, ServerError
from httpx2 import MockTransport, Response
from langchain_core.exceptions import ModelAuthenticationError, ModelInvalidRequestError, ModelRateLimitError
from langchain_core.messages import AIMessage
from langchain_google_genai.chat_models import (
    GoogleAuthenticationError, GoogleInvalidRequestError, GoogleModelNotFoundError, GooglePermissionDeniedError,
    GoogleRateLimitError,
)
from langsmith.run_helpers import get_tracing_context
from pydantic import ValidationError

from app.contract_analysis.provider_errors import describe_provider_error
from app.contract_analysis.schemas import MAX_CANDIDATE_RECORDS, AnalysisSuccess, ContractFactsV1, ExtractionCandidateV1
from app.contract_analysis.validation_diagnostics import ValidationDiagnostics, ValidationProblem
from app.contract_analysis import workflow
from app.contract_analysis.workflow import analyze_contract, source_span_response_schema
from app.core.config import Settings
from app.integrations.gemini import create_gemini_model
from backend.scripts import verify_contract_analysis as diagnostic
from backend.scripts.contract_analysis_evaluation import evaluate, verify_evidence
from backend.tests.contract_analysis_labels import add_fact, cite, labelled_candidate
from backend.tests.contract_analysis_responses import span_candidate

FLAGS = ["--confirm-live", "--confirm-free-tier"]
ALTERNATIVE_FLAGS = ["--model", "gemini-3.8-flash", "--fixture-1-only"]
FIXTURE_2_FLAGS = ["--model", "gemini-3.8-flash", "--fixture-2-only"]
ATLAS_FLAGS = ["--model", "gemini-3.6-flash", "--atlas-only"]
TIMEOUT_FLAG = "--timeout-90-seconds"
PRIVATE = "synthetic-private-api-key-never-printed"


def reply(source, version, *, candidate=None, usage=None):
    payload = labelled_candidate(version) if candidate is None else candidate
    if "quotations" in payload:
        payload = span_candidate(source, payload)
    return AIMessage(content=json.dumps(payload),
                     response_metadata={"finish_reason": "STOP"}, usage_metadata=usage)


def reports(capsys):
    lines = capsys.readouterr().out.splitlines()
    *fixtures, summary = map(json.loads, lines)
    return fixtures, summary["summary"]


def test_atlas_qualification_uses_one_exact_fixture_and_captures_evidence(model, capsys):
    from backend.tests.test_verify_contract_cycle import atlas_response

    [atlas] = diagnostic.fixture_sources((diagnostic.ATLAS,))
    model.bind.return_value.invoke.return_value = atlas_response(atlas)
    assert diagnostic.main([*ATLAS_FLAGS, TIMEOUT_FLAG, *FLAGS]) == 0
    [row], summary = reports(capsys)
    assert row["evaluation"]["matched"] == row["evaluation"]["expected"] == 19
    assert row["evidence_verified"] and summary["invocations"] == 1
    assert summary["passed"] == ["atlas"] and summary["skipped"] == []
    args, options = diagnostic.create_gemini_model.call_args
    assert args[0].gemini_model == "gemini-3.6-flash"
    assert options == {"thinking_level": "low", "diagnostic_timeout_seconds": 90, "allow_redirects": False}


@pytest.fixture(scope="module")
def sources():
    return diagnostic.fixture_sources()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("A diagnostic test attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


@pytest.fixture
def model(monkeypatch):
    model = Mock()
    settings = Settings(_env_file=None, gemini_api_key=PRIVATE)
    monkeypatch.setattr(diagnostic, "Settings", Mock(return_value=settings))
    monkeypatch.setattr(diagnostic, "create_gemini_model", Mock(return_value=model))
    return model


@pytest.mark.parametrize("args", [
    [], FLAGS[:1], FLAGS[1:], ["--fixture-1-only"], [FLAGS[0], "--fixture-1-only"],
    [*ALTERNATIVE_FLAGS, FLAGS[0]], [*ALTERNATIVE_FLAGS, FLAGS[1]],
    [*ALTERNATIVE_FLAGS[:-1], *FLAGS], ["--model", PRIVATE, *FLAGS],
    [*ALTERNATIVE_FLAGS, TIMEOUT_FLAG, FLAGS[0]], [*ALTERNATIVE_FLAGS, TIMEOUT_FLAG, FLAGS[1]],
    [*ALTERNATIVE_FLAGS[:-1], TIMEOUT_FLAG, *FLAGS], ["--fixture-1-only", TIMEOUT_FLAG, *FLAGS],
    [*ATLAS_FLAGS, *FLAGS], [*ATLAS_FLAGS, TIMEOUT_FLAG, FLAGS[0]], [*ATLAS_FLAGS[:-1], TIMEOUT_FLAG, *FLAGS],
    [*FIXTURE_2_FLAGS, TIMEOUT_FLAG, FLAGS[0]], [*FIXTURE_2_FLAGS, TIMEOUT_FLAG, FLAGS[1]],
    [*FIXTURE_2_FLAGS, *FLAGS], ["--fixture-2-only", TIMEOUT_FLAG, *FLAGS],
    [*FIXTURE_2_FLAGS, "--fixture-1-only", TIMEOUT_FLAG, *FLAGS],
])
def test_cli_rejects_unconfirmed_or_unbounded_requests_before_setup(args, monkeypatch, capsys):
    load, factory, prepare = Mock(), Mock(), Mock()
    monkeypatch.setattr(diagnostic, "Settings", load)
    monkeypatch.setattr(diagnostic, "create_gemini_model", factory)
    monkeypatch.setattr(diagnostic, "fixture_sources", prepare)
    with pytest.raises(SystemExit) as error:
        diagnostic.main(args)
    assert error.value.code == 2
    load.assert_not_called()
    factory.assert_not_called()
    prepare.assert_not_called()
    assert PRIVATE not in capsys.readouterr().err


def test_cli_invokes_the_real_workflow_twice_and_reports_actual_usage(model, sources, capsys, monkeypatch):
    usage = {"input_tokens": 501, "output_tokens": 245, "total_tokens": 812}
    model.bind.return_value.invoke.side_effect = [reply(sources[0], 1, usage=usage), reply(sources[1], 2)]
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    assert diagnostic.main(FLAGS) == 0
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [1, 2], "failed": [], "skipped": [], "invocations": 2}
    diagnostic.create_gemini_model.assert_called_once_with(diagnostic.Settings.return_value, allow_redirects=False)
    assert model.bind.return_value.invoke.call_count == 2
    assert model.bind.call_count == 2
    for call in model.bind.call_args_list:
        assert call.kwargs == {
            "response_mime_type": "application/json",
            "response_json_schema": source_span_response_schema(),
            "max_output_tokens": 8192, "max_retries": 1, "automatic_continuation": False,
        }
    for row in fixtures:
        assert row["model"] == diagnostic.MODEL and row["elapsed_seconds"] >= 0
        assert row["provider"]["outcome"] == "response_received" and row["provider"]["invocations"] == 1
        assert row["evidence_verified"] and row["validated_facts"] > 0 and row["evidence_spans"] > 0
        assert row["evaluation"]["matched"] == row["evaluation"]["expected"] == 16
        assert row["gates"] == {"planning_blocked": False, "scheduling_blocked": False, "approval_blocked": False}
    assert all(fixtures[0]["provider"][key] == tokens for key, tokens in usage.items())
    assert all(fixtures[1]["provider"][key] is None for key in usage)


@pytest.mark.parametrize(("error_type", "provider_outcome"), [
    (ModelInvalidRequestError, "request_rejected"),
    (ModelAuthenticationError, "access_denied"),
    (ModelRateLimitError, "quota_rejected"),
    (TimeoutError, "timeout"),
    (RuntimeError, "provider_error"),
])
def test_provider_failure_stops_after_one_call(error_type, provider_outcome, model, sources, capsys, caplog, monkeypatch):
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")

    def fail(_messages):
        assert get_tracing_context()["enabled"] is False
        logging.getLogger("google_genai._api_client").warning(PRIVATE)
        raise error_type(PRIVATE)

    model.bind.return_value.invoke.side_effect = fail
    assert diagnostic.run_diagnostic(model, sources) == 1
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [], "failed": [1], "skipped": [2], "invocations": 1}
    [row] = fixtures
    assert row["failure_stage"] == "provider" and row["provider"]["outcome"] == provider_outcome
    assert row["provider"]["total_tokens"] is None
    assert row["provider"]["error"]["exception_class"] == error_type.__name__
    assert PRIVATE not in json.dumps(row) and PRIVATE not in caplog.text
    model.bind.return_value.invoke.assert_called_once()


def test_provider_failure_on_second_fixture_preserves_first_success(model, sources, capsys):
    model.bind.return_value.invoke.side_effect = [reply(sources[0], 1), ModelRateLimitError(PRIVATE)]
    assert diagnostic.run_diagnostic(model, sources) == 1
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [1], "failed": [2], "skipped": [], "invocations": 2}
    assert fixtures[0]["status"] == "passed"
    assert fixtures[1]["provider"]["outcome"] == "quota_rejected"


def test_sdk_validation_failure_stops_at_the_provider_boundary(model, sources, capsys):
    with pytest.raises(ValidationError) as error:
        ExtractionCandidateV1.model_validate({"private": PRIVATE})
    model.bind.side_effect = error.value
    assert diagnostic.run_diagnostic(model, sources) == 1
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [], "failed": [1], "skipped": [2], "invocations": 0}
    assert fixtures[0]["failure_stage"] == "provider"
    assert fixtures[0]["provider"]["outcome"] == "provider_error"
    assert fixtures[0]["provider"]["error"]["category"] == "sdk_validation"
    assert PRIVATE not in json.dumps(fixtures)
    model.bind.assert_called_once()
    model.bind.return_value.invoke.assert_not_called()


def test_adapter_zero_defaults_are_reported_as_unavailable(model, sources):
    model.bind.return_value.invoke.return_value = reply(
        sources[0], 1, usage={"input_tokens": 501, "output_tokens": 245, "total_tokens": 0},
    )
    report, _ = diagnostic.check_fixture(1, sources[0], model)
    assert report["status"] == "passed"
    assert report["provider"]["total_tokens"] is None
    assert report["provider"]["input_tokens"] == 501


def test_validation_failure_is_reported_separately_and_next_fixture_is_attempted(model, sources, capsys):
    candidate = span_candidate(sources[0], labelled_candidate(1))
    candidate["records"][0]["span"] = PRIVATE
    model.bind.return_value.invoke.side_effect = [reply(sources[0], 1, candidate=candidate), reply(sources[1], 2)]
    assert diagnostic.run_diagnostic(model, sources) == 1
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [2], "failed": [1], "skipped": [], "invocations": 2}
    assert fixtures[0]["provider"]["outcome"] == "response_received"
    assert (fixtures[0]["failure_stage"], fixtures[0]["failure_code"]) == ("validation", "invalid_references")
    assert fixtures[0]["validation_errors"][0]["rule"] == "references.unknown_source_span"
    assert fixtures[0]["evaluation"] is None and PRIVATE not in json.dumps(fixtures)


def test_semantic_differences_are_reported_even_with_verified_quotations(model, sources):
    candidate = labelled_candidate(1)
    candidate["facts"] = [row for row in candidate["facts"] if row["key"] != "quality"]
    next(row for row in candidate["facts"] if row["key"] == "wape")["quotes"] = [
        next(row for row in candidate["facts"] if row["key"] == "wape")["quotes"][0],
    ]
    text = "Version 1 - Pilot baseline"
    add_fact(candidate, "unlabelled", "explicit_skills", text, [cite(candidate, 1, text)])
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=candidate)
    report, stop = diagnostic.check_fixture(1, sources[0], model)
    assert not stop and report["evidence_verified"] and report["failure_stage"] == "fixture_evaluation"
    assert {row["field"] for row in report["evaluation"]["missing"]} == {"quality", "quality_deadline", "wape"}
    assert {row["field"] for row in report["evaluation"]["incorrect"]} == {"approval_blocked"}
    assert report["evaluation"]["unexpected_count"] == 1


def test_revision_requires_added_scope_and_interval_coverage(model, sources):
    candidate = labelled_candidate(2)
    candidate["facts"] = [row for row in candidate["facts"] if row["key"] not in ("extra_scope", "extra_req", "interval")]
    model.bind.return_value.invoke.return_value = reply(sources[1], 2, candidate=candidate)
    report, _ = diagnostic.check_fixture(2, sources[1], model)
    assert report["evidence_verified"]
    assert {row["field"] for row in report["evaluation"]["missing"]} == {"extra_scope", "interval"}


@pytest.mark.parametrize("selection", ["precise", "precise_with_parent", "precise_with_prefix", "compound"])
def test_revision_interval_bound_is_independent_of_preceding_wape_window(model, sources, selection):
    source = sources[1]
    candidate = span_candidate(source, labelled_candidate(2))
    row = next(row for row in candidate["records"] if row["span"] == "P2-S006-C002")
    if selection == "compound":
        row["span"] = "P2-S006"
    elif selection == "precise_with_parent":
        row["support"] = ["P2-S006"]
    elif selection == "precise_with_prefix":
        row["support"] = ["P2-S006-C001"]
    model.bind.return_value.invoke.return_value = reply(source, 2, candidate=candidate)
    result = analyze_contract(source, model)

    assert isinstance(result, AnalysisSuccess) and verify_evidence(source, result.facts, result.evidence)
    [interval] = [bound for bound in result.facts.bounds if bound.metric == "interval coverage"]
    assert (interval.comparator, interval.threshold, interval.unit, interval.condition) == ("ge", 75, "percent", None)
    [wape] = [bound for bound in result.facts.bounds if bound.metric == "weighted absolute percentage error"]
    assert wape.condition == "on the last eight held-out weeks"
    evidence = {span.id: span.quotation for span in result.evidence.spans}
    if selection == "precise_with_parent":
        assert any(evidence[ref].startswith(wape.condition) for ref in interval.evidence_ids)
    assert not result.facts.gates.approval_blocked
    evaluation = evaluate(2, result.facts)
    assert evaluation.matched == evaluation.expected == 16
    assert evaluation.missing == evaluation.incorrect == [] and evaluation.unexpected_count == 0
    model.bind.return_value.invoke.assert_called_once()


@pytest.mark.parametrize(("kind", "matched", "unexpected"), [(None, 15, 0), ("client_information", 15, 1),
                                                          ("requirements", 16, 0)])
def test_interval_omission_and_classification_are_distinct_from_an_approval_blocker(model, sources, kind, matched,
                                                                                  unexpected):
    source = sources[1]
    candidate = span_candidate(source, labelled_candidate(2))
    [interval] = [row for row in candidate["records"] if row["span"] == "P2-S006-C002"]
    if kind is None:
        candidate["records"].remove(interval)
    else:
        interval["kind"] = kind
    model.bind.return_value.invoke.return_value = reply(source, 2, candidate=candidate)
    report, _ = diagnostic.check_fixture(2, source, model)

    assert report["evidence_verified"] and not report["gates"]["approval_blocked"]
    assert report["evaluation"]["matched"] == matched and report["evaluation"]["unexpected_count"] == unexpected
    assert [entry["field"] for entry in report["evaluation"]["missing"]] == (["interval"] if matched == 15 else [])
    assert report["evaluation"]["incorrect"] == []


def test_fixture_comparison_allows_different_record_order(model, sources):
    candidate = span_candidate(sources[1], labelled_candidate(2))
    candidate["records"].reverse()
    model.bind.return_value.invoke.return_value = reply(sources[1], 2, candidate=candidate)
    report, _ = diagnostic.check_fixture(2, sources[1], model)
    assert report["status"] == "passed", report


def test_evidence_checks_reject_bad_offsets_and_dangling_references(model, sources):
    model.bind.return_value.invoke.return_value = reply(sources[0], 1)
    result = analyze_contract(sources[0], model)
    assert isinstance(result, AnalysisSuccess) and verify_evidence(sources[0], result.facts, result.evidence)
    first, *others = result.evidence.spans
    shifted = first.model_copy(update={"start": first.start + 1, "end": first.end + 1})
    assert not verify_evidence(sources[0], result.facts, result.evidence.model_copy(update={"spans": [shifted, *others]}))
    assert not verify_evidence(sources[0], result.facts, result.evidence.model_copy(update={"spans": others}))


def test_cli_keeps_configuration_exceptions_and_unknown_arguments_out_of_output(model, monkeypatch, capsys):
    monkeypatch.setattr(diagnostic, "Settings", Mock(side_effect=ValueError(PRIVATE)))
    assert diagnostic.main(FLAGS) == 1
    with pytest.raises(SystemExit):
        diagnostic.main([*FLAGS, PRIVATE])
    output = capsys.readouterr()
    assert PRIVATE not in output.out and PRIVATE not in output.err
    model.bind.assert_not_called()


def test_cli_blocks_model_override_before_constructing_a_client(model, monkeypatch):
    monkeypatch.setattr(diagnostic, "Settings", Mock(return_value=Settings(
        _env_file=None, gemini_model="other-model", gemini_api_key=PRIVATE,
    )))
    assert diagnostic.main(FLAGS) == 1
    diagnostic.create_gemini_model.assert_not_called()
    model.bind.assert_not_called()


@pytest.mark.parametrize(("code", "status", "exception_type", "category"), [
    (401, "UNAUTHENTICATED", GoogleAuthenticationError, "authentication"),
    (403, "PERMISSION_DENIED", GooglePermissionDeniedError, "permission_denied"),
    (404, "NOT_FOUND", GoogleModelNotFoundError, "not_found"),
    (429, "RESOURCE_EXHAUSTED", GoogleRateLimitError, "quota_or_rate_limit"),
])
def test_sdk_wrapped_errors_preserve_allowlisted_class_code_and_status(code, status, exception_type, category):
    error = exception_type(PRIVATE)
    error.__cause__ = ClientError(code, {"error": {"status": status, "message": PRIVATE}})
    details = describe_provider_error(error)
    assert (details.exception_class, details.http_status, details.provider_status, details.category) == (
        exception_type.__name__, code, status, category,
    )
    assert PRIVATE not in details.description


@pytest.mark.parametrize(("details", "category", "description_fragment"), [
    (
        [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID",
          "metadata": {"project": PRIVATE}}],
        "authentication", "API key",
    ),
    (
        [{"@type": "type.googleapis.com/google.rpc.BadRequest", "fieldViolations": [{
            "field": "generation_config.response_json_schema.properties.maxItems",
            "description": f"Rejected value {PRIVATE}",
        }]}],
        "schema_rejected", "maxItems",
    ),
    (
        [{"@type": "type.googleapis.com/google.rpc.BadRequest", "fieldViolations": [{
            "field": "generation_config.max_output_tokens", "description": f"Rejected value {PRIVATE}",
        }]}],
        "parameter_rejected", "maxOutputTokens",
    ),
    ([], "request_rejected", "No allowlisted cause"),
])
def test_bad_request_hints_use_static_text(details, category, description_fragment):
    error = GoogleInvalidRequestError(PRIVATE)
    error.__cause__ = ClientError(400, {"error": {
        "status": "INVALID_ARGUMENT", "message": PRIVATE, "details": details,
    }})
    result = describe_provider_error(error)
    assert result.category == category and description_fragment in result.description
    assert PRIVATE not in result.description


def test_unknown_provider_details_and_exception_names_are_redacted():
    UnknownSDKError = type(PRIVATE, (Exception,), {})
    error = UnknownSDKError(PRIVATE)
    error.__cause__ = ServerError(503, {"error": {"status": PRIVATE, "message": PRIVATE}})
    result = describe_provider_error(error)
    assert (result.exception_class, result.http_status, result.provider_status, result.category) == (
        None, 503, None, "server_error",
    )
    assert PRIVATE not in result.description
    assert describe_provider_error(UnknownSDKError(PRIVATE)).category == "unknown"


def test_fixture_1_only_success_parses_and_invokes_once(model, sources, capsys, monkeypatch):
    parser = Mock(wraps=diagnostic.parse_pdf)
    monkeypatch.setattr(diagnostic, "parse_pdf", parser)
    model.bind.return_value.invoke.return_value = reply(sources[0], 1)
    assert diagnostic.main([*FLAGS, "--fixture-1-only"]) == 0
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [1], "failed": [], "skipped": [2], "invocations": 1}
    assert [report["fixture"] for report in fixtures] == [1]
    parser.assert_called_once()
    model.bind.return_value.invoke.assert_called_once()


@pytest.mark.parametrize(("version", "reply_case", "alternative", "timeout_seconds"), [
    (1, "valid", False, 30), (1, "duplicate_json_key", False, 30), (1, "provider_rejection", False, 30),
    (1, "redirect", False, 30), (1, "continuation", False, 30),
    (1, "valid", True, 30), (1, "thinking_over_limit", True, 30), (1, "provider_unavailable", True, 30),
    (1, "valid", True, 90), (1, "provider_deadline", True, 90), (1, "redirect", True, 90),
    (1, "continuation", True, 90), (2, "valid", True, 90), (2, "provider_unavailable", True, 90),
    (2, "redirect", True, 90), (2, "continuation", True, 90),
])
def test_single_fixture_uses_derived_wire_schema_and_checks_raw_sdk_reply(
    capsys, monkeypatch, version, reply_case, alternative, timeout_seconds, sources,
):
    settings = Settings(_env_file=None, gemini_model=diagnostic.MODEL, gemini_api_key=PRIVATE)
    model_name = "gemini-3.8-flash" if alternative else diagnostic.MODEL
    source = sources[version - 1]
    requests = []
    sdk_requests = []

    def intercept(request):
        if requests:
            pytest.fail("The single-fixture diagnostic made a second HTTP transport send")
        assert get_tracing_context()["enabled"] is False
        body = json.loads(request.content)
        assert "tools" not in body
        assert body["systemInstruction"]["parts"][0]["text"] == workflow.SYSTEM_INSTRUCTIONS
        document = json.loads(body["contents"][0]["parts"][0]["text"])
        wire_spans = document["spans"]
        for selection in document["selections"]:
            page = source.parsed.pages[selection["page"] - 1]
            assert page.text[selection["start"]:selection["end"]] == selection["text"]
        assert wire_spans[0]["id"] == "P1-S001"
        for page in source.parsed.pages:
            page_spans = [span for span in wire_spans if span["page"] == page.page_number]
            assert "".join(span["text"] + span["separator"] for span in page_spans) == page.text
            assert all(span["text"] == page.text[span["start"]:span["end"]] for span in page_spans)
        path = request.url.path
        assert path.endswith(f"/models/{model_name}:generateContent")
        requests.append((request.method, body["generationConfig"], request.extensions["timeout"],
                         request.headers.get("X-Server-Timeout")))
        if reply_case == "provider_rejection":
            return Response(400, request=request, json={"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                                 "message": f"Response schema has too many states. {PRIVATE}"}})
        if reply_case == "provider_unavailable":
            return Response(503, request=request, json={"error": {"code": 503, "status": "UNAVAILABLE",
                                                                 "message": PRIVATE}})
        if reply_case == "provider_deadline":
            return Response(504, request=request, json={"error": {"code": 504, "status": "DEADLINE_EXCEEDED",
                                                                 "message": PRIVATE}})
        if reply_case == "redirect":
            return Response(307, request=request, headers={"Location": "https://synthetic-redirect.invalid/probe"})
        candidate = json.dumps(span_candidate(source, labelled_candidate(version)))
        if reply_case == "duplicate_json_key":
            candidate = '{"records":null,' + candidate[1:]
        response = {"candidates": [{
            "content": {"role": "model", "parts": [{"text": candidate}]}, "finishReason": "STOP",
        }]}
        if reply_case == "continuation":
            response["candidates"][0].update(finishReason="CONTINUATION", continuationToken="c3ludGhldGlj")
        if alternative:
            thought_tokens = 8_000 if reply_case == "thinking_over_limit" else 40
            response["usageMetadata"] = {"promptTokenCount": 500, "candidatesTokenCount": 200,
                                         "thoughtsTokenCount": thought_tokens, "totalTokenCount": 700 + thought_tokens}
        return Response(200, request=request, json=response)

    def factory(configured, **kwargs):
        assert configured.gemini_model == model_name
        assert configured.gemini_api_key == settings.gemini_api_key
        model = create_gemini_model(configured, **kwargs)
        api_client = model.client._api_client
        sdk_request = Mock(wraps=api_client.request)
        sdk_requests.append(sdk_request)
        monkeypatch.setattr(api_client, "request", sdk_request)
        transport = MockTransport(intercept)
        monkeypatch.setattr(api_client._httpx_client, "_transport_for_url", lambda _url: transport)
        return model

    build_model = Mock(side_effect=factory)
    monkeypatch.setattr(diagnostic, "create_gemini_model", build_model)
    monkeypatch.setattr(diagnostic, "Settings", Mock(return_value=settings))
    parse_fixture = Mock(wraps=diagnostic._parse_fixture)
    monkeypatch.setattr(diagnostic, "_parse_fixture", parse_fixture)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("GOOGLE_GENAI_HTTP_CLIENT", "httpx2")
    passed = reply_case == "valid"
    selection = ["--model", model_name, f"--fixture-{version}-only"] if alternative else ["--fixture-1-only"]
    args = [*FLAGS, *selection, "--inspect-synthetic"]
    if timeout_seconds == 90:
        args.append(TIMEOUT_FLAG)
    assert diagnostic.main(args) == (0 if passed else 1)
    assert [call.args[0] for call in parse_fixture.call_args_list] == [version, version]
    build_model.assert_called_once()
    assert settings.gemini_model == diagnostic.MODEL
    [sdk_request] = sdk_requests
    sdk_request.assert_called_once()
    sdk_options = sdk_request.call_args.args[3]
    assert sdk_options.timeout == timeout_seconds * 1_000
    assert sdk_options.retry_options.attempts == 1
    config = {
        "candidateCount": 1, "maxOutputTokens": 8192, "responseMimeType": "application/json",
        "responseJsonSchema": source_span_response_schema(),
    }
    if alternative:
        config["thinkingConfig"] = {"thinking_level": "LOW"}
    timeouts = dict.fromkeys(("connect", "read", "write", "pool"), float(timeout_seconds))
    assert requests == [("POST", config, timeouts, str(timeout_seconds))]
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [version] if passed else [], "failed": [] if passed else [version],
                       "skipped": [3 - version], "invocations": 1}
    [row] = fixtures
    assert row["fixture"] == version and row["model"] == model_name
    if reply_case == "provider_rejection":
        assert row["failure_code"] == "model_unavailable"
        assert row["failure_stage"] == "provider" and row["provider"]["outcome"] == "request_rejected"
        assert row["provider"]["error"] == {
            "exception_class": "GoogleInvalidRequestError", "http_status": 400, "provider_status": "INVALID_ARGUMENT",
            "category": "schema_complexity", "description": "Gemini reported a response schema complexity limit.",
        }
    elif reply_case == "provider_unavailable":
        assert row["failure_code"] == "model_unavailable" and row["failure_stage"] == "provider"
        assert row["provider"]["error"]["http_status"] == 503
        assert row["provider"]["error"]["provider_status"] == "UNAVAILABLE"
        assert row["provider"]["error"]["category"] == "server_error"
    elif reply_case == "provider_deadline":
        assert row["failure_stage"] == "provider" and row["evaluation"] is None
        assert row["provider"]["error"]["http_status"] == 504
        assert row["provider"]["error"]["provider_status"] == "DEADLINE_EXCEEDED"
        assert row["provider"]["error"]["category"] == "timeout"
    elif reply_case == "redirect":
        assert row["failure_stage"] == "provider" and row["evaluation"] is None
    elif reply_case == "continuation":
        assert row["failure_code"] == "model_incomplete" and row["failure_stage"] == "model_output"
    elif reply_case == "duplicate_json_key":
        assert row["failure_code"] == "invalid_candidate" and row["failure_stage"] == "validation"
        assert row["provider"]["outcome"] == "response_received"
        assert row["validation_errors"][0]["rule"] == "json.duplicate_key"
    elif reply_case == "thinking_over_limit":
        assert row["provider"]["output_tokens"] == 8_200
        assert row["failure_code"] == "output_limit" and row["failure_stage"] == "model_output"
        assert row["validated_facts"] == row["evidence_spans"] == 0
    else:
        assert row["status"] == "passed" and row["evidence_verified"]
        assert row["evaluation"]["matched"] == row["evaluation"]["expected"] == 16
        assert row["evaluation"]["missing"] == row["evaluation"]["incorrect"] == []
        assert row["evaluation"]["unexpected_count"] == 0
        if alternative:
            assert row["provider"]["input_tokens"] == 500
            assert row["provider"]["output_tokens"] == 240
            assert row["provider"]["total_tokens"] == 740
    assert PRIVATE not in json.dumps(row)


def test_candidate_validation_reports_independent_types_kinds_and_unknown_fields(model, sources):
    candidate = span_candidate(sources[0], labelled_candidate(1))
    candidate["records"][0].update(span={PRIVATE: PRIVATE}, kind="unknown")
    candidate[PRIVATE] = PRIVATE
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=candidate)
    row, _ = diagnostic.check_fixture(1, sources[0], model)
    assert row["failure_code"] == "invalid_candidate" and row["failure_stage"] == "validation"
    problems = {problem["rule"]: problem for problem in row["validation_errors"]}
    assert problems["provider_candidate.string_type"]["location"] == ("records", 0, "span")
    assert problems["provider_candidate.string_type"]["pydantic_type"] == "string_type"
    assert problems["provider_candidate.literal_error"]["location"] == ("records", 0, "kind")
    assert problems["provider_candidate.extra_forbidden"]["location"] == ("<field>",)
    assert all("inspection" not in problem for problem in problems.values())
    assert PRIVATE not in json.dumps(row)
    model.bind.return_value.invoke.assert_called_once()


def test_candidate_validation_distinguishes_missing_evidence_and_oversized_arrays(model, sources):
    candidate = span_candidate(sources[0], labelled_candidate(1))
    first = candidate["records"][0]
    payload = {"records": [{"kind": first["kind"]}]}
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=payload)
    row, _ = diagnostic.check_fixture(1, sources[0], model)
    assert row["failure_code"] == "invalid_candidate"
    assert row["validation_errors"][0]["rule"] == "provider_candidate.missing"
    payload["records"] = [first] * (MAX_CANDIDATE_RECORDS + 1)
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=payload)
    row, _ = diagnostic.check_fixture(1, sources[0], model)
    assert row["failure_code"] == "invalid_candidate"
    assert row["validation_errors"][0]["rule"] == "provider_candidate.too_long"


def test_quote_diagnostics_show_page_and_reference_for_ambiguous_source_text(model, sources):
    candidate = span_candidate(sources[0], labelled_candidate(1))
    actual = sources[0]
    page, *other = actual.parsed.pages
    duplicate = page.text.splitlines()[2]
    changed = replace(page, text=f"{page.text}\n{duplicate}")
    actual = replace(actual, parsed=replace(actual.parsed, pages=(changed, *other),
                                            character_count=actual.parsed.character_count + len(duplicate) + 1))
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=candidate)
    row, _ = diagnostic.check_fixture(1, actual, model)
    assert row["failure_code"] == "invalid_evidence" and row["validated_facts"] == 0
    [problem] = row["validation_errors"]
    assert (problem["rule"], problem["page"], problem["evidence_reference"]) == ("quotation.ambiguous", 1, 4)
    assert PRIVATE not in json.dumps(row)
    model.bind.return_value.invoke.assert_called_once()


@pytest.mark.parametrize(("identifier", "code", "rule"), [
    ("P1-S002", "invalid_evidence", "evidence.imprecise_identity"),
    (PRIVATE, "invalid_references", "references.unknown_source_span"),
])
def test_claim_diagnostics_distinguish_ambiguous_from_unknown_selections(model, sources, identifier, code, rule):
    candidate = {"records": [{"kind": "client_name", "span": identifier}]}
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=candidate)
    row, _ = diagnostic.check_fixture(1, sources[0], model, inspect_synthetic=True)
    [problem] = row["validation_errors"]
    assert row["failure_code"] == code
    assert problem["rule"] == rule and problem["location"] == ("records", 0, "span")
    assert problem["inspection"]["candidate_value"] == "<unavailable>"
    if code == "invalid_evidence":
        assert problem["page"] == 1 and problem["evidence_reference"] == 1
    else:
        assert problem["page"] is None
    assert PRIVATE not in json.dumps(row)


def test_inspection_distinguishes_actual_null_from_missing_payload():
    diagnostics = ValidationDiagnostics({1: "Synthetic source"})
    problem = ValidationProblem("provider_candidate.string_type", ("records", 0, "span"))
    diagnostics.add(problem, {"records": [{"span": None}]})
    diagnostics.add(problem, {"records": [{}]})
    diagnostics.add(problem)
    assert [row["inspection"]["candidate_value"] for row in diagnostics.details] == [None, "<unavailable>", "<unavailable>"]


def test_diagnostic_caps_independent_errors(model, sources):
    candidate = span_candidate(sources[0], labelled_candidate(1))
    candidate["records"].extend([{"kind": PRIVATE}] * 12)
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=candidate)
    row, _ = diagnostic.check_fixture(1, sources[0], model)
    assert len(row["validation_errors"]) == 8 and row["validation_errors_truncated"]
    assert PRIVATE not in json.dumps(row)


def test_unexpected_internal_validation_exception_is_sanitized_and_stops(model, sources, monkeypatch):
    monkeypatch.setattr(workflow, "validate_candidate", Mock(side_effect=RuntimeError(PRIVATE)))
    model.bind.return_value.invoke.return_value = reply(sources[0], 1)
    row, stop = diagnostic.check_fixture(1, sources[0], model, inspect_synthetic=True)
    assert stop and row["failure_stage"] == "diagnostic" and row["failure_code"] == "diagnostic_error"
    assert row["provider"]["outcome"] == "response_received"
    assert row["validation_errors"][0]["rule"] == "internal.deterministic_validation"
    assert PRIVATE not in json.dumps(row)
    model.bind.return_value.invoke.assert_called_once()


def test_snapshot_model_failure_is_identified_separately(model, sources, monkeypatch):
    with pytest.raises(ValidationError) as error:
        ContractFactsV1.model_validate({PRIVATE: PRIVATE})
    monkeypatch.setattr(workflow, "validate_candidate", Mock(side_effect=error.value))
    model.bind.return_value.invoke.return_value = reply(sources[0], 1)
    row, _ = diagnostic.check_fixture(1, sources[0], model)
    assert row["failure_code"] == "invalid_candidate"
    assert all(problem["subsystem"] == "snapshot" and problem["model"] == "ContractFactsV1"
               for problem in row["validation_errors"])
    assert PRIVATE not in json.dumps(row)


def test_cli_synthetic_inspection_requires_flags_and_rejects_document_inputs(model, capsys):
    for args in (["--inspect-synthetic"], [*FLAGS, "--inspect-synthetic", "--file", PRIVATE]):
        with pytest.raises(SystemExit) as error:
            diagnostic.main(args)
        assert error.value.code == 2
    diagnostic.create_gemini_model.assert_not_called()
    assert PRIVATE not in capsys.readouterr().err


def test_inspection_rejects_nonfixture_pages_before_invocation(model, sources):
    source = sources[0]
    page, *others = source.parsed.pages
    replaced = replace(source, parsed=replace(source.parsed, pages=(replace(page, text=PRIVATE), *others)))
    row, stop = diagnostic.check_fixture(1, replaced, model, inspect_synthetic=True)
    assert stop and row["failure_code"] == "inspection_fixture_mismatch"
    assert not row["validation_errors"] and PRIVATE not in json.dumps(row)
    model.bind.assert_not_called()


def test_inspection_cli_displays_only_relevant_synthetic_value_and_skips_fixture_2(model, sources, capsys):
    candidate = {"records": [{"kind": "client_name", "span": None}]}
    model.bind.return_value.invoke.return_value = reply(sources[0], 1, candidate=candidate)
    assert diagnostic.main([*FLAGS, "--fixture-1-only", "--inspect-synthetic"]) == 1
    fixtures, summary = reports(capsys)
    assert summary == {"passed": [], "failed": [1], "skipped": [2], "invocations": 1}
    [problem] = fixtures[0]["validation_errors"]
    assert problem["inspection"]["candidate_value"] is None
    assert problem["inspection"]["source_excerpt"] is None
    model.bind.return_value.invoke.assert_called_once()
