"""Verify candidate facts against the exact supplied page text."""

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from graphlib import CycleError, TopologicalSorter
from typing import get_args
from uuid import UUID

from app.pdf_parser import MAX_INPUT_BYTES, MAX_PAGE_CHARACTERS, MAX_PAGES, MAX_TOTAL_CHARACTERS, PARSER_VERSION

from .schemas import (
    MAX_QUOTED_CHARACTERS,
    AnalysisSuccess,
    CandidateClaim,
    CandidateFact,
    CandidateTime,
    ContractBound,
    ContractDependency,
    ContractEvidenceV1,
    ContractFact,
    ContractFactsV1,
    ContractSection,
    ContractTime,
    ExtractionCandidateV1,
    FailureCode,
    Gate,
    GateResults,
    GroundedClaim,
    InformationIssue,
    ItemId,
    ManagerInputsV1,
    ProjectIdentityV1,
    Quotation,
    SectionKind,
    SowEvidence,
    TrustedSourceV1,
)
from .validation_diagnostics import MAX_VALIDATION_DETAILS, Location, ValidationProblem

_ABSENCE = re.compile(r"\b(not applicable|does not apply|none|no|not required|not included)\b", re.I)
_REQUIRED = re.compile(r"\b(must|shall|required|requires|will|due|provides?|depends on|signs off)\b", re.I)
_OPTIONAL = re.compile(r"\b(may|optional|if desired|if needed)\b", re.I)
_DATE = re.compile(r"(?<!\d)[0-9]{4}-[0-9]{2}-[0-9]{2}(?!\d)")
_MONTHS = ("January", "February", "March", "April", "May", "June",
           "July", "August", "September", "October", "November", "December")
_NAMED_DATE = re.compile(r"\b(" + "|".join(_MONTHS) + r") ([0-9]{1,2}), ([0-9]{4})\b", re.I)
_UNRESOLVED = re.compile(r"\b(TBD|pending|(?:to|must|shall) be (?:agreed|confirmed|determined|specified))\b", re.I)
_BUDGET = re.compile(r"\b(budget|costs?|prices?|pricing|fees?|charges?|currency)\b", re.I)
_WORD_NUMBERS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve")
_PERCENT_UNITS = {"percent", "%"}
_UNITS = {
    "calendar_days": r"calendar days?",
    "working_days": r"(?:working|business) days?",
    "days": r"days?",
    "weeks": r"weeks?",
    "months": r"months?",
}
_COMPARATORS = {
    "lt": r"less than|below|<",
    "le": r"at most|no more than|less than or equal to|<=|≤",
    "eq": r"exactly|equal to|=",
    "ge": r"at least|no less than|greater than or equal to|>=|≥",
    "gt": r"greater than|more than|above|>",
}
_SCOPE = {"scope_inclusions", "scope_exclusions", "deliverables", "requirements", "objectives"}


class AnalysisError(ValueError):
    def __init__(self, code: FailureCode, *problems: ValidationProblem) -> None:
        self.code = code
        self.problems = problems
        super().__init__(code)


def require(
    condition: bool, code: FailureCode, rule: str, location: Location = (), *,
    references: list[int] | None = None, page: int | None = None,
) -> None:
    if not condition:
        reference = references[0] if references else None
        raise AnalysisError(code, ValidationProblem(rule, location, evidence_reference=reference, page=page))


def check_source(source: TrustedSourceV1) -> None:
    parsed = source.parsed
    require(isinstance(source.sow_version_id, UUID) and bool(source.sow_version_id.int) and
            parsed.parser == "pypdf" and parsed.parser_version == PARSER_VERSION and
            re.fullmatch(r"[0-9a-f]{64}", parsed.sha256) is not None, "invalid_source", "source.invalid_metadata")
    require(0 < parsed.byte_length <= MAX_INPUT_BYTES and 0 < parsed.page_count <= MAX_PAGES and
            0 < parsed.character_count <= MAX_TOTAL_CHARACTERS, "input_limit", "source.size_limit")
    require(len(parsed.pages) == parsed.page_count and all(
        page.page_number == number and isinstance(page.text, str) and page.text.strip() and "\r" not in page.text
        for number, page in enumerate(parsed.pages, 1)
    ), "invalid_source", "source.invalid_pages")
    require(all(len(page.text) <= MAX_PAGE_CHARACTERS for page in parsed.pages) and
            sum(len(page.text) for page in parsed.pages) <= MAX_TOTAL_CHARACTERS, "input_limit", "source.text_limit")
    require(sum(len(page.text) for page in parsed.pages) == parsed.character_count,
            "invalid_source", "source.character_count")
    manager = source.manager_inputs
    require(manager.client_name is None or bool(manager.client_name.strip()), "invalid_source", "source.blank_client")
    require(manager.commencement is None or manager.deadline is None or manager.commencement <= manager.deadline,
            "invalid_source", "source.invalid_manager_dates")


