"""Assemble a strict extraction candidate from a flat list of source selections."""

from collections import defaultdict
from typing import Annotated, Literal, get_args

from pydantic import Field

from .normalization import continued_bound_start, numerical_bound, qualifier, timing_fields
from .schemas import MAX_CANDIDATE_RECORDS, MAX_QUOTES, FactKind, SectionKind, ShortText, StrictModel
from .source_spans import SourceSpan
from .validation import _OPTIONAL, _REQUIRED, require

IdentityKind = Literal["project_name", "client_name", "provider_name", "contract_reference", "version_label"]
SelectionKind = Literal[IdentityKind, FactKind, "timeline"]
_IDENTITY = get_args(IdentityKind)
_TIMED_FACTS = {"deliverables", "requirements", "client_responsibilities"}
_MEASURABLE_FACTS = {"acceptance_criteria", "requirements", "constraints"}


class SourceSelection(StrictModel):
    kind: SelectionKind
    span: ShortText
    support: Annotated[list[ShortText], Field(max_length=3)] = Field(default_factory=list)


class ProviderCandidate(StrictModel):
    records: Annotated[list[SourceSelection], Field(max_length=MAX_CANDIDATE_RECORDS)]


def assemble_candidate(provider: ProviderCandidate, spans: dict[str, SourceSpan]) -> dict:
    quotations = []
    positions: dict[str, int] = {}
    facts = []
    timeline = []
    linked_deadline_evidence: dict[int, list[set[int]]] = defaultdict(list)
    bounds = []
    gaps = []
    names: dict[str, list[dict]] = defaultdict(list)
    canonical = [span for span in spans.values() if "-C" not in span.id]
    canonical_starts = {(span.page, span.start): span for span in canonical}
    preceding_lines = {(span.page, span.end + 1): span for span in canonical if span.separator == "\n"}
    parents_with_children = {name.rsplit("-C", 1)[0] for name in spans if "-C" in name}

    def cite(span: SourceSpan) -> int:
        if span.id not in positions:
            require(len(quotations) < MAX_QUOTES, "invalid_candidate", "candidate.span_selection_shape", ("records",))
            quotations.append({"page": span.page, "text": span.text})
            positions[span.id] = len(quotations)
        return positions[span.id]

    for index, record in enumerate(provider.records):
        path = ("records", index)
        ids = [record.span, *record.support]
        require(len(ids) == len(set(ids)), "invalid_references", "references.duplicate_quote", path)
        for offset, identifier in enumerate(ids):
            location = (*path, "span") if offset == 0 else (*path, "support", offset - 1)
            require(identifier in spans, "invalid_references", "references.unknown_source_span", location)
        primary, *support = [spans[identifier] for identifier in ids]
        require(bool(primary.text.strip()), "invalid_evidence", "quotation.blank", (*path, "span"), page=primary.page)
        refs = [cite(span) for span in (primary, *support)]
        claim = {"state": "stated", "value": primary.text, "quotes": refs, "alternatives": []}

        if record.kind in _IDENTITY:
            require(primary.id not in parents_with_children or record.kind == "version_label",
                    "invalid_evidence", "evidence.imprecise_identity", (*path, "span"),
                    references=refs, page=primary.page)
            require(all(item["value"] != primary.text for item in names[record.kind]), "invalid_references",
                    "references.duplicate_record", path)
            names[record.kind].append(claim)
            continue

        time = None
        target = None
        if record.kind != "timeline":
            target = f"F{len(facts) + 1}"
            value = primary.text
            bound_start = None
            parent = spans.get(primary.id.rsplit("-C", 1)[0], primary)
            previous = preceding_lines.get((parent.page, parent.start))
            if record.kind in _MEASURABLE_FACTS and previous is not None:
                offset = continued_bound_start(parent.text, previous.text)
                if offset is not None:
                    if primary.id == parent.id:
                        value = primary.text[offset:]
                        bound_start = parent.start + offset
                    elif primary.start == parent.start + offset:
                        bound_start = primary.start
            condition = qualifier(value)
            wording = value.split(condition, 1)[0] if condition else value
            modality = "optional" if _OPTIONAL.search(wording) else "required" if _REQUIRED.search(wording) else "unspecified"
            continuation_start = primary.end + len(primary.separator)
            continuation = canonical_starts.get((primary.page, continuation_start))
            context = next((span for span in support if span.page == primary.page and
                            span.start == continuation_start), None)
            context_condition = qualifier(context.text) if context is not None else None
            if condition is None and context_condition is not None and context.text.startswith(context_condition):
                condition = context_condition
            facts.append({**claim, "value": value, "key": target, "kind": record.kind, "modality": modality,
                          "qualifier": condition, "target": None})
            if record.kind in _MEASURABLE_FACTS:
                bound, unresolved = numerical_bound(value, condition)
                # A carried evaluation window must be selected to justify the normalized bound.
                next_condition = qualifier(continuation.text) if continuation is not None else None
                carried = next_condition and continuation.text.startswith(next_condition)
                extra_conditions = set()
                for span in support:
                    context_text = span.text
                    if (bound_start is not None and span.page == parent.page and
                            parent.start <= span.start < bound_start and span.end <= parent.end):
                        # This prefix qualifies the preceding measurement. Keep it in the evidence.
                        context_text = span.text[bound_start - span.start:]
                    if (extra := qualifier(context_text)) is not None and extra != condition:
                        extra_conditions.add(extra)
                if bound is not None and (not carried or next_condition == condition) and not extra_conditions:
                    bounds.append({**bound, "item": target, "quotes": refs})
                elif bound is not None or unresolved:
                    gaps.append({"kind": "numerical_interpretation", "item": target})
            if record.kind in _TIMED_FACTS:
                time = timing_fields(primary.text, standalone=False)
        else:
            time = timing_fields(primary.text, standalone=True)
        if time is not None:
            if target is not None and time["kind"] in ("absolute", "relative") and time["relation"] == "due":
                linked_deadline_evidence[refs[0]].append(set(refs))
            timeline.append({**claim, "key": f"T{len(timeline) + 1}", "kind": None, "relation": None,
                             "absolute_date": None, "amount": None, "unit": None, "anchor": None, "direction": None,
                             "target": target, **time})

    # Selecting the same clause as standalone can turn a linked deadline into an unresolved row.
    # A separate clause or additional evidence can carry another timing obligation.
    timeline = [
        row for row in timeline
        if not (row["target"] is None and row["kind"] == "unresolved" and row["relation"] == "due"
                and any(quotes.issuperset(row["quotes"])
                        for quotes in linked_deadline_evidence.get(row["quotes"][0], ())))
    ]

    identity = {}
    for name in _IDENTITY:
        choices = names[name]
        if len(choices) == 1:
            identity[name] = choices[0]
        elif choices:
            identity[name] = {"state": "conflicting", "value": None,
                              "quotes": list(dict.fromkeys(ref for choice in choices for ref in choice["quotes"])),
                              "alternatives": [choice["value"] for choice in choices]}
        else:
            identity[name] = {"state": "missing", "value": None, "quotes": [], "alternatives": []}
    stated = {row["kind"] for row in facts}
    if timeline:
        stated.add("timeline")
    sections = [{"kind": kind, "state": "stated" if kind in stated else "missing", "quotes": []}
                for kind in get_args(SectionKind)]

    return {"identity": identity, "sections": sections, "facts": facts, "timeline": timeline, "bounds": bounds,
            "dependencies": [], "gaps": gaps, "conflicts": [], "quotations": quotations}
