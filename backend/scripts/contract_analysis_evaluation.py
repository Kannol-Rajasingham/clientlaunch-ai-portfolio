"""Score validated snapshots against the hand labels for the two synthetic SOWs."""

import re
from dataclasses import dataclass, field
from typing import Literal

from app.contract_analysis.schemas import (
    ContractBound, ContractEvidenceV1, ContractFactsV1, SowEvidence, TrustedSourceV1,
)
from backend.tests.contract_analysis_labels import ADDITIONAL_SCOPE, labelled_candidate


def words(value: str | None) -> str:
    return " ".join(re.findall(r"[a-z0-9]+|%", (value or "").casefold()))


def relates(value: str | None, label: str) -> bool:
    actual, expected = words(value), words(label)
    return bool(actual and expected and (f" {actual} " in f" {expected} " or f" {expected} " in f" {actual} "))


def preview(value: str) -> str:
    text = " ".join(value.split())
    return text[:117] + "..." if len(text) > 120 else text


@dataclass(frozen=True, slots=True)
class Difference:
    field: str
    expected: str
    actual: str | None


@dataclass(slots=True)
class Evaluation:
    expected: int = 0
    matched: int = 0
    missing: list[Difference] = field(default_factory=list)
    incorrect: list[Difference] = field(default_factory=list)
    unexpected_count: int = 0
    unexpected_examples: list[str] = field(default_factory=list)

    def check(self, name: str, expected: str, actual: str | None, matches: bool) -> None:
        self.expected += 1
        if matches:
            self.matched += 1
        else:
            issues = self.missing if actual is None else self.incorrect
            issues.append(Difference(name, expected, preview(actual) if actual is not None else None))

    def unexpected(self, name: str, actual: str) -> None:
        self.unexpected_count += 1
        if len(self.unexpected_examples) < 6:
            self.unexpected_examples.append(f"{name}: {preview(actual)}")


def verify_evidence(source: TrustedSourceV1, facts: ContractFactsV1, evidence: ContractEvidenceV1) -> bool:
    parsed = source.parsed
    if (evidence.sow_version_id, evidence.sha256, evidence.parser, evidence.parser_version) != (
        source.sow_version_id, parsed.sha256, parsed.parser, parsed.parser_version,
    ):
        return False
    pages = {page.page_number: page.text for page in parsed.pages}
    ids = set()
    for span in evidence.spans:
        if not isinstance(span, SowEvidence) or span.id in ids or span.page not in pages:
            return False
        page = pages[span.page]
        if (not 0 <= span.start < span.end <= len(page) or page[span.start:span.end] != span.quotation or
                page.find(span.quotation) != span.start or page.find(span.quotation, span.start + 1) != -1):
            return False
        ids.add(span.id)
    identity = [getattr(facts.identity, field) for field in type(facts.identity).model_fields]
    return all(
        ids.issuperset(row.evidence_ids)
        for row in (*identity, *facts.sections, *facts.facts, *facts.timeline, *facts.bounds, *facts.dependencies)
    )


_CONTENT = (
    ("objective", ("objectives",), ("forecast", "weekly", "package demand", "capacity planning")),
    ("quality", ("deliverables",), ("data quality report",)),
)
_VERSION_CONTENT = {
    1: (
        ("forecast", ("deliverables",), ("baseline", "candidate forecast", "evaluation")),
        ("handover", ("deliverables",), ("dashboard", "handover", "notes")),
    ),
    2: (
        ("forecast", ("deliverables",), ("candidate model", "interval coverage report")),
        ("handover", ("deliverables",), ("dashboard", "threshold runbook", "handover")),
        ("extra_scope", ("scope_inclusions", "requirements", "deliverables"),
         ("forecast intervals", "flag abnormal demand")),
    ),
}


def _metric(value: str) -> str:
    name = words(value)
    return "wape" if name == "weighted absolute percentage error" else name


def _window(value: str | None) -> str:
    return words(value).removeprefix("on ").removeprefix("the ").replace("last 8 ", "last eight ")


def _bound_summary(bound: ContractBound) -> str:
    return f"{bound.metric} {bound.comparator} {bound.threshold:g} {bound.unit} {bound.condition or ''}".strip()