class VerifiedQuotations:
    def __init__(self, source: TrustedSourceV1, quotations: list[Quotation], *, collect_errors: bool) -> None:
        pages = {page.page_number: page.text for page in source.parsed.pages}
        require(sum(len(quote.text) for quote in quotations) <= MAX_QUOTED_CHARACTERS,
                "output_limit", "quotation.total_characters", ("quotations",))
        locations = []
        seen = set()
        problems = []
        for index, quote in enumerate(quotations):
            page = pages.get(quote.page)
            try:
                require(page is not None, "invalid_evidence", "quotation.unknown_page",
                        ("quotations", index, "page"), page=quote.page)
                path = ("quotations", index, "text")
                require(bool(quote.text.strip()), "invalid_evidence", "quotation.blank", path, page=quote.page)
                start = page.find(quote.text)
                require(start >= 0, "invalid_evidence", "quotation.not_found", path, page=quote.page)
                require(page.find(quote.text, start + 1) == -1, "invalid_evidence", "quotation.ambiguous",
                        path, page=quote.page)
                location = (quote.page, start, start + len(quote.text), quote.text)
                require(location not in seen, "invalid_evidence", "quotation.duplicate", path, page=quote.page)
            except AnalysisError as error:
                if not collect_errors:
                    raise
                problems.extend(error.problems)
                if len(problems) > MAX_VALIDATION_DETAILS:
                    break
            else:
                seen.add(location)
                locations.append(location)
        if problems:
            raise AnalysisError("invalid_evidence", *problems)
        self.spans = [SowEvidence(id=f"E{index:03}", page=page, quotation=text, start=start, end=end)
                      for index, (page, start, end, text) in enumerate(sorted(locations), 1)]
        by_location = {(span.page, span.start, span.end, span.quotation): span for span in self.spans}
        self.by_index = {index: by_location[location] for index, location in enumerate(locations, 1)}

    def get(self, indices: list[int], path: Location) -> list[SowEvidence]:
        require(len(indices) == len(set(indices)), "invalid_references", "references.duplicate_quote", path)
        for position, index in enumerate(indices):
            require(index in self.by_index, "invalid_references", "references.unknown_quote", (*path, position),
                    references=[index])
        return sorted((self.by_index[index] for index in indices), key=lambda span: span.id)

    def claim(self, claim: CandidateClaim, path: Location) -> GroundedClaim:
        spans = self.get(claim.quotes, (*path, "quotes"))
        values = claim.alternatives if claim.value is None else [claim.value]
        for index, value in enumerate(values):
            location = (*path, "alternatives", index) if claim.value is None else (*path, "value")
            require(bool(value.strip()) and any(value in span.quotation for span in spans),
                    "invalid_evidence", "evidence.unsupported_claim", location, references=claim.quotes)
        if claim.state == "not_applicable":
            require(any(_ABSENCE.search(span.quotation) for span in spans), "invalid_evidence",
                    "evidence.absence_not_stated", (*path, "state"), references=claim.quotes)
        return GroundedClaim(state=claim.state, value=claim.value, alternatives=sorted(claim.alternatives),
                             evidence_ids=[span.id for span in spans])


def ordered_keys(
    facts: list[CandidateFact], timeline: list[CandidateTime], claims: dict[str, GroundedClaim],
) -> dict[str, str]:
    def order(item: CandidateFact | CandidateTime) -> tuple:
        claim = claims[item.key]
        return (item.kind or "", tuple(claim.evidence_ids), claim.state, claim.value or "", tuple(claim.alternatives))

    ids = {}
    counters: dict[str, int] = defaultdict(int)
    for field, items in (("facts", facts), ("timeline", timeline)):
        require(len({order(item) for item in items}) == len(items),
                "invalid_references", "references.duplicate_record", (field,))
        for item in sorted(items, key=order):
            if isinstance(item, CandidateTime):
                prefix = "T"
            else:
                prefix = {"deliverables": "D", "requirements": "R"}.get(item.kind, "F")
            counters[prefix] += 1
            ids[item.key] = f"{prefix}{counters[prefix]:03}"
    return ids


