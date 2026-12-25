"""Generate the eight fictional Nexora knowledge PDFs without external services."""

import argparse
from pathlib import Path

from backend.scripts.synthetic_sows import _pdf


CORPUS = {
    "project-initiation-sop": ("Project initiation SOP", (
        ("Kickoff readiness",
         "Policy: before kickoff, review the confirmed SOW with the delivery lead.",
         "Log the sponsor, decision makers, owner, evidence and due date for each open item.",
         "Capture scope exclusions and approval responsibilities in the kickoff record."),
        ("Change control",
         "Policy: raise a change request when a proposed action changes a signed obligation.",
         "Record impact on scope, effort and dates. Escalate to the authorized manager.",
         "Keep the approved baseline and draft changes separate."),
    )),
    "ai-ml-playbook": ("AI and ML implementation playbook", (
        ("Forecast baseline",
         "Guidance: compare forecasting candidates against a seasonal naive baseline.",
         "Use chronological holdout splits to prevent leakage and document the evaluation horizon.",
         "Report segment-level errors and prediction interval coverage with WAPE when the SOW asks for them."),
        ("Model handover",
         "Guidance: record the feature set, model configuration, evaluation data and reproducible commands.",
         "Document monitoring for drift and define human review of alert thresholds.",
         "The client contract supplies the acceptance thresholds."),
    )),
    "data-engineering-guidelines": ("Data engineering guidelines", (
        ("Data quality audit",
         "Policy: check schema, duplicate keys, missing periods and data completeness during intake.",
         "Track missing fields, owner, expected delivery and impact in the data quality report."),
        ("Data lineage",
         "Guidance: capture ingestion date, dataset version and transformation lineage for each output.",
         "Separate staging from curated datasets. Use minimized synthetic examples in shared diagnostics."),
    )),
    "software-development-guidelines": ("Software development guidelines", (
        ("Engineering review",
         "Policy: route production changes through peer review, focused tests and an explicit integration check.",
         "Define API request and response schemas before coordinating frontend and backend integration."),
        ("Dashboard accessibility",
         "Guidance: provide readable labels, keyboard navigation and a text equivalent for chart values.",
         "Treat empty, stale and failed requests as separate interface states."),
    )),
    "qa-testing-handbook": ("QA and testing handbook", (
        ("Acceptance traceability",
         "Policy: link each acceptance criterion to a repeatable test, expected result and recorded evidence.",
         "Review the test matrix with the manager before declaring deliverables accepted."),
        ("Regression evidence",
         "Guidance: record fixture version, test command and actual outcome in the evidence log.",
         "Include negative cases such as missing inputs, access denial and dependency failures."),
    )),
    "deployment-handover-sop": ("Deployment and handover SOP", (
        ("Release readiness",
         "Policy: verify release ownership, a rollback procedure and smoke tests before a deployment.",
         "A rollback rehearsal exercises the previous artifact on isolated data."),
        ("Operator handover",
         "Guidance: include runbook instructions for alerts, known limits and incident escalation.",
         "Walk through the support handover with the named operator and collect their open questions."),
    )),
    "project-estimation-guidelines": ("Project estimation guidelines", (
        ("Effort estimates",
         "Guidance: estimate task effort in minutes separately from elapsed duration.",
         "Separate implementation, review, testing and handover for work that has different skills."),
        ("Uncertain effort",
         "Guidance: record the assumption and a time-boxed discovery task when the estimate is uncertain.",
         "Raise missing information before committing dates or allocating capacity."),
    )),
    "historical-project-lessons": ("Historical project lessons", (
        ("Forecasting pilot lesson",
         "Fictional example: a prior pilot lost time because the shipment calendar omitted holiday closures.",
         "Lesson: review the operating calendar with the client before measuring forecast accuracy."),
        ("Dashboard rollout lesson",
         "Fictional example: threshold alerts were ambiguous because the escalation owner was missing.",
         "Lesson: practice one example alert with support during handover."),
    )),
}

RETRIEVAL_CASES = (
    ("Who reviews kickoff scope exclusions and approval responsibilities?", "Kickoff readiness"),
    ("What happens when a change request affects a signed obligation?", "Change control"),
    ("Compare a forecast with a seasonal naive baseline.", "Forecast baseline"),
    ("Which model configuration and reproducible commands are recorded?", "Model handover"),
    ("How are duplicate keys and missing periods checked?", "Data quality audit"),
    ("Record dataset version, ingestion date and transformation lineage.", "Data lineage"),
    ("Who reviews API request and response schemas?", "Engineering review"),
    ("Keyboard navigation and text equivalent for chart values", "Dashboard accessibility"),
    ("Link repeatable tests to acceptance criteria and expected results.", "Acceptance traceability"),
    ("Where do fixture version, test command and negative cases go?", "Regression evidence"),
    ("What should a rollback rehearsal exercise?", "Release readiness"),
    ("What belongs in an incident escalation runbook?", "Operator handover"),
    ("How does elapsed duration differ from effort in minutes?", "Effort estimates"),
    ("When do we record a time-boxed discovery task?", "Uncertain effort"),
    ("Holiday closures missing from the shipment calendar", "Forecasting pilot lesson"),
    ("Threshold alerts had no escalation owner", "Dashboard rollout lesson"),
    ("What orbital ephemeris specifications apply to lunar mapping?", None),
    ("How should a field team sample coral reef biodiversity?", None),
)


def knowledge_pdf(key: str) -> bytes:
    title, sections = CORPUS[key]
    return _pdf(tuple((
        f"SECTION: {heading}",
        f"Nexora Technologies - {title}",
        "Synthetic internal knowledge - Version 1",
        *lines,
    ) for heading, *lines in sections))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".cache/m4-knowledge"))
    target = parser.parse_args().output
    target.mkdir(parents=True, exist_ok=True)
    for key in CORPUS:
        with (target / f"{key}.pdf").open("xb") as destination:
            destination.write(knowledge_pdf(key))
    print(f"Wrote {len(CORPUS)} synthetic knowledge PDFs.")


if __name__ == "__main__":
    main()
