"""Provider and server representations of a version-one contract extraction."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from app.pdf_parser import MAX_PAGES, ParsedPdf

MAX_QUOTES = 100
MAX_QUOTE_LENGTH = 600
MAX_QUOTED_CHARACTERS = 20_000
MAX_ITEMS = 60
MAX_TIMES = 30
MAX_LINKS = 40
MAX_CANDIDATE_RECORDS = 160

State = Literal["stated", "missing", "not_applicable", "conflicting"]
FactKind = Literal[
    "client_information", "client_responsibilities", "objectives", "scope_inclusions", "scope_exclusions",
    "deliverables", "requirements", "acceptance_criteria", "constraints", "explicit_skills",
]
SectionKind = Literal[
    "client_information", "client_responsibilities", "objectives", "scope_inclusions", "scope_exclusions",
    "deliverables", "requirements", "acceptance_criteria", "constraints", "explicit_skills", "timeline",
]
TemporalKind = Literal["absolute", "relative", "duration", "unresolved"]
Relation = Literal["start", "finish", "due", "duration", "other"]
Unit = Literal["calendar_days", "working_days", "days", "weeks", "months"]
Modality = Literal["required", "optional", "unspecified"]
Gate = Literal["planning", "scheduling", "approval"]
GapKind = Literal[
    "scope_prerequisite", "timing_dependency", "acceptance", "budget", "assignment", "technology",
    "numerical_interpretation",
]
ClaimText = Annotated[str, StringConstraints(min_length=1, max_length=MAX_QUOTE_LENGTH)]
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=120)]
LocalKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")]
QuoteRefs = Annotated[list[Annotated[int, Field(ge=1, le=MAX_QUOTES)]], Field(max_length=4)]
EvidenceId = Annotated[str, StringConstraints(pattern=r"^E[0-9]{3}$")]
ItemId = Annotated[str, StringConstraints(pattern=r"^[RDFT][0-9]{3}$")]
IsoDate = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


def _require_confirmation(value: object) -> Literal[True]:
    if value is not True:
        raise ValueError("Explicit boolean confirmation is required.")
    return True


ExplicitConfirmation = Annotated[Literal[True], BeforeValidator(_require_confirmation)]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


def _check_claim(state: State, value: str | None, references: list, alternatives: list[str]) -> None:
    if state == "stated":
        valid = value is not None and bool(value.strip()) and bool(references) and not alternatives
    elif state == "missing":
        valid = value is None and not references and not alternatives
    elif state == "not_applicable":
        valid = value is None and bool(references) and not alternatives
    else:
        valid = value is None and bool(references) and len(set(alternatives)) >= 2
    if not valid:
        code = "missing_claim_evidence" if state != "missing" and not references else "claim_state"
        raise PydanticCustomError(code, "Invalid claim state.")
    if len(alternatives) != len(set(alternatives)):
        raise PydanticCustomError("duplicate_alternatives", "Invalid claim state.")


class CandidateClaim(StrictModel):
    state: State
    value: ClaimText | None
    quotes: QuoteRefs
    alternatives: Annotated[list[ClaimText], Field(max_length=4)]

    @model_validator(mode="after")
    def check_shape(self) -> "CandidateClaim":
        _check_claim(self.state, self.value, self.quotes, self.alternatives)
        return self


class CandidateIdentity(StrictModel):
    project_name: CandidateClaim
    client_name: CandidateClaim
    provider_name: CandidateClaim
    contract_reference: CandidateClaim
    version_label: CandidateClaim


class Quotation(StrictModel):
    page: Annotated[int, Field(ge=1, le=MAX_PAGES)]
    text: ClaimText


class CandidateSection(StrictModel):
    kind: SectionKind
    state: State
    quotes: QuoteRefs


class CandidateFact(CandidateClaim):
    key: LocalKey
    kind: FactKind
    modality: Modality
    qualifier: ClaimText | None
    target: LocalKey | None


class CandidateTime(CandidateClaim):
    key: LocalKey
    kind: TemporalKind | None
    relation: Relation | None
    target: LocalKey | None
    absolute_date: IsoDate | None
    amount: Annotated[int, Field(ge=1, le=3660)] | None
    unit: Unit | None
    anchor: LocalKey | None
    direction: Literal["after", "before"] | None

    @model_validator(mode="after")
    def check_timing_shape(self) -> "CandidateTime":
        if self.state != "stated":
            valid = all(value is None for value in (
                self.kind, self.relation, self.target, self.absolute_date, self.amount,
                self.unit, self.anchor, self.direction,
            ))
        elif self.kind == "absolute":
            valid = (self.relation in ("start", "finish", "due") and self.absolute_date is not None and
                     self.amount is None and self.unit is None and self.anchor is None and self.direction is None)
        elif self.kind == "relative":
            valid = (self.relation in ("start", "finish", "due", "other") and self.absolute_date is None and
                     self.amount is not None and self.unit is not None and self.anchor is not None and
                     self.direction is not None)
        elif self.kind == "duration":
            valid = (self.relation == "duration" and self.absolute_date is None and self.amount is not None and
                     self.unit is not None and self.anchor is None and self.direction is None)
        else:
            valid = (self.kind == "unresolved" and self.relation is not None and
                     self.absolute_date is None and self.amount is None and self.unit is None and
                     self.anchor is None and self.direction is None)
        if not valid:
            raise PydanticCustomError("timing_shape", "Invalid timing expression.")
        return self


class CandidateBound(StrictModel):
    item: LocalKey
    metric: ShortText
    comparator: Literal["lt", "le", "eq", "ge", "gt"]
    threshold: Annotated[float, Field(ge=-1_000_000_000, le=1_000_000_000, allow_inf_nan=False)]
    unit: ShortText
    condition: ClaimText | None
    quotes: QuoteRefs


class CandidateDependency(StrictModel):
    dependent: LocalKey
    prerequisite: LocalKey | None
    kind: Literal["scope", "timing"]
    required: bool
    phrase: ClaimText
    quotes: QuoteRefs


class CandidateGap(StrictModel):
    kind: GapKind
    item: LocalKey | None


class CandidateConflict(StrictModel):
    members: Annotated[list[LocalKey], Field(min_length=2, max_length=4)]


class ExtractionCandidateV1(StrictModel):
    identity: CandidateIdentity
    sections: Annotated[list[CandidateSection], Field(min_length=11, max_length=11)]
    facts: Annotated[list[CandidateFact], Field(max_length=MAX_ITEMS)]
    timeline: Annotated[list[CandidateTime], Field(max_length=MAX_TIMES)]
    bounds: Annotated[list[CandidateBound], Field(max_length=24)]
    dependencies: Annotated[list[CandidateDependency], Field(max_length=MAX_LINKS)]
    gaps: Annotated[list[CandidateGap], Field(max_length=24)]
    conflicts: Annotated[list[CandidateConflict], Field(max_length=16)]
    quotations: Annotated[list[Quotation], Field(max_length=MAX_QUOTES)]

    @model_validator(mode="after")
    def check_aggregate_records(self) -> "ExtractionCandidateV1":
        groups = (self.facts, self.timeline, self.bounds, self.dependencies, self.gaps, self.conflicts)
        if sum(map(len, groups)) > MAX_CANDIDATE_RECORDS:
            raise PydanticCustomError("aggregate_records", "Too many candidate records.")
        return self


class ManagerInputsV1(StrictModel):
    client_name: ShortText | None = None
    commencement: date | None = None
    deadline: date | None = None


@dataclass(frozen=True, slots=True)
class TrustedSourceV1:
    sow_version_id: UUID
    parsed: ParsedPdf = field(repr=False)
    manager_inputs: ManagerInputsV1 = field(default_factory=ManagerInputsV1, repr=False)


class GroundedClaim(StrictModel):
    state: State
    value: ClaimText | None
    evidence_ids: Annotated[list[EvidenceId], Field(max_length=4)]
    alternatives: Annotated[list[ClaimText], Field(max_length=4)]

    @model_validator(mode="after")
    def check_shape(self) -> "GroundedClaim":
        _check_claim(self.state, self.value, self.evidence_ids, self.alternatives)
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise PydanticCustomError("duplicate_evidence_references", "Duplicate evidence references.")
        return self


class ProjectIdentityV1(StrictModel):
    project_name: GroundedClaim
    client_name: GroundedClaim
    provider_name: GroundedClaim
    contract_reference: GroundedClaim
    version_label: GroundedClaim


class ContractSection(StrictModel):
    kind: SectionKind
    state: State
    item_ids: Annotated[list[ItemId], Field(max_length=MAX_ITEMS)]
    evidence_ids: Annotated[list[EvidenceId], Field(max_length=4)]


class ContractFact(GroundedClaim):
    id: ItemId
    kind: FactKind
    modality: Modality
    qualifier: ClaimText | None
    target_id: ItemId | None


class ContractTime(GroundedClaim):
    id: ItemId
    kind: TemporalKind | None
    relation: Relation | None
    target_id: ItemId | None
    absolute_date: date | None
    amount: Annotated[int, Field(ge=1, le=3660)] | None
    unit: Unit | None
    anchor: Literal["commencement"] | ItemId | None
    direction: Literal["after", "before"] | None
    resolved_date: date | None


class ContractBound(StrictModel):
    item_id: ItemId
    metric: ShortText
    comparator: Literal["lt", "le", "eq", "ge", "gt"]
    threshold: Annotated[float, Field(ge=-1_000_000_000, le=1_000_000_000, allow_inf_nan=False)]
    unit: ShortText
    condition: ClaimText | None
    evidence_ids: Annotated[list[EvidenceId], Field(min_length=1, max_length=4)]


class ContractDependency(StrictModel):
    dependent_id: ItemId
    prerequisite_id: ItemId | None
    kind: Literal["scope", "timing"]
    required: bool
    phrase: ClaimText
    evidence_ids: Annotated[list[EvidenceId], Field(min_length=1, max_length=4)]


class InformationIssue(StrictModel):
    code: ShortText
    blocks: Gate | None
    item_ids: Annotated[list[ItemId], Field(max_length=MAX_ITEMS + MAX_TIMES)]


class GateResults(StrictModel):
    planning_blocked: bool
    scheduling_blocked: bool
    approval_blocked: bool


class ContractFactsV1(StrictModel):
    schema_version: Literal[1] = 1
    manager_inputs: ManagerInputsV1
    identity: ProjectIdentityV1
    sections: Annotated[list[ContractSection], Field(min_length=11, max_length=11)]
    facts: Annotated[list[ContractFact], Field(max_length=MAX_ITEMS)]
    timeline: Annotated[list[ContractTime], Field(max_length=MAX_TIMES)]
    bounds: Annotated[list[ContractBound], Field(max_length=24)]
    dependencies: Annotated[list[ContractDependency], Field(max_length=MAX_LINKS)]
    missing_information: Annotated[list[InformationIssue], Field(max_length=160)]
    contradictions: Annotated[list[InformationIssue], Field(max_length=160)]
    gates: GateResults


class SowEvidence(StrictModel):
    source: Literal["sow"] = "sow"
    id: EvidenceId
    page: Annotated[int, Field(ge=1, le=MAX_PAGES)]
    quotation: ClaimText
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def check_span(self) -> "SowEvidence":
        if self.end - self.start != len(self.quotation):
            raise PydanticCustomError("span_length", "Evidence offsets do not match quotation length.")
        return self


class ClarificationEvidence(StrictModel):
    """Server-owned provenance for a manager-recorded answer."""

    source: Literal["manager_input", "recorded_client_reply"]
    id: EvidenceId
    clarification_id: UUID
    recorded_by: UUID
    recorded_at: datetime
    quotation: ClaimText
    date_field: Literal["commencement", "deadline"] | None = Field(default=None, exclude_if=lambda value: value is None)


class ManagerDateEvidence(StrictModel):
    source: Literal["manager_input"]
    id: EvidenceId
    revision_id: UUID
    field: Literal["commencement", "deadline"]
    recorded_by: UUID
    recorded_at: datetime
    quotation: IsoDate


class ContractEvidenceV1(StrictModel):
    schema_version: Literal[1] = 1
    sow_version_id: UUID
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    parser: Literal["pypdf"]
    parser_version: ShortText
    spans: Annotated[list[SowEvidence | ClarificationEvidence | ManagerDateEvidence], Field(max_length=MAX_QUOTES)]


FailureCode = Literal[
    "invalid_source", "input_limit", "output_limit", "model_configuration", "model_timeout", "model_unavailable",
    "model_refused", "model_incomplete", "invalid_candidate", "invalid_evidence", "invalid_references",
]


class AnalysisSuccess(StrictModel):
    status: Literal["validated"] = "validated"
    facts: ContractFactsV1
    evidence: ContractEvidenceV1


class AnalysisFailure(StrictModel):
    status: Literal["failed"] = "failed"
    code: FailureCode


AnalysisOutcome = AnalysisSuccess | AnalysisFailure