def fact_rows(
    items: list[CandidateFact], claims: dict[str, GroundedClaim], ids: dict[str, str], quotes: VerifiedQuotations,
) -> list[ContractFact]:
    fact_keys = {item.key for item in items}
    rows = []
    for index, item in enumerate(items):
        path = ("facts", index)
        spans = quotes.get(item.quotes, (*path, "quotes"))
        if item.target is not None:
            require(item.target in fact_keys and item.target != item.key and claims[item.target].state == "stated",
                    "invalid_references", "references.invalid_fact_target", (*path, "target"))
        if item.state != "stated":
            require(item.qualifier is None and item.target is None and item.modality == "unspecified",
                    "invalid_candidate", "fact.nonstated_metadata", path, references=item.quotes)
        else:
            if item.qualifier is not None:
                require(bool(item.qualifier.strip()) and any(item.qualifier in span.quotation for span in spans),
                        "invalid_evidence", "evidence.unsupported_qualifier", (*path, "qualifier"),
                        references=item.quotes)
            if item.modality != "unspecified":
                pattern = _REQUIRED if item.modality == "required" else _OPTIONAL
                require(pattern.search(item.value or "") is not None, "invalid_evidence",
                        "evidence.unsupported_modality", (*path, "modality"), references=item.quotes)
        rows.append(ContractFact(**claims[item.key].model_dump(), id=ids[item.key], kind=item.kind,
                                 modality=item.modality, qualifier=item.qualifier, target_id=ids.get(item.target)))
    return sorted(rows, key=lambda row: row.id)


def dependency_rows(
    candidate: ExtractionCandidateV1, claims: dict[str, GroundedClaim], ids: dict[str, str],
    quotes: VerifiedQuotations,
) -> list[ContractDependency]:
    rows = []
    seen = set()
    for index, link in enumerate(candidate.dependencies):
        path = ("dependencies", index)
        require(link.dependent in ids and link.dependent != link.prerequisite and
                claims[link.dependent].state == "stated" and
                (link.prerequisite is None or link.prerequisite in ids),
                "invalid_references", "references.invalid_dependency", path)
        key = (link.dependent, link.prerequisite, link.kind)
        require(key not in seen, "invalid_references", "references.duplicate_dependency", path)
        seen.add(key)
        spans = quotes.get(link.quotes, (*path, "quotes"))
        require(bool(link.phrase.strip()) and any(link.phrase in span.quotation for span in spans),
                "invalid_evidence", "evidence.unsupported_dependency", (*path, "phrase"), references=link.quotes)
        if link.required:
            require(_REQUIRED.search(link.phrase) is not None, "invalid_evidence",
                    "evidence.unsupported_required_dependency", (*path, "required"), references=link.quotes)
        rows.append(ContractDependency(dependent_id=ids[link.dependent], prerequisite_id=ids.get(link.prerequisite),
                                       kind=link.kind, required=link.required, phrase=link.phrase,
                                       evidence_ids=[span.id for span in spans]))
    return sorted(rows, key=lambda row: (row.dependent_id, row.prerequisite_id or "", row.kind))


def explicit_dates(phrase: str, path: Location, references: list[int]) -> set[date]:
    try:
        values = {date.fromisoformat(literal) for literal in _DATE.findall(phrase)}
        values.update(date(int(year), _MONTHS.index(month.title()) + 1, int(day))
                      for month, day, year in _NAMED_DATE.findall(phrase))
        return values
    except ValueError:
        raise AnalysisError("invalid_candidate", ValidationProblem(
            "timeline.invalid_quoted_date", path, evidence_reference=references[0] if references else None,
        )) from None


