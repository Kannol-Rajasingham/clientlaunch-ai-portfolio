"""Rebuild manager-edited snapshots using the existing source and readiness validator."""

import re
from collections.abc import Iterable
from datetime import date, datetime, timezone
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import Field, ValidationError, field_validator, model_validator

from .clarification import quotes_value, recalculate_readiness
from .schemas import (
    MAX_QUOTES, AnalysisSuccess, CandidateBound, CandidateClaim, CandidateConflict, CandidateDependency,
    CandidateFact, CandidateGap, CandidateIdentity, CandidateSection, CandidateTime, ClaimText,
    ClarificationEvidence, ContractFact, ContractTime, ExtractionCandidateV1, FactKind, GapKind, GroundedClaim, IsoDate, ItemId,
    ManagerDateEvidence, ManagerInputsV1, Modality, ProjectIdentityV1, Quotation, SowEvidence, StrictModel, TrustedSourceV1, Unit,
)
from .validation import (
    AnalysisError, VerifiedQuotations, _OPTIONAL, _REQUIRED, _UNITS, _WORD_NUMBERS, check_source, normalized, validate_candidate,
)

IdentityField = Literal["project_name", "client_name", "provider_name", "contract_reference", "version_label"]


class SourceEdit(StrictModel):
    value: ClaimText
    quotation: Quotation


class FactEdit(SourceEdit):
    item_id: ItemId | None = None
    kind: FactKind
    modality: Modality = "unspecified"


class IdentityEdit(SourceEdit):
    field: IdentityField


