"""Bounded local diagnostics for rejected contract extraction responses."""

from dataclasses import dataclass
from typing import get_args

from pydantic import ValidationError
from pydantic_core import ErrorType

from . import schemas

MAX_VALIDATION_DETAILS = 8
_MAX_PREVIEW = 96
_UNAVAILABLE = object()
_MODELS = {model.__name__: model for model in vars(schemas).values()
           if isinstance(model, type) and issubclass(model, schemas.StrictModel)}
_FIELDS = {name for model in _MODELS.values() for name in model.model_fields} | {
    "records", "span", "support",
}
_LABELS = {value for kind in (schemas.State, schemas.FactKind, schemas.SectionKind, schemas.Relation,
                             schemas.TemporalKind, schemas.Unit, schemas.Modality, schemas.GapKind)
           for value in get_args(kind)}
_CUSTOM_TYPES = {
    "claim_state", "missing_claim_evidence", "duplicate_alternatives", "timing_shape",
    "aggregate_records", "duplicate_evidence_references", "span_length",
}
_PYDANTIC_TYPES = _CUSTOM_TYPES | set(get_args(ErrorType))
_EXPECTED = {
    "candidate.claim_state": "Use the value, evidence and alternatives required by the claim state.",
    "candidate.missing_claim_evidence": "Provide at least one quotation reference for this claim state.",
    "candidate.aggregate_records": f"Limit the combined records to {schemas.MAX_CANDIDATE_RECORDS}.",
    "candidate.timing_shape": "Provide only the date, amount, unit and anchor fields required by the timing kind.",
    "candidate.too_long": "Keep this collection within its local schema limit.",
    "candidate.missing": "Include the required field.",
    "quotation.not_found": "Use an exact substring from the cited physical page.",
    "quotation.ambiguous": "Use a longer exact substring that occurs once on the cited physical page.",
    "evidence.unsupported_claim": "Use a nonblank claim value present in at least one cited quotation.",
    "evidence.imprecise_identity": "Select the exact supplied identity subspan.",
    "references.unknown_quote": "Use a one-based reference to an existing quotation.",
    "references.unknown_source_span": "Select only an ID supplied in the source span catalog.",
    "candidate.span_selection_shape": f"Provide a list containing at most {schemas.MAX_QUOTES} source span IDs.",
}

Location = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class ValidationProblem:
    rule: str
    location: Location = ()
    pydantic_type: str | None = None
    evidence_reference: int | None = None
    page: int | None = None
    model: str | None = None


def _at(payload: object, location: Location) -> object:
    value = payload
    for part in location:
        if isinstance(part, str) and isinstance(value, dict):
            value = value.get(part, _UNAVAILABLE)
        elif isinstance(part, int) and isinstance(value, list) and 0 <= part < len(value):
            value = value[part]
        else:
            return _UNAVAILABLE
    return value


class ValidationDiagnostics:
    """Collect safe metadata and optional previews from already verified synthetic pages."""

    def __init__(self, synthetic_pages: dict[int, str] | None = None) -> None:
        self.details: list[dict] = []
        self.truncated = False
        self._synthetic_pages = synthetic_pages

    def add(self, problem: ValidationProblem, payload: object = _UNAVAILABLE) -> None:
        if len(self.details) >= MAX_VALIDATION_DETAILS:
            self.truncated = True
            return
        location = problem.location
        value = _at(payload, location)
        index = next((part for part in location if isinstance(part, int)), None)
        reference = problem.evidence_reference
        if location[:1] == ("quotations",) and index is not None:
            reference = index + 1
        elif len(location) >= 2 and location[-2] == "quotes" and type(value) is int:
            reference = value
        elif reference is None and location:
            if location[0] == "identity":
                record = _at(payload, location[:2])
            else:
                record = _at(payload, location[:2]) if index is not None else None
            references = record.get("quotes") if isinstance(record, dict) else None
            if isinstance(references, list) and references and type(references[0]) is int:
                reference = references[0]
        reference = reference if reference is not None and 1 <= reference <= schemas.MAX_QUOTES else None
        quotation = _at(payload, ("quotations", reference - 1)) if reference is not None else None
        page = problem.page
        if page is None and isinstance(quotation, dict):
            page = quotation.get("page")
        page = page if type(page) is int and 1 <= page <= schemas.MAX_PAGES else None
        detail = {
            "subsystem": problem.rule.split(".", 1)[0], "rule": problem.rule, "location": location,
            "item_index": index, "pydantic_type": problem.pydantic_type, "model": problem.model,
            "evidence_reference": reference, "page": page,
        }
        if self._synthetic_pages is not None:
            if isinstance(value, dict) and "state" in value:
                value = {name: self._preview(value.get(name)) for name in ("state", "value")}
            else:
                value = self._preview(value)
            detail["inspection"] = {
                "candidate_value": value,
                "expected": _EXPECTED.get(problem.rule, problem.rule.replace("_", " ")),
                "source_excerpt": self._excerpt(page, quotation),
            }
        self.details.append(detail)

    def pydantic(self, subsystem: str, error: ValidationError, payload: object = _UNAVAILABLE) -> None:
        model = error.title if error.title in _MODELS or error.title == "ProviderCandidate" else None
        for row in error.errors(include_url=False, include_input=False, include_context=False):
            kind = row["type"] if row["type"] in _PYDANTIC_TYPES else "other"
            location = tuple(part if isinstance(part, int) or part in _FIELDS else "<field>" for part in row["loc"])
            self.add(ValidationProblem(f"{subsystem}.{kind}", location, pydantic_type=kind, model=model), payload)
            if self.truncated:
                break

    def _preview(self, value: object) -> object:
        if type(value) is str:
            if value and (value in _LABELS or any(value in text for text in self._synthetic_pages.values())):
                return value[:_MAX_PREVIEW]
            return "<unverified text>"
        if value is None or type(value) is bool:
            return value
        if isinstance(value, (dict, list)):
            return {"type": "object" if isinstance(value, dict) else "array", "length": len(value)}
        return "<numeric value>" if type(value) in (int, float) else "<unavailable>"

    def _excerpt(self, page: int | None, quotation: object) -> str | None:
        if page is not None and isinstance(quotation, dict):
            text = quotation.get("text")
            if type(text) is str and text and text in self._synthetic_pages.get(page, ""):
                return text[:_MAX_PREVIEW]
        return None