def timing_rows(
    source: TrustedSourceV1, candidate: ExtractionCandidateV1, ids: dict[str, str], claims: dict[str, GroundedClaim],
    dependencies: list[ContractDependency],
) -> list[ContractTime]:
    time_keys = {item.key for item in candidate.timeline}
    fact_keys = {item.key for item in candidate.facts}
    rows = {}
    positions = {}
    for index, item in enumerate(candidate.timeline):
        path = ("timeline", index)
        id_ = ids[item.key]
        positions[id_] = index
        require(item.target is None or (item.target in fact_keys and claims[item.target].state == "stated"),
                "invalid_references", "references.invalid_timing_target", (*path, "target"))
        if item.anchor is not None and item.anchor != "commencement":
            require(item.anchor in time_keys and item.anchor != item.key,
                    "invalid_references", "references.invalid_timing_anchor", (*path, "anchor"))
        phrase = item.value or ""
        absolute = None
        if item.absolute_date is not None:
            try:
                absolute = date.fromisoformat(item.absolute_date)
            except ValueError:
                raise AnalysisError("invalid_candidate", ValidationProblem(
                    "timeline.invalid_calendar_date", (*path, "absolute_date"),
                    evidence_reference=item.quotes[0] if item.quotes else None,
                )) from None
            require(explicit_dates(phrase, (*path, "value"), item.quotes) == {absolute}, "invalid_evidence",
                    "evidence.unsupported_absolute_date", (*path, "absolute_date"), references=item.quotes)
        if item.amount is not None:
            number = str(item.amount)
            if item.amount <= len(_WORD_NUMBERS):
                number = f"(?:{number}|{_WORD_NUMBERS[item.amount - 1]})"
            require(re.search(rf"\b{number}\s+{_UNITS[item.unit]}\b", phrase, re.I) is not None,
                    "invalid_evidence", "evidence.unsupported_timing_amount", (*path, "amount"), references=item.quotes)
        if item.direction is not None:
            require(re.search(rf"\b{item.direction}\b", phrase, re.I) is not None,
                    "invalid_evidence", "evidence.unsupported_timing_direction", (*path, "direction"),
                    references=item.quotes)
            if item.anchor == "commencement":
                require(re.search(r"\b(commencement|kickoff|project start)\b", phrase, re.I) is not None,
                        "invalid_evidence", "evidence.unsupported_commencement_anchor", (*path, "anchor"),
                        references=item.quotes)
        rows[id_] = ContractTime(**claims[item.key].model_dump(), id=id_, kind=item.kind, relation=item.relation,
                                 target_id=ids.get(item.target), absolute_date=absolute, amount=item.amount,
                                 unit=item.unit, anchor=ids.get(item.anchor, item.anchor), direction=item.direction,
                                 resolved_date=absolute)
    return resolve_timing(list(rows.values()), dependencies, source.manager_inputs, locations={
        identity: (("timeline", index, "value"), candidate.timeline[index].quotes)
        for identity, index in positions.items()
    })


def resolve_timing(
    timeline: list[ContractTime], dependencies: list[ContractDependency], manager: ManagerInputsV1,
    *, locations: dict | None = None,
) -> list[ContractTime]:
    rows = {item.id: item.model_copy(update={"resolved_date": item.absolute_date}) for item in timeline}
    order: TopologicalSorter[str] = TopologicalSorter()
    for row in timeline:
        order.add(row.id)
        if row.anchor is not None and row.anchor != "commencement":
            order.add(row.id, row.anchor)
    for link in dependencies:
        if link.prerequisite_id is not None:
            order.add(link.dependent_id, link.prerequisite_id)
    try:
        sequence = tuple(order.static_order())
    except CycleError:
        raise AnalysisError("invalid_references", ValidationProblem("references.timing_cycle", ("timeline",))) from None
    project_starts = {row.absolute_date for row in rows.values()
                      if row.target_id is None and row.relation == "start" and row.absolute_date is not None}
    manager_start = manager.commencement
    commencement = next(iter(project_starts)) if len(project_starts) == 1 else None
    if manager_start is not None and (not project_starts or project_starts == {manager_start}):
        commencement = manager_start
    elif manager_start is not None:
        commencement = None
    for id_ in sequence:
        row = rows.get(id_)
        if row is None or row.kind != "relative":
            continue
        path, references = (locations or {}).get(id_, (("timeline",), []))
        if row.anchor == "commencement":
            anchor = commencement
        else:
            # A deadline is a bound, not the actual date of a prerequisite event.
            referenced = rows[row.anchor]
            anchor = referenced.resolved_date if (
                referenced.relation in ("start", "finish") and
                explicit_dates(row.value or "", path, references)
                == {referenced.resolved_date}
            ) else None
        if anchor is None or row.unit == "days" or row.unit == "months":
            continue
        delta = row.amount if row.direction == "after" else -row.amount
        try:
            if row.unit == "working_days":
                resolved = working_offset(anchor, delta)
            else:
                resolved = anchor + timedelta(days=delta * (7 if row.unit == "weeks" else 1))
        except OverflowError:
            raise AnalysisError("invalid_candidate", ValidationProblem(
                "timeline.offset_overflow", (*path[:-1], "amount"),
            )) from None
        rows[id_] = row.model_copy(update={"resolved_date": resolved})
    return sorted(rows.values(), key=lambda row: row.id)


