"""Opt-in Gemini smoke test of the local synthetic SOW fixtures."""

import argparse
import json
import logging
from collections.abc import Sequence
from dataclasses import asdict
from time import perf_counter
from typing import Literal
from uuid import UUID
from warnings import catch_warnings, simplefilter

from langchain_core.language_models.base import LanguageModelInput
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable
from langsmith.run_helpers import tracing_context

from app.contract_analysis.schemas import AnalysisFailure, ManagerInputsV1, TrustedSourceV1
from app.contract_analysis.validation_diagnostics import ValidationDiagnostics, ValidationProblem
from app.contract_analysis.workflow import ModelCallMetrics, analyze_contract
from app.core.config import Settings
from app.integrations.gemini import create_gemini_model
from app.integrations.generation import create_generation_model
from app.integrations.groq import MODEL as GROQ_MODEL, GroqGeneration
from app.pdf_parser import parse_pdf
from backend.scripts.atlas_evaluation import CLIENT as ATLAS_CLIENT, evaluate_atlas
from backend.scripts.contract_analysis_evaluation import evaluate, verify_evidence
from backend.scripts.synthetic_sows import atlas_sow, synthetic_sows

MODEL = "gemini-3.1-flash-lite"
ALTERNATIVE_MODEL = "gemini-3.8-flash"
FLASH_CANDIDATE = "gemini-3.6-flash"
ATLAS = "atlas"
FixtureVersion = Literal[1, 2, "atlas"]
VERSIONS: tuple[Literal[1, 2], ...] = (1, 2)


def _parse_fixture(version: int, pdf: bytes) -> TrustedSourceV1:
    return TrustedSourceV1(UUID(int=version), parse_pdf(pdf), ManagerInputsV1(client_name="Acme Logistics"))


def _atlas_source() -> TrustedSourceV1:
    return TrustedSourceV1(UUID(int=3), parse_pdf(atlas_sow()), ManagerInputsV1(client_name=ATLAS_CLIENT))


def fixture_sources(versions: tuple[FixtureVersion, ...] = VERSIONS) -> tuple[TrustedSourceV1, ...]:
    pdfs = synthetic_sows()
    return tuple(_atlas_source() if version == ATLAS else _parse_fixture(version, pdfs[version - 1]) for version in versions)


def _provider_report(metrics: ModelCallMetrics) -> dict:
    return {
        "invocations": metrics.invocations, "outcome": metrics.outcome, "input_tokens": metrics.input_tokens,
        "output_tokens": metrics.output_tokens, "total_tokens": metrics.total_tokens,
        "error": metrics.error.report_fields() if metrics.error is not None else None,
    }


def check_fixture(
    version: FixtureVersion, source: TrustedSourceV1, model: Runnable[LanguageModelInput, AIMessage] | GroqGeneration, *,
    model_name: str = MODEL, inspect_synthetic: bool = False,
) -> tuple[dict, bool]:
    started = perf_counter()
    metrics = ModelCallMetrics()
    report = {
        "fixture": version, "model": model_name, "status": "failed", "failure_code": None, "failure_stage": None,
        "validated_facts": 0, "evidence_spans": 0, "evidence_verified": None, "evaluation": None, "gates": None,
    }
    stop = False
    diagnostics = ValidationDiagnostics()
    try:
        if inspect_synthetic:
            # Regenerate and parse the local fixture before authorizing any text preview.
            reference = _atlas_source() if version == ATLAS else _parse_fixture(version, synthetic_sows()[version - 1])
            if source != reference:
                report.update(failure_code="inspection_fixture_mismatch", failure_stage="diagnostic",
                              elapsed_seconds=round(perf_counter() - started, 3), provider=_provider_report(metrics),
                              validation_errors=[], validation_errors_truncated=False)
                return report, True
            diagnostics = ValidationDiagnostics({page.page_number: page.text for page in reference.parsed.pages})
        outcome = analyze_contract(source, model, metrics=metrics, diagnostics=diagnostics)
        if isinstance(outcome, AnalysisFailure):
            report["failure_code"] = outcome.code
            if (outcome.code in ("model_unavailable", "model_timeout", "model_configuration") or
                    metrics.outcome not in ("not_called", "response_received")):
                report["failure_stage"] = "provider"
                stop = True
            elif (outcome.code in ("model_incomplete", "model_refused") or
                  (outcome.code == "output_limit" and diagnostics.details and
                   diagnostics.details[0]["subsystem"] == "response")):
                report["failure_stage"] = "model_output"
            else:
                report["failure_stage"] = "validation"
        else:
            report["validated_facts"] = len(outcome.facts.facts)
            report["evidence_spans"] = len(outcome.evidence.spans)
            report["gates"] = outcome.facts.gates.model_dump()
            report["evidence_verified"] = verify_evidence(source, outcome.facts, outcome.evidence)
            if not report["evidence_verified"]:
                report["failure_stage"] = "evidence_verification"
                report["failure_code"] = "evidence_mismatch"
            else:
                evaluation = evaluate_atlas(outcome.facts) if version == ATLAS else evaluate(version, outcome.facts)
                report["evaluation"] = asdict(evaluation)
                if evaluation.matched != evaluation.expected or evaluation.unexpected_count:
                    report["failure_stage"] = "fixture_evaluation"
                    report["failure_code"] = "fixture_mismatch"
                else:
                    report["status"] = "passed"
    except Exception:
        if not any(detail["subsystem"] == "internal" for detail in diagnostics.details):
            diagnostics.add(ValidationProblem("internal.diagnostic"))
        report["failure_code"] = "diagnostic_error"
        report["failure_stage"] = "diagnostic"
        stop = True
    report["elapsed_seconds"] = round(perf_counter() - started, 3)
    report["provider"] = _provider_report(metrics)
    report["validation_errors"] = diagnostics.details
    report["validation_errors_truncated"] = diagnostics.truncated
    return report, stop