def evaluate(version: Literal[1, 2], facts: ContractFactsV1) -> Evaluation:
    """Check local fixture concepts, typed bounds and deadlines without matching IDs."""
    labels = labelled_candidate(version)
    expected_facts = {row["key"]: row for row in labels["facts"]}
    result = Evaluation()
    actual_facts = [row for row in facts.facts if row.state == "stated"]
    expected_client = labels["identity"]["client_name"]["value"]
    client = facts.identity.client_name
    result.check("client", expected_client, client.value or ", ".join(client.alternatives) or None,
                 client.state == "stated" and words(client.value) == words(expected_client))

    for key, kinds, terms in (*_CONTENT, *_VERSION_CONTENT[version]):
        expected = expected_facts[key]["value"]
        kinds_rows = [row.value for row in actual_facts if row.kind in kinds]
        related = [value for value in kinds_rows if relates(value, expected)]
        values = " ".join(words(value) for value in related)
        observed = related or (kinds_rows if key == "objective" else [])
        result.check(key, expected, " / ".join(observed) or None,
                     all(f" {term} " in f" {values} " for term in terms))
    if version == 1:
        unexpected_scope = next((row.value for row in actual_facts if relates(row.value, ADDITIONAL_SCOPE)), None)
        result.check("extra_scope", "absent", unexpected_scope, unexpected_scope is None)

    assigned_timing = set()
    for time_label in labels["timeline"]:
        key = time_label["target"]
        target = expected_facts[key]
        targets = {row.id for row in actual_facts if row.kind == target["kind"] and relates(row.value, target["value"])}
        observations = [
            row for row in facts.timeline
            if row.state == "stated" and (row.target_id in targets or
                                         (row.target_id is None and relates(row.value, time_label["value"])))
        ]
        assigned_timing.update(row.id for row in observations)
        expected_date = time_label["absolute_date"]
        result.check(f"{key}_deadline", expected_date,
                     ", ".join(f"{row.relation} {row.resolved_date or 'unresolved'}" for row in observations) or None,
                     bool(observations) and all(row.relation == "due" and row.resolved_date is not None and
                                                row.resolved_date.isoformat() == expected_date for row in observations))

    stated_by_id = {row.id: row for row in actual_facts}
    for key in ("wape", "interval"):
        observations = [bound for bound in facts.bounds if _metric(bound.metric) == (
            "wape" if key == "wape" else "interval coverage"
        )]
        expected = next((label for label in labels["bounds"] if label["item"] == key), None)
        actual = " / ".join(map(_bound_summary, observations)) or None
        if expected is None:
            result.check(key, "absent", actual, not observations)
            continue
        check = f"{expected['comparator']} {expected['threshold']} percent {expected['condition'] or ''}".strip()
        metric_claim = expected_facts[key]["value"]
        result.check(key, check, actual, bool(observations) and all(
            row.comparator == expected["comparator"] and row.threshold == expected["threshold"] and
            words(row.unit) in ("%", "percent") and _window(row.condition) == _window(expected["condition"]) and
            row.item_id in stated_by_id and relates(stated_by_id[row.item_id].value, metric_claim)
            for row in observations
        ))

    commencement = [str(row.resolved_date or "unresolved") for row in facts.timeline
                    if row.relation == "start" and row.target_id is None]
    if facts.manager_inputs.commencement is not None:
        commencement.append(str(facts.manager_inputs.commencement))
    result.check("commencement", "absent", ", ".join(commencement) or None, not commencement)
    for name, blocked in facts.gates.model_dump().items():
        result.check(name, "False", str(blocked), not blocked)

    for name, label in labels["identity"].items():
        if name == "client_name":
            continue
        claim = getattr(facts.identity, name)
        if claim.state == "conflicting" or (claim.state == "stated" and
                                             words(claim.value) != words(label["value"])):
            result.unexpected(name, claim.value or claim.state)
    for row in facts.facts:
        if row.state not in ("stated", "conflicting"):
            continue
        kinds = {row.kind}
        if row.kind in {"constraints", "requirements"}:
            kinds.add("acceptance_criteria")
        if row.kind == "deliverables":
            kinds.add("scope_inclusions")
        if not any(label["kind"] in kinds and relates(row.value, label["value"])
                   for label in expected_facts.values()):
            result.unexpected(row.kind, row.value or row.state)
    for row in facts.timeline:
        if row.state in ("stated", "conflicting") and row.id not in assigned_timing:
            result.unexpected("timing", row.value or row.state)
    for bound in facts.bounds:
        if _metric(bound.metric) not in ("wape", "interval coverage"):
            result.unexpected("bound", _bound_summary(bound))
    for issue in facts.contradictions:
        result.unexpected("contradiction", issue.code)
    return result