def working_offset(anchor: date, days: int) -> date:
    step = timedelta(days=1 if days > 0 else -1)
    for _ in range(abs(days)):
        anchor += step
        while anchor.weekday() >= 5:
            anchor += step
    return anchor


def bound_rows(
    candidate: ExtractionCandidateV1, ids: dict[str, str], facts: list[ContractFact], quotes: VerifiedQuotations,
) -> list[ContractBound]:
    by_id = {fact.id: fact for fact in facts}
    rows = []
    for index, bound in enumerate(candidate.bounds):
        path = ("bounds", index)
        fact = by_id.get(ids.get(bound.item))
        require(fact is not None and fact.state == "stated" and
                fact.kind in ("acceptance_criteria", "requirements", "constraints"),
                "invalid_references", "references.invalid_bound_item", (*path, "item"))
        spans = quotes.get(bound.quotes, (*path, "quotes"))
        require(bool(bound.metric.strip()) and bool(bound.unit.strip()) and
                any(bound.metric in span.quotation for span in spans),
                "invalid_evidence", "evidence.unsupported_bound_metric", (*path, "metric"), references=bound.quotes)
        if bound.condition is not None:
            require(bool(bound.condition.strip()) and any(bound.condition in span.quotation for span in spans),
                    "invalid_evidence", "evidence.unsupported_bound_condition", (*path, "condition"),
                    references=bound.quotes)
        comparator = _COMPARATORS[bound.comparator]
        symbol_or_words = "percent|%" if normalized(bound.unit) in _PERCENT_UNITS else re.escape(bound.unit)
        pattern = rf"(?<![\w<>=≤≥])(?:{comparator})\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*(?:{symbol_or_words})(?!\w)"
        matching = any(Decimal(match) == Decimal(str(bound.threshold)) for span in spans
                       for match in re.findall(pattern, span.quotation, re.I))
        require(matching, "invalid_evidence", "evidence.unsupported_bound_threshold", (*path, "threshold"),
                references=bound.quotes)
        row = ContractBound(item_id=fact.id, metric=bound.metric, comparator=bound.comparator,
                            threshold=bound.threshold, unit=bound.unit, condition=bound.condition,
                            evidence_ids=[span.id for span in spans])
        require(row not in rows, "invalid_references", "references.duplicate_bound", path)
        rows.append(row)
    return sorted(rows, key=lambda row: (row.item_id, row.metric, row.comparator, row.threshold, row.unit,
                                        row.condition or "", row.evidence_ids))


def section_rows(
    candidate: ExtractionCandidateV1, facts: list[ContractFact], times: list[ContractTime],
    conflicts: list[InformationIssue], quotes: VerifiedQuotations,
) -> list[ContractSection]:
    require({section.kind for section in candidate.sections} == set(get_args(SectionKind)),
            "invalid_candidate", "section.kind_coverage", ("sections",))
    rows = []
    for index, section in sorted(enumerate(candidate.sections), key=lambda entry: entry[1].kind):
        path = ("sections", index)
        members = times if section.kind == "timeline" else [fact for fact in facts if fact.kind == section.kind]
        spans = quotes.get(section.quotes, (*path, "quotes"))
        if section.state == "missing":
            valid = not spans and not members
        elif section.state == "not_applicable":
            valid = not members and any(_ABSENCE.search(span.quotation) for span in spans)
        elif section.state == "conflicting":
            member_ids = {item.id for item in members}
            valid = bool(spans) and (any(item.state == "conflicting" for item in members) or
                                     any(len(member_ids.intersection(issue.item_ids)) >= 2 for issue in conflicts))
        else:
            valid = (any(item.state == "stated" for item in members) or
                     (not members and any(_ABSENCE.search(span.quotation) for span in spans)))
        require(valid, "invalid_candidate", f"section.{section.state}_inconsistent", (*path, "state"),
                references=section.quotes)
        rows.append(ContractSection(kind=section.kind, state=section.state, item_ids=[item.id for item in members],
                                   evidence_ids=[span.id for span in spans]))
    return rows


def normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def issue(code: str, blocks: Gate | None, *ids: str) -> InformationIssue:
    return InformationIssue(code=code, blocks=blocks, item_ids=sorted(set(ids)))


def conflict_gate(items: list[ContractFact | ContractTime]) -> Gate:
    if any(isinstance(item, ContractFact) and item.kind in _SCOPE and item.modality != "optional" for item in items):
        return "planning"
    if any(isinstance(item, ContractTime) for item in items):
        return "scheduling"
    return "approval"


def collect_conflicts(
    manager: ManagerInputsV1, candidate: ExtractionCandidateV1 | None, claims: dict[str, GroundedClaim], ids: dict[str, str],
    identity: ProjectIdentityV1, facts: list[ContractFact], times: list[ContractTime], bounds: list[ContractBound],
    dependencies: list[ContractDependency],
) -> list[InformationIssue]:
    by_id = {item.id: item for item in (*facts, *times)}
    conflicts = []
    seen = set()
    for index, pair in enumerate(candidate.conflicts if candidate else []):
        path = ("conflicts", index, "members")
        require(len(set(pair.members)) == len(pair.members) and all(
            key in ids and claims[key].state == "stated" for key in pair.members
        ), "invalid_references", "contradiction.invalid_members", path)
        members = [ids[key] for key in pair.members]
        key = tuple(sorted(members))
        require(key not in seen, "invalid_references", "contradiction.duplicate_pair", path)
        seen.add(key)
        conflicts.append(issue("conflicting_statements", conflict_gate([by_id[id_] for id_ in members]), *members))
    for item in by_id.values():
        if item.state == "conflicting":
            conflicts.append(issue("conflicting_values", conflict_gate([item]), item.id))
    client = identity.client_name
    if client.state == "conflicting" or (client.value is not None and manager.client_name is not None and
                                          normalized(client.value) != normalized(manager.client_name)):
        conflicts.append(issue("client_identity_conflict", "planning"))
    if any(getattr(identity, key).state == "conflicting" for key in
           ("project_name", "provider_name", "contract_reference", "version_label")):
        conflicts.append(issue("project_identity_conflict", "approval"))

    ranges: dict[tuple, list[ContractBound]] = defaultdict(list)
    for bound in bounds:
        fact = by_id[bound.item_id]
        unit = normalized(bound.unit)
        ranges[(fact.kind, fact.target_id, normalized(bound.metric), "%" if unit in _PERCENT_UNITS else unit,
                normalized(bound.condition or ""), normalized(fact.qualifier or ""))].append(bound)
    for values in ranges.values():
        lower = [(bound.threshold, bound.comparator == "gt") for bound in values
                 if bound.comparator in ("gt", "ge", "eq")]
        upper = [(bound.threshold, bound.comparator == "lt") for bound in values
                 if bound.comparator in ("lt", "le", "eq")]
        if lower and upper:
            lo, lo_open = max(lower)
            hi, hi_open = min(upper, key=lambda end: (end[0], not end[1]))
            if lo > hi or (lo == hi and (lo_open or hi_open)):
                members = [by_id[bound.item_id] for bound in values]
                conflicts.append(issue("incompatible_bounds", conflict_gate(members), *(item.id for item in members)))

    date_groups: dict[ItemId | None, list[ContractTime]] = defaultdict(list)
    for time in times:
        if time.resolved_date is not None:
            date_groups[time.target_id].append(time)
    project_dates = date_groups[None]
    project_start = project_end = None
    for target, dates in date_groups.items():
        starts = {time.resolved_date for time in dates if time.relation == "start"}
        finishes = {time.resolved_date for time in dates if time.relation == "finish"}
        deadlines = {time.resolved_date for time in dates if time.relation == "due"}
        if target is None:
            if manager.commencement is not None:
                starts.add(manager.commencement)
            if manager.deadline is not None:
                deadlines.add(manager.deadline)
            if len(starts) == 1:
                project_start = next(iter(starts))
            project_end = min(finishes | deadlines, default=None)
        if (len(starts) > 1 or len(finishes) > 1 or
                (starts and (finishes or deadlines) and max(starts) > min(finishes | deadlines)) or
                (finishes and deadlines and max(finishes) > min(deadlines))):
            conflicts.append(issue("invalid_date_order", "scheduling", *(time.id for time in dates)))

    for fact in facts:
        if fact.kind != "deliverables":
            continue
        for time in date_groups.get(fact.id, ()):
            relation, when = time.relation, time.resolved_date
            if (project_start is not None and when < project_start and relation in ("start", "finish", "due")):
                constraints = [row.id for row in project_dates
                               if row.relation == "start" and row.resolved_date == project_start]
            elif project_end is not None and when > project_end and relation in ("start", "finish"):
                # A later deliverable deadline still permits delivery by the project end.
                constraints = [row.id for row in project_dates
                               if row.relation in ("finish", "due") and row.resolved_date == project_end]
            else:
                continue
            conflicts.append(issue("supplier_delivery_outside_project_window", "scheduling", time.id, *constraints))

    for link in dependencies:
        if link.kind != "timing" or not link.required or link.prerequisite_id is None:
            continue
        before, after = by_id[link.prerequisite_id], by_id[link.dependent_id]
        if (isinstance(before, ContractTime) and isinstance(after, ContractTime) and
                before.relation in ("start", "finish") and
                before.resolved_date is not None and after.resolved_date is not None and
                before.resolved_date > after.resolved_date):
            conflicts.append(issue("timing_dependency_order", "scheduling", before.id, after.id))
    return conflicts