class ManagerDates(StrictModel):
    commencement: IsoDate | None = None
    deadline: IsoDate | None = None

    @field_validator("commencement", "deadline")
    @classmethod
    def calendar_day(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Omit an unchanged date.")
        date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def require_date(self) -> "ManagerDates":
        if not self.model_fields_set:
            raise ValueError("Supply at least one date.")
        return self


class Correction(StrictModel):
    facts: Annotated[list[FactEdit], Field(max_length=8)] = Field(default_factory=list)
    identity: Annotated[list[IdentityEdit], Field(max_length=5)] = Field(default_factory=list)
    manager_dates: ManagerDates | None = None
    project_duration: Quotation | None = None

    @model_validator(mode="after")
    def check_edits(self) -> "Correction":
        fact_ids = [edit.item_id for edit in self.facts if edit.item_id is not None]
        fields = [edit.field for edit in self.identity]
        if not (self.facts or self.identity or self.manager_dates or self.project_duration):
            raise ValueError("Supply at least one correction.")
        if len(fact_ids) != len(set(fact_ids)) or len(fields) != len(set(fields)):
            raise ValueError("A field or item may be corrected once per request.")
        return self


class ReviewValidationError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _project_duration(quotation: Quotation) -> tuple[int, Unit]:
    words = "|".join(_WORD_NUMBERS)
    match = re.fullmatch(rf"(?:the )?project (?:duration is|lasts|will last) ([0-9]{{1,4}}|{words}) ([a-z ]+)\.?",
                         normalized(quotation.text))
    if match is not None:
        number, wording = match.groups()
        amount = int(number) if number.isascii() and number.isdecimal() else _WORD_NUMBERS.index(number) + 1
        for unit, pattern in _UNITS.items():
            if 1 <= amount <= 3660 and re.fullmatch(pattern, wording):
                return amount, unit
    raise ReviewValidationError("invalid_project_duration")


def _duration_id(keys: Iterable[str]) -> str:
    return f"T{max((int(key[1:]) for key in keys), default=0) + 1:03}"


def _candidate(snapshot: AnalysisSuccess, quotes: list[Quotation]) -> ExtractionCandidateV1:
    facts = snapshot.facts
    refs = {span.id: number for number, span in enumerate(
        (span for span in snapshot.evidence.spans if isinstance(span, SowEvidence)), 1,
    )}

    def quote_refs(ids: list[str]) -> list[int]:
        return [refs[id_] for id_ in ids]

    def claim(item: GroundedClaim) -> dict:
        return {**item.model_dump(include={"state", "value", "alternatives"}), "quotes": quote_refs(item.evidence_ids)}

    return ExtractionCandidateV1(
        identity=CandidateIdentity(**{name: CandidateClaim(**claim(getattr(facts.identity, name)))
                                      for name in ProjectIdentityV1.model_fields}),
        facts=[CandidateFact(**claim(item), key=item.id, kind=item.kind, modality=item.modality,
                             qualifier=item.qualifier, target=item.target_id) for item in facts.facts],
        timeline=[CandidateTime(
            **claim(item), key=item.id, kind=item.kind, relation=item.relation, target=item.target_id,
            absolute_date=item.absolute_date.isoformat() if item.absolute_date else None, amount=item.amount,
            unit=item.unit, anchor=item.anchor, direction=item.direction,
        ) for item in facts.timeline],
        sections=[CandidateSection(kind=item.kind, state=item.state, quotes=quote_refs(item.evidence_ids))
                  for item in facts.sections],
        bounds=[CandidateBound(item=item.item_id, quotes=quote_refs(item.evidence_ids),
                               **item.model_dump(exclude={"item_id", "evidence_ids"})) for item in facts.bounds],
        dependencies=[CandidateDependency(
            dependent=item.dependent_id, prerequisite=item.prerequisite_id, quotes=quote_refs(item.evidence_ids),
            **item.model_dump(include={"kind", "required", "phrase"}),
        ) for item in facts.dependencies],
        conflicts=[CandidateConflict(members=item.item_ids) for item in facts.contradictions
                   if item.code == "conflicting_statements"],
        gaps=[],
        quotations=quotes,
    )


def _rebuild(source: TrustedSourceV1, candidate: ExtractionCandidateV1) -> AnalysisSuccess:
    # model_copy and mutable lists do not run Pydantic's collection and aggregate constraints.
    candidate = ExtractionCandidateV1.model_validate(candidate.model_dump())
    return validate_candidate(source, candidate, preserve_item_ids=True)


def _restore_candidate(source: TrustedSourceV1, snapshot: AnalysisSuccess) -> ExtractionCandidateV1:
    sow_spans = [span for span in snapshot.evidence.spans if isinstance(span, SowEvidence)]
    candidate = _candidate(snapshot, [Quotation(page=span.page, text=span.quotation) for span in sow_spans])
    deterministic = _rebuild(source, candidate)
    gaps = {(item.code, tuple(item.item_ids), item.blocks) for item in deterministic.facts.missing_information}
    for item in snapshot.facts.missing_information:
        kind = item.code.removesuffix("_unresolved")
        if ((item.code, tuple(item.item_ids), item.blocks) not in gaps
                and kind in get_args(GapKind) and len(item.item_ids) <= 1):
            candidate.gaps.append(CandidateGap(kind=kind, item=next(iter(item.item_ids), None)))
    rebuilt = _rebuild(source, candidate)
    if (rebuilt.facts != snapshot.facts or rebuilt.evidence.spans != sow_spans
            or rebuilt.evidence.model_dump(exclude={"spans"}) != snapshot.evidence.model_dump(exclude={"spans"})):
        raise ReviewValidationError("invalid_snapshot")
    return candidate


def _quote(quotations: list[Quotation], edit: SourceEdit, old: CandidateClaim | None) -> int:
    if edit.value not in edit.quotation.text:
        raise ReviewValidationError("invalid_evidence")
    if old is not None and old.state != "missing" and (
        old.state != "stated" or not any(
            quote.page == edit.quotation.page and edit.value in quote.text
            and (quote.text in edit.quotation.text or edit.quotation.text in quote.text)
            for quote in (quotations[index - 1] for index in old.quotes)
        )
    ):
        raise ReviewValidationError("ambiguous_fact_edit")
    if edit.quotation not in quotations:
        quotations.append(edit.quotation)
    return quotations.index(edit.quotation) + 1


def _check_fact_edit(edit: FactEdit, old: CandidateFact | ContractFact | None) -> None:
    if old is None:
        return
    if old.modality == "required" and edit.modality != "required":
        raise ReviewValidationError("invalid_fact_edit")
    if old.value is not None and old.value not in edit.value:
        if old.kind not in {"objectives", "client_information"} or old.modality == "required":
            raise ReviewValidationError("unresolved_contract_issue")
        if edit.value not in old.value:
            raise ReviewValidationError("ambiguous_fact_edit")


def _apply_source_edits(candidate: ExtractionCandidateV1, edits: Correction) -> None:
    positions = {fact.key: index for index, fact in enumerate(candidate.facts)}
    for edit in edits.facts:
        position = positions.get(edit.item_id)
        if edit.item_id is not None and (position is None or candidate.facts[position].kind != edit.kind):
            raise ReviewValidationError("invalid_fact_edit")
        old = candidate.facts[position] if position is not None else None
        quote = _quote(candidate.quotations, edit, old)
        _check_fact_edit(edit, old)
        if old is None:
            prefix = {"deliverables": "D", "requirements": "R"}.get(edit.kind, "F")
            next_id = max((int(fact.key[1:]) for fact in candidate.facts if fact.key.startswith(prefix)), default=0) + 1
            key = f"{prefix}{next_id:03}"
        else:
            key = old.key
        quotes = list(dict.fromkeys([*old.quotes, quote])) if old else [quote]
        fact = CandidateFact(
            key=key, kind=edit.kind, state="stated", value=edit.value, quotes=quotes, alternatives=[],
            modality=edit.modality, qualifier=old.qualifier if old else None, target=old.target if old else None,
        )
        if position is None:
            candidate.facts.append(fact)
        else:
            # Preserve explicitly required scope and any unresolved dependency edges.
            candidate.facts[position] = fact
        section = next(section for section in candidate.sections if section.kind == edit.kind)
        if section.state in {"missing", "not_applicable"}:
            # A statement of absence cannot be silently overridden by an additional positive fact.
            if section.state == "not_applicable":
                raise ReviewValidationError("ambiguous_fact_edit")
            section.state = "stated"
    for edit in edits.identity:
        old = getattr(candidate.identity, edit.field)
        quote = _quote(candidate.quotations, edit, old)
        setattr(candidate.identity, edit.field, CandidateClaim(
            state="stated", value=edit.value, quotes=[quote], alternatives=[],
        ))
    if edits.project_duration is not None:
        section = next(item for item in candidate.sections if item.kind == "timeline")
        if section.state not in {"missing", "stated"} or any(
            item.kind == "duration" and item.target is None for item in candidate.timeline
        ):
            raise ReviewValidationError("invalid_project_duration")
        authority = edits.project_duration
        amount, unit = _project_duration(authority)
        quote = _quote(candidate.quotations, SourceEdit(value=authority.text, quotation=authority), None)
        candidate.timeline.append(CandidateTime(
            key=_duration_id(item.key for item in candidate.timeline), state="stated", value=authority.text, quotes=[quote], alternatives=[],
            kind="duration", relation="duration", target=None, absolute_date=None, amount=amount, unit=unit,
            anchor=None, direction=None,
        ))
        section.state = "stated"


def _manager_evidence(
    snapshot: AnalysisSuccess, source: TrustedSourceV1, original_inputs: ManagerInputsV1,
) -> dict[str, ManagerDateEvidence]:
    if snapshot.facts.manager_inputs.client_name != original_inputs.client_name:
        raise ReviewValidationError("invalid_snapshot")
    evidence = {}
    for span in snapshot.evidence.spans:
        if isinstance(span, SowEvidence):
            continue
        if (not isinstance(span, ManagerDateEvidence) or span.field in evidence
                or span.quotation != str(getattr(source.manager_inputs, span.field))
                or span.recorded_at.utcoffset() is None):
            raise ReviewValidationError("invalid_snapshot")
        evidence[span.field] = span
    for field in ("commencement", "deadline"):
        if getattr(source.manager_inputs, field) != getattr(original_inputs, field) and field not in evidence:
            raise ReviewValidationError("invalid_snapshot")
    ids = {span.id for span in snapshot.evidence.spans}
    if len(ids) != len(snapshot.evidence.spans):
        raise ReviewValidationError("invalid_snapshot")
    return evidence


def _has_clarification(snapshot: AnalysisSuccess) -> bool:
    return any(isinstance(span, ClarificationEvidence) for span in snapshot.evidence.spans)


def _verify_augmented_source(source: TrustedSourceV1, snapshot: AnalysisSuccess) -> None:
    check_source(source)
    evidence, inputs = snapshot.evidence, snapshot.facts.manager_inputs
    original = source.manager_inputs
    if ((evidence.sow_version_id, evidence.sha256, evidence.parser_version) !=
            (source.sow_version_id, source.parsed.sha256, source.parsed.parser_version)
            or inputs.client_name != original.client_name or len({span.id for span in evidence.spans}) != len(evidence.spans)):
        raise ReviewValidationError("invalid_snapshot")
    signed = [span for span in evidence.spans if isinstance(span, SowEvidence)]
    verified = VerifiedQuotations(source, [Quotation(page=span.page, text=span.quotation) for span in signed], collect_errors=False)
    for number, span in enumerate(signed, 1):
        if verified.by_index[number].model_copy(update={"id": span.id}) != span:
            raise ReviewValidationError("invalid_snapshot")
    for field in ("commencement", "deadline"):
        value = getattr(inputs, field)
        if value != getattr(original, field) and not any(
            (isinstance(span, ManagerDateEvidence) and span.field == field and span.quotation == str(value)) or
            (isinstance(span, ClarificationEvidence) and span.date_field == field and quotes_value(span.quotation, str(value)))
            for span in evidence.spans
        ):
            raise ReviewValidationError("invalid_snapshot")


def _append_signed_quote(source: TrustedSourceV1, history: list, edit: SourceEdit, old: GroundedClaim | None) -> str:
    signed = {span.id: span for span in history if isinstance(span, SowEvidence)}
    if old is not None and any(ref not in signed for ref in old.evidence_ids):
        raise ReviewValidationError("unresolved_contract_issue")
    quotations = [Quotation(page=span.page, text=span.quotation) for span in (
        (signed[ref] for ref in old.evidence_ids) if old else ()
    )]
    previous = CandidateClaim(state=old.state, value=old.value, alternatives=old.alternatives,
                              quotes=list(range(1, len(quotations) + 1))) if old else None
    _quote(quotations, edit, previous)
    span = VerifiedQuotations(source, [edit.quotation], collect_errors=False).spans[0]
    match = next((item for item in signed.values() if item.page == span.page and item.start == span.start
                  and item.end == span.end), None)
    if match is not None:
        return match.id
    identity = _next_evidence_id(history)
    history.append(span.model_copy(update={"id": identity}))
    return identity


def _next_evidence_id(history: list) -> str:
    if len(history) >= MAX_QUOTES:
        raise ReviewValidationError("output_limit")
    return f"E{max((int(span.id[1:]) for span in history), default=0) + 1:03}"


def _correct_augmented(source: TrustedSourceV1, snapshot: AnalysisSuccess, edits: Correction,
                       revision_id: UUID, actor: UUID) -> AnalysisSuccess:
    _verify_augmented_source(source, snapshot)
    result = snapshot.model_copy(deep=True)
    facts, history = result.facts, result.evidence.spans
    by_id = {item.id: index for index, item in enumerate(facts.facts)}
    for edit in edits.facts:
        index = by_id.get(edit.item_id)
        old = facts.facts[index] if index is not None else None
        if edit.item_id is not None and (old is None or old.kind != edit.kind):
            raise ReviewValidationError("invalid_fact_edit")
        _check_fact_edit(edit, old)
        modality = {"required": _REQUIRED, "optional": _OPTIONAL}.get(edit.modality)
        if modality is not None and not modality.search(edit.value):
            raise ReviewValidationError("invalid_evidence")
        reference = _append_signed_quote(source, history, edit, old)
        section = next(item for item in facts.sections if item.kind == edit.kind)
        if section.state == "not_applicable":
            raise ReviewValidationError("ambiguous_fact_edit")
        prefix = {"deliverables": "D", "requirements": "R"}.get(edit.kind, "F")
        number = max((int(item.id[1:]) for item in facts.facts if item.id.startswith(prefix)), default=0) + 1
        fact = ContractFact(id=old.id if old else f"{prefix}{number:03}", kind=edit.kind, state="stated",
                            value=edit.value, modality=edit.modality, qualifier=old.qualifier if old else None,
                            target_id=old.target_id if old else None, alternatives=[],
                            evidence_ids=list(dict.fromkeys([*(old.evidence_ids if old else []), reference])))
        if index is None:
            facts.facts.append(fact)
            section.item_ids.append(fact.id)
        else:
            facts.facts[index] = fact
        if section.state == "missing":
            section.state = "stated"
    for edit in edits.identity:
        previous = getattr(facts.identity, edit.field)
        reference = _append_signed_quote(source, history, edit, previous)
        setattr(facts.identity, edit.field, GroundedClaim(state="stated", value=edit.value, evidence_ids=[reference], alternatives=[]))
    if edits.project_duration is not None:
        section = next(item for item in facts.sections if item.kind == "timeline")
        if section.state not in {"missing", "stated"} or any(
            item.kind == "duration" and item.target_id is None for item in facts.timeline
        ):
            raise ReviewValidationError("invalid_project_duration")
        authority = edits.project_duration
        amount, unit = _project_duration(authority)
        reference = _append_signed_quote(source, history, SourceEdit(value=authority.text, quotation=authority), None)
        key = _duration_id(item.id for item in facts.timeline)
        facts.timeline.append(ContractTime(
            id=key, state="stated", value=authority.text, alternatives=[], evidence_ids=[reference],
            kind="duration", relation="duration", target_id=None, absolute_date=None, amount=amount, unit=unit,
            anchor=None, direction=None, resolved_date=None,
        ))
        section.item_ids.append(key)
        section.state = "stated"
    for field, day in (edits.manager_dates.model_dump(exclude_unset=True) if edits.manager_dates else {}).items():
        value = date.fromisoformat(day)
        if getattr(facts.manager_inputs, field) != value:
            setattr(facts.manager_inputs, field, value)
            history.append(ManagerDateEvidence(source="manager_input", id=_next_evidence_id(history), revision_id=revision_id, field=field,
                                               recorded_by=actor, recorded_at=datetime.now(timezone.utc), quotation=day))
    check_source(TrustedSourceV1(source.sow_version_id, source.parsed, facts.manager_inputs))
    recalculate_readiness(snapshot.facts, facts)
    edited_ids = {item.item_id for item in edits.facts if item.item_id is not None}
    for item in (*snapshot.facts.missing_information, *snapshot.facts.contradictions):
        if item.blocks and edited_ids.intersection(item.item_ids) and item not in (*facts.missing_information, *facts.contradictions):
            raise ReviewValidationError("unresolved_contract_issue")
    if result == snapshot:
        raise ReviewValidationError("no_contract_change")
    _verify_augmented_source(source, result)
    return AnalysisSuccess.model_validate_json(result.model_dump_json())


def validate_review_snapshot(source: TrustedSourceV1, snapshot: AnalysisSuccess) -> None:
    pinned_source = TrustedSourceV1(source.sow_version_id, source.parsed, snapshot.facts.manager_inputs)
    try:
        if _has_clarification(snapshot):
            _verify_augmented_source(source, snapshot)
            return
        _manager_evidence(snapshot, pinned_source, source.manager_inputs)
        _restore_candidate(pinned_source, snapshot)
    except (AnalysisError, ValidationError, KeyError):
        raise ReviewValidationError("invalid_snapshot") from None


def correct_snapshot(
    source: TrustedSourceV1, snapshot: AnalysisSuccess, edits: Correction, revision_id: UUID, actor: UUID,
) -> AnalysisSuccess:
    if _has_clarification(snapshot):
        try:
            return _correct_augmented(source, snapshot, edits, revision_id, actor)
        except (AnalysisError, ValidationError) as error:
            raise ReviewValidationError(error.code if isinstance(error, AnalysisError) else "invalid_candidate") from None
    pinned_source = TrustedSourceV1(source.sow_version_id, source.parsed, snapshot.facts.manager_inputs)
    try:
        attributed = _manager_evidence(snapshot, pinned_source, source.manager_inputs)
        candidate = _restore_candidate(pinned_source, snapshot)
    except (AnalysisError, ValidationError, KeyError):
        raise ReviewValidationError("invalid_snapshot") from None

    try:
        _apply_source_edits(candidate, edits)
        inputs = pinned_source.manager_inputs.model_dump()
        for field, day in (edits.manager_dates.model_dump(exclude_unset=True) if edits.manager_dates else {}).items():
            value = date.fromisoformat(day)
            if inputs[field] != value:
                inputs[field] = value
                attributed[field] = ManagerDateEvidence(
                    source="manager_input", id="E000", revision_id=revision_id, field=field,
                    recorded_by=actor, recorded_at=datetime.now(timezone.utc), quotation=day,
                )
        if inputs["commencement"] and inputs["deadline"] and inputs["commencement"] > inputs["deadline"]:
            raise ReviewValidationError("invalid_manager_inputs")
        updated = TrustedSourceV1(source.sow_version_id, source.parsed, ManagerInputsV1(**inputs))
        result = _rebuild(updated, candidate)
        edited_ids = {edit.item_id for edit in edits.facts if edit.item_id is not None}
        remaining_issues = (*result.facts.missing_information, *result.facts.contradictions)
        for issue in (*snapshot.facts.missing_information, *snapshot.facts.contradictions):
            # Narrowing a quoted fact cannot resolve a known blocking condition on that obligation.
            if issue.blocks is not None and edited_ids.intersection(issue.item_ids) and issue not in remaining_issues:
                raise ReviewValidationError("unresolved_contract_issue")
        if len(result.evidence.spans) + len(attributed) > MAX_QUOTES:
            raise ReviewValidationError("output_limit")
        for field in sorted(attributed):
            id_ = f"E{len(result.evidence.spans) + 1:03}"
            result.evidence.spans.append(attributed[field].model_copy(update={"id": id_}))
        if result == snapshot:
            raise ReviewValidationError("no_contract_change")
        return AnalysisSuccess.model_validate_json(result.model_dump_json())
    except AnalysisError as error:
        raise ReviewValidationError(error.code) from None
    except ValidationError:
        raise ReviewValidationError("invalid_candidate") from None
