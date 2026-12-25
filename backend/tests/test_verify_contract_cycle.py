"""Offline Atlas fixture and diagnostic checks."""

import json
import socket
from unittest.mock import Mock
from uuid import uuid4

import httpx
import httpx2
import pytest
from langchain_core.messages import AIMessage
from sqlalchemy.dialects.postgresql import dialect

from app.contract_analysis import workflow
from app.contract_analysis.review import Correction, correct_snapshot
from app.contract_analysis.schemas import AnalysisSuccess, ManagerInputsV1, TrustedSourceV1
from app.contract_analysis.source_spans import build_source_selections, build_source_spans
from app.contract_analysis.validation_diagnostics import ValidationDiagnostics
from app.contract_analysis.workflow import analyze_contract
from app.core.config import Settings
from app.db.contract_records import audit
from app.integrations.gemini import create_gemini_model
from app.pdf_parser import parse_pdf
from backend.scripts import provision_manager, verify_contract_analysis as standalone
from backend.scripts import verify_contract_cycle as cycle
from backend.scripts.atlas_evaluation import evaluate_atlas
from backend.scripts.contract_analysis_evaluation import verify_evidence
from backend.scripts.synthetic_sows import atlas_sow


def atlas_response(source, *, omit=()):
    spans = build_source_spans(source.parsed.pages)
    selections = spans | build_source_selections(spans)
    # Reviewed label selections are independent of the fixture implementation and assigned IDs.
    labels = (
        ("client_name", "Atlas Logistics"), ("provider_name", "Nexora Technologies"),
        ("objectives", "The objective is to forecast weekly outbound pallet demand to plan dock staffing."),
        ("scope_inclusions", "Nexora will use de-identified dispatch history to build a forecast and dashboard."),
        ("client_responsibilities", "Atlas supplies de-identified dispatch records for the pilot."),
        ("scope_exclusions", "Route optimization and live data feeds are out of scope."),
        ("timeline", "The project duration is six weeks."),
        ("deliverables", "Dispatch data quality report due 2027-04-16."),
        ("deliverables", "Weekly pallet demand forecast and evaluation report due 2027-04-30."),
        ("deliverables", "Dock staffing dashboard and handover notes due 2027-05-14."),
        ("acceptance_criteria", "Acceptance requires weighted absolute percentage error at most 15 percent."),
        ("acceptance_criteria", "Acceptance requires interval coverage at least 80 percent."),
    )
    return AIMessage(content=json.dumps({"records": [
        {"kind": kind, "span": next(span.id for span in selections.values() if span.text == label)}
        for kind, label in labels if kind not in omit
    ]}), response_metadata={"finish_reason": "STOP"})


@pytest.mark.parametrize("omit", [(), ("objectives", "scope_inclusions")])
def test_atlas_expected_facts_and_bounded_correction(omit):
    source = TrustedSourceV1(uuid4(), parse_pdf(atlas_sow()), ManagerInputsV1(client_name="Atlas Logistics"))
    model = Mock()
    model.bind.return_value.invoke.return_value = atlas_response(source, omit=omit)
    diagnostic = ValidationDiagnostics()
    extraction = analyze_contract(source, model, diagnostics=diagnostic)
    assert isinstance(extraction, AnalysisSuccess), diagnostic.details
    model.bind.return_value.invoke.assert_called_once()
    assert verify_evidence(source, extraction.facts, extraction.evidence)
    evaluated = evaluate_atlas(extraction.facts)
    assert evaluated.expected == 19
    assert evaluated.matched == (16 if omit else 19)
    corrected = correct_snapshot(source, extraction, Correction.model_validate(cycle._correction(extraction.facts, evaluated)),
                                 uuid4(), uuid4())
    result = evaluate_atlas(corrected.facts, corrected=True)
    assert result.matched == result.expected == 19 and result.unexpected_count == 0


@pytest.mark.parametrize("flags", [[], ["--confirm-live"]])
def test_live_e2e_requires_both_flags(monkeypatch, flags):
    run = Mock(side_effect=AssertionError("No hosted work"))
    monkeypatch.setattr(cycle, "_run", run)
    with pytest.raises(SystemExit):
        cycle.main(["--target", cycle.TARGET, "--phase", "e2e", *flags])
    run.assert_not_called()


@pytest.mark.parametrize("case", ["parity", "configuration", "pre_transport", "connection", "http_429",
                                  "http_503", "http_504", "malformed_response", "timeout"])