def collect_gaps(
    manager: ManagerInputsV1, candidate: ExtractionCandidateV1 | None, ids: dict[str, str], facts: list[ContractFact],
    times: list[ContractTime], dependencies: list[ContractDependency], sections: list[ContractSection],
) -> list[InformationIssue]:
    by_id = {item.id: item for item in (*facts, *times)}
    stated = [fact for fact in facts if fact.state == "stated"]
    gaps = []
    if not any(fact.kind == "objectives" for fact in stated):
        gaps.append(issue("objective_missing", "planning"))
    if not any(fact.kind in {"scope_inclusions", "deliverables", "requirements"} and fact.modality != "optional"
               for fact in stated):
        gaps.append(issue("actionable_scope_missing", "planning"))
    for link in dependencies:
        if link.required and (link.prerequisite_id is None or by_id[link.prerequisite_id].state != "stated"):
            gate = "planning" if link.kind == "scope" else "scheduling"
            gaps.append(issue(f"{link.kind}_dependency_unresolved", gate, link.dependent_id))
    has_deadline = any(time.relation in ("due", "finish") and time.resolved_date is not None and
                       (time.target_id is None or
                        (isinstance(by_id[time.target_id], ContractFact) and
                         by_id[time.target_id].kind == "deliverables")) for time in times)
    if not (has_deadline or manager.deadline or any(
        time.kind == "duration" and time.target_id is None and time.unit != "days" for time in times
    )):
        gaps.append(issue("deadline_or_duration_missing", "scheduling"))
    for time in times:
        if time.kind == "relative" and time.resolved_date is None:
            gaps.append(issue("relative_timing_unresolved", "scheduling", time.id))
        elif time.kind == "unresolved":
            if time.relation in ("start", "finish", "due", "duration"):
                gaps.append(issue("binding_timing_unresolved", "scheduling", time.id))
            else:
                gaps.append(issue("timing_unresolved", None, time.id))
        if time.kind == "duration" and time.target_id is None and manager.commencement is None and not any(
            row.relation == "start" and row.target_id is None and row.resolved_date is not None for row in times
        ):
            gaps.append(issue("commencement_missing", "scheduling", time.id))
    for section in sections:
        if section.state == "missing":
            gaps.append(issue(f"{section.kind}_unstated", None))
    for fact in stated:
        wording = f"{fact.value} {fact.qualifier or ''}"
        if fact.modality != "required" or _UNRESOLVED.search(wording) is None:
            continue
        code = "binding_term_unresolved"
        if fact.kind == "acceptance_criteria":
            code = "acceptance_unresolved"
        elif fact.kind in ("constraints", "requirements") and _BUDGET.search(wording):
            code = "budget_unresolved"
        gaps.append(issue(code, "approval", fact.id))
    for index, gap in enumerate(candidate.gaps if candidate else []):
        require(gap.item is None or gap.item in ids, "invalid_references",
                "references.invalid_gap_item", ("gaps", index, "item"))
        member = by_id.get(ids.get(gap.item))
        binding = (isinstance(member, ContractFact) and member.state == "stated" and member.modality == "required" and
                   _UNRESOLVED.search(f"{member.value} {member.qualifier or ''}") is not None)
        if gap.kind == "scope_prerequisite":
            gate = "planning" if binding and member.kind in _SCOPE else None
        elif gap.kind == "timing_dependency":
            gate = "scheduling" if binding or isinstance(member, ContractTime) else None
        elif gap.kind == "acceptance":
            gate = "approval" if binding and member.kind == "acceptance_criteria" else None
        elif gap.kind == "budget":
            gate = "approval" if (binding and member.kind in ("constraints", "requirements") and
                                  _BUDGET.search(f"{member.value} {member.qualifier or ''}")) else None
        elif gap.kind == "numerical_interpretation":
            gate = "approval" if (isinstance(member, ContractFact) and member.state == "stated" and
                                  member.modality != "optional") else None
        else:
            gate = None
        gaps.append(issue(f"{gap.kind}_unresolved", gate, *([member.id] if member is not None else [])))
    return gaps