def run_diagnostic(
    model: Runnable[LanguageModelInput, AIMessage] | GroqGeneration, sources: tuple[TrustedSourceV1, ...], *,
    versions: tuple[FixtureVersion, ...] = VERSIONS, model_name: str = MODEL, inspect_synthetic: bool = False,
) -> int:
    passed = []
    failed = []
    invocations = 0
    for version, source in zip(versions, sources, strict=True):
        report, stop = check_fixture(version, source, model, model_name=model_name, inspect_synthetic=inspect_synthetic)
        print(json.dumps(report))
        invocations += report["provider"]["invocations"]
        (passed if report["status"] == "passed" else failed).append(version)
        if stop:
            break
    benchmark = (ATLAS,) if versions == (ATLAS,) else VERSIONS
    skipped = [version for version in benchmark if version not in passed and version not in failed]
    print(json.dumps({"summary": {"passed": passed, "failed": failed, "skipped": skipped,
                                  "invocations": invocations}}))
    return 0 if len(passed) == len(versions) else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--provider", choices=("gemini", "groq"), default="gemini")
    parser.add_argument("--confirm-live", action="store_true", help="Authorize the selected live synthetic check.")
    parser.add_argument("--confirm-free-tier", action="store_true", help="Confirm the selected key uses the Free tier.")
    fixtures = parser.add_mutually_exclusive_group()
    fixtures.add_argument("--fixture-1-only", dest="fixture", action="store_const", const=1,
                          help="Attempt only fixture 1, at most once.")
    fixtures.add_argument("--fixture-2-only", dest="fixture", action="store_const", const=2,
                          help="Attempt only fixture 2 with Gemini 3.8 Flash and the 90-second timeout.")
    fixtures.add_argument("--atlas-only", dest="fixture", action="store_const", const=ATLAS,
                          help="Evaluate the validated synthetic Atlas PDF in memory.")
    parser.add_argument("--model", choices=(MODEL, ALTERNATIVE_MODEL, FLASH_CANDIDATE, GROQ_MODEL),
                        help="Select a diagnostic model. Flash requires a single fixture.")
    parser.add_argument("--timeout-90-seconds", action="store_true",
                        help="Use a 90-second timeout for a single approved Flash fixture.")
    parser.add_argument("--inspect-synthetic", action="store_true", help="Print bounded previews for rejected local fixtures.")
    try:
        args, unknown = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        parser.error("Only the documented diagnostic flags are accepted.")
    if unknown:
        parser.error("Only the documented diagnostic flags are accepted.")
    args.model = args.model or (GROQ_MODEL if args.provider == "groq" else MODEL)
    if not (args.confirm_live and args.confirm_free_tier):
        parser.error("Confirm the selected project's Free tier, then pass --confirm-live and --confirm-free-tier.")
    if args.provider == "groq":
        if args.fixture != ATLAS or args.model != GROQ_MODEL or args.inspect_synthetic:
            parser.error("Groq qualification uses only --atlas-only with GPT-OSS 120B and sanitized output.")
    elif args.model == GROQ_MODEL:
        parser.error("GPT-OSS 120B requires --provider groq.")
    if args.model == ALTERNATIVE_MODEL and args.fixture is None:
        parser.error("Gemini 3.8 Flash requires a single fixture.")
    if args.fixture == 2 and (args.model != ALTERNATIVE_MODEL or not args.timeout_90_seconds):
        parser.error("--fixture-2-only requires --model gemini-3.8-flash and --timeout-90-seconds.")
    if args.fixture == ATLAS and args.provider == "gemini" and (args.model == MODEL or not args.timeout_90_seconds):
        parser.error("--atlas-only requires an approved Flash model and --timeout-90-seconds.")
    if args.model == FLASH_CANDIDATE and args.fixture != ATLAS:
        parser.error("Gemini 3.6 Flash requires --atlas-only.")
    if args.timeout_90_seconds and args.model == MODEL:
        parser.error("--timeout-90-seconds requires an approved Flash model and a single fixture.")
    versions = (args.fixture,) if args.fixture is not None else VERSIONS

    previous_log_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with tracing_context(enabled=False, parent=False, inherit_parent_tags_and_metadata=False), catch_warnings():
            simplefilter("ignore")
            try:
                settings = Settings()
                if args.provider == "groq":
                    model = create_generation_model(settings.model_copy(update={"generation_provider": "groq"}), None,
                                                    90 if args.timeout_90_seconds else settings.contract_analysis_timeout_seconds,
                                                    create_gemini_model)
                elif args.model in {ALTERNATIVE_MODEL, FLASH_CANDIDATE}:
                    model = create_gemini_model(
                        settings.model_copy(update={"gemini_model": args.model}), thinking_level="low",
                        diagnostic_timeout_seconds=90 if args.timeout_90_seconds else None, allow_redirects=False,
                    )
                else:
                    if settings.gemini_model.strip() != MODEL:
                        raise ValueError
                    model = create_gemini_model(settings, allow_redirects=False)
            except Exception:
                print(f"Configuration blocked. Check the root {args.provider} key and the {args.model} model setup.")
                return 1
            try:
                sources = fixture_sources(versions)
            except Exception:
                print("Fixture preparation failed. No Gemini invocations were made.")
                return 1
            return run_diagnostic(model, sources, versions=versions,
                                  model_name=args.model, inspect_synthetic=args.inspect_synthetic)
    finally:
        logging.disable(previous_log_level)


if __name__ == "__main__":
    raise SystemExit(main())