def test_atlas_gemini_sdk_wire_and_failure_mapping(monkeypatch, tmp_path, case):
    def blocked(*_args, **_kwargs):
        pytest.fail("Unexpected network access during SDK interception")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", blocked)
    monkeypatch.delenv("GOOGLE_GENAI_HTTP_CLIENT", raising=False)
    monkeypatch.delenv("CLIENTLAUNCH_GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "synthetic-ambient-google")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-ambient-gemini")
    env = tmp_path / ".env"
    env.write_text(f"CLIENTLAUNCH_SUPABASE_URL=https://{cycle.TARGET}.supabase.co\n"
                   "CLIENTLAUNCH_GEMINI_API_KEY=synthetic-explicit\n", encoding="utf-8")
    monkeypatch.setattr(provision_manager, "ROOT_ENV", env)
    # Use the two actual environment loaders with a synthetic credential.
    standalone_settings = Settings(_env_file=env)
    integrated_settings = Settings(_env_file=None, generation_provider="gemini", gemini_api_key=cycle.target_config(cycle.TARGET)[
        "CLIENTLAUNCH_GEMINI_API_KEY"])
    assert integrated_settings.contract_analysis_timeout_seconds == 90
    source = TrustedSourceV1(uuid4(), parse_pdf(atlas_sow()), ManagerInputsV1(client_name="Atlas Logistics"))
    requests, sdk_requests = [], []
    sensitive_message = "synthetic-private-provider-detail"

    def intercept(request):
        assert request.method == "POST"
        assert request.url.path.endswith("/models/gemini-3.8-flash:generateContent")
        assert request.headers["x-goog-api-key"] == "synthetic-explicit"
        assert request.headers["X-Server-Timeout"] == "90"
        assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 90.0)
        requests.append(json.loads(request.content))
        if case == "connection":
            raise httpx2.ConnectError(sensitive_message, request=request)
        if case == "timeout":
            raise httpx2.ReadTimeout(sensitive_message, request=request)
        if case == "http_429":
            return httpx2.Response(429, json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                                        "message": sensitive_message}})
        if case in {"http_503", "http_504"}:
            status = 503 if case == "http_503" else 504
            provider_status = "UNAVAILABLE" if status == 503 else "DEADLINE_EXCEEDED"
            return httpx2.Response(status, json={"error": {"code": status, "status": provider_status,
                                                          "message": sensitive_message}})
        if case == "malformed_response":
            return httpx2.Response(200, text=sensitive_message)
        return httpx2.Response(200, json={"candidates": [{
            "content": {"role": "model", "parts": [{"text": atlas_response(source).content}]}, "finishReason": "STOP",
        }]})

    def factory(settings, **options):
        model = create_gemini_model(settings, **options)
        client = model.client._api_client
        failure = RuntimeError(sensitive_message) if case == "pre_transport" else None
        sdk_request = Mock(wraps=client.request, side_effect=failure)
        sdk_requests.append(sdk_request)
        monkeypatch.setattr(client, "request", sdk_request)
        transport = httpx2.MockTransport(intercept)
        monkeypatch.setattr(client._httpx_client, "_transport_for_url", lambda _url: transport)
        assert client._httpx_client.follow_redirects is False
        return model

    if case == "parity":
        monkeypatch.setattr(standalone, "Settings", lambda: standalone_settings)
        monkeypatch.setattr(standalone, "fixture_sources", lambda _versions: (source,))
        monkeypatch.setattr(standalone, "run_diagnostic", lambda model, sources, **_: (
            0 if isinstance(analyze_contract(sources[0], model), AnalysisSuccess) else 1
        ))
        monkeypatch.setattr(standalone, "create_gemini_model", factory)
        assert standalone.main(["--confirm-live", "--confirm-free-tier", "--fixture-1-only", "--model",
                                "gemini-3.8-flash", "--timeout-90-seconds"]) == 0

    monkeypatch.setattr(workflow, "create_gemini_model", factory)
    if case == "configuration":
        integrated_settings = integrated_settings.model_copy(update={"gemini_api_key": None})

    metrics = workflow.ModelCallMetrics()
    with workflow.observe_model_call(metrics):
        result = workflow.analyze_with_generation(source, integrated_settings)
    for sdk_request in sdk_requests:
        sdk_request.assert_called_once()
        options = sdk_request.call_args.args[3]
        assert options.timeout == 90_000 and options.retry_options.attempts == 1
    assert metrics.invocations == (0 if case == "configuration" else 1)
    if case == "parity":
        assert len(requests) == 2 and requests[0] == requests[1]
        assert requests[0]["systemInstruction"]["parts"][0]["text"] == workflow.SYSTEM_INSTRUCTIONS
        assert requests[0]["generationConfig"] == {
            "candidateCount": 1, "maxOutputTokens": 8192, "responseMimeType": "application/json",
            "responseJsonSchema": workflow.source_span_response_schema(), "thinkingConfig": {"thinking_level": "LOW"},
        }
        assert isinstance(result, AnalysisSuccess) and metrics.outcome == "response_received"
    else:
        expected = {
            "configuration": ("model_configuration", "configuration_error", 0, None),
            "pre_transport": ("model_unavailable", "provider_error", 0, None),
            "connection": ("model_unavailable", "provider_error", 1, None),
            "http_429": ("model_unavailable", "quota_rejected", 1, 429),
            "http_503": ("model_unavailable", "provider_error", 1, 503),
            "http_504": ("model_timeout", "timeout", 1, 504),
            "malformed_response": ("model_unavailable", "provider_error", 1, None),
            "timeout": ("model_timeout", "timeout", 1, None),
        }[case]
        assert (result.code, metrics.outcome, len(requests), metrics.error.http_status) == expected
        if case == "connection":
            assert metrics.error.category == "transport" and metrics.error.exception_class == "ConnectError"
        if case == "http_503":
            session = Mock()
            row, manager = Mock(id=uuid4(), organization_id=uuid4(), advance_attempts=1), Mock(profile_id=uuid4())
            audit(session, row, manager, "extraction_failed", advance_id=uuid4(), error_code=result.code,
                  provider_error=metrics.error)
            details = session.execute.call_args.args[0].compile(dialect=dialect()).params["details"]
            assert details["provider_failure"] == {
                "phase": "extraction", "category": "server_error", "exception_class": "GoogleAPIError",
                "http_status": 503, "provider_status": "UNAVAILABLE",
            }
            assert sensitive_message not in str(details)
        assert sensitive_message not in repr(metrics)