def ordered_issues(issues: list[InformationIssue]) -> list[InformationIssue]:
    unique = {(row.code, row.blocks or "", tuple(row.item_ids)): row for row in issues}
    return [unique[key] for key in sorted(unique)]


def readiness(missing: list[InformationIssue], conflicts: list[InformationIssue]) -> GateResults:
    blocked = {row.blocks for row in (*missing, *conflicts)}
    planning = "planning" in blocked
    scheduling = planning or "scheduling" in blocked
    return GateResults(planning_blocked=planning, scheduling_blocked=scheduling,
                       approval_blocked=scheduling or "approval" in blocked)


def validate_candidate(
    source: TrustedSourceV1, candidate: ExtractionCandidateV1, *, collect_errors: bool = False,
    preserve_item_ids: bool = False,
) -> AnalysisSuccess:
    check_source(source)
    quotes = VerifiedQuotations(source, candidate.quotations, collect_errors=collect_errors)
    keys = [item.key for item in (*candidate.facts, *candidate.timeline)]
    require(len(keys) == len(set(keys)) and "commencement" not in keys,
            "invalid_references", "references.duplicate_or_reserved_key")
    identity = ProjectIdentityV1(**{
        name: quotes.claim(getattr(candidate.identity, name), ("identity", name))
        for name in type(candidate.identity).model_fields
    })
    claims = {item.key: quotes.claim(item, (field, index))
              for field, items in (("facts", candidate.facts), ("timeline", candidate.timeline))
              for index, item in enumerate(items)}
    ids = ordered_keys(candidate.facts, candidate.timeline, claims)
    if preserve_item_ids:
        require(all(re.fullmatch(r"[RDFT][0-9]{3}", key) and key[:1] == id_[:1]
                    for key, id_ in ids.items()), "invalid_references", "references.invalid_item_id")
        ids = {key: key for key in ids}
    facts = fact_rows(candidate.facts, claims, ids, quotes)
    dependencies = dependency_rows(candidate, claims, ids, quotes)
    times = timing_rows(source, candidate, ids, claims, dependencies)
    bounds = bound_rows(candidate, ids, facts, quotes)
    conflicts = collect_conflicts(source.manager_inputs, candidate, claims, ids, identity, facts, times, bounds, dependencies)
    sections = section_rows(candidate, facts, times, conflicts, quotes)
    missing = collect_gaps(source.manager_inputs, candidate, ids, facts, times, dependencies, sections)
    return AnalysisSuccess(
        facts=ContractFactsV1(
            manager_inputs=source.manager_inputs, identity=identity, sections=sections, facts=facts,
            timeline=times, bounds=bounds, dependencies=dependencies, missing_information=ordered_issues(missing),
            contradictions=ordered_issues(conflicts), gates=readiness(missing, conflicts),
        ),
        evidence=ContractEvidenceV1(sow_version_id=source.sow_version_id, sha256=source.parsed.sha256,
                                    parser=source.parsed.parser, parser_version=source.parsed.parser_version,
                                    spans=quotes.spans),
    )
