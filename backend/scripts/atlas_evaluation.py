"""Independent hand labels for the synthetic Atlas verification fixture."""

from dataclasses import dataclass
from datetime import date

from app.contract_analysis.schemas import ContractFactsV1
from backend.scripts.contract_analysis_evaluation import Evaluation, words

CLIENT = "Atlas Logistics"
CLIENT_CODE = "CLT-004"
COMMENCEMENT = date(2027, 4, 5)


@dataclass(frozen=True)
class FactLabel:
    key: str
    kind: str
    terms: tuple[str, ...]
    due: date | None = None


FACTS = (
    FactLabel("objective", "objectives", ("forecast", "weekly outbound pallet demand", "dock staffing")),
    FactLabel("scope", "scope_inclusions", ("dispatch history", "forecast", "dashboard")),
    FactLabel("client_input", "client_responsibilities", ("atlas supplies", "dispatch records")),
    FactLabel("exclusions", "scope_exclusions", ("route optimization", "live data feeds")),
    FactLabel("quality", "deliverables", ("dispatch data quality report",), date(2027, 4, 16)),
    FactLabel("forecast", "deliverables", ("weekly pallet demand forecast", "evaluation report"), date(2027, 4, 30)),
    FactLabel("handover", "deliverables", ("dock staffing dashboard", "handover notes"), date(2027, 5, 14)),
)
FACT_ADDITIONS = {
    "objective": "The objective is to forecast weekly outbound pallet demand to plan dock staffing.",
    "scope": "Nexora will use de-identified dispatch history to build a forecast and dashboard.",
}
BOUNDS = (
    ("wape", {"weighted absolute percentage error", "wape"}, "le", 15),
    ("interval_coverage", {"interval coverage"}, "ge", 80),
)


def _has_terms(value: str | None, terms: tuple[str, ...]) -> bool:
    return all(f" {term} " in f" {words(value)} " for term in terms)


def evaluate_atlas(facts: ContractFactsV1, *, corrected: bool = False) -> Evaluation:
    result = Evaluation()
    for field, expected in (("client_name", CLIENT), ("provider_name", "Nexora Technologies")):
        claim = getattr(facts.identity, field)
        result.check(field, expected, claim.value, claim.state == "stated" and words(claim.value) == words(expected))
    for label in FACTS:
        matches = [item for item in facts.facts if item.kind == label.kind and item.state == "stated"
                   and _has_terms(item.value, label.terms)]
        result.check(label.key, " / ".join(label.terms), matches[0].value if matches else None, bool(matches))
        if label.due is not None:
            ids = {item.id for item in matches}
            timing = [row for row in facts.timeline if row.target_id in ids or
                      (row.target_id is None and _has_terms(row.value, label.terms))]
            result.check(f"{label.key}_due", str(label.due),
                         ", ".join(str(row.resolved_date) for row in timing) or None,
                         bool(timing) and all(row.relation == "due" and row.resolved_date == label.due for row in timing))
    durations = [row for row in facts.timeline if row.kind == "duration" and row.target_id is None]
    result.check("duration", "6 weeks", str([(row.amount, row.unit) for row in durations]) if durations else None,
                 bool(durations) and all((row.amount, row.unit) == (6, "weeks") for row in durations))
    acceptance = {row.id for row in facts.facts if row.kind == "acceptance_criteria" and row.state == "stated"}
    for name, metrics, comparator, amount in BOUNDS:
        rows = [row for row in facts.bounds if words(row.metric) in metrics]
        result.check(name, f"{comparator} {amount} percent", str([row.threshold for row in rows]) if rows else None,
                     bool(rows) and all(
                         row.item_id in acceptance and (row.comparator, row.threshold) == (comparator, amount)
                         and words(row.unit) in ("%", "percent") and row.condition is None for row in rows
                     ))
    for row in facts.bounds:
        if not any(words(row.metric) in metrics for _, metrics, _, _ in BOUNDS):
            result.unexpected("bound", row.metric)
    start = facts.manager_inputs.commencement
    expected_start = COMMENCEMENT if corrected else None
    contract_starts = [row for row in facts.timeline if row.relation == "start" and row.target_id is None]
    result.check("commencement", str(expected_start), str(start) if start else None,
                 start == expected_start and not contract_starts)
    for field, blocked in (("planning_blocked", False), ("scheduling_blocked", not corrected),
                           ("approval_blocked", not corrected)):
        actual = getattr(facts.gates, field)
        result.check(field, str(blocked), str(actual), actual == blocked)
    return result


def evaluation_summary(result: Evaluation) -> dict:
    return {"matched": result.matched, "expected": result.expected,
            "missing": [item.field for item in result.missing],
            "incorrect": [item.field for item in result.incorrect], "unexpected_count": result.unexpected_count}
