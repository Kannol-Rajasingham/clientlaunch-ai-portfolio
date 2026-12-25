"""Build citable, exact source passages from canonical PDF pages."""

import re
from dataclasses import dataclass

from app.pdf_parser import PdfPage

from .schemas import MAX_QUOTE_LENGTH

_FIELD = re.compile(r"^(?:project(?: name| title)?|client(?: name)?|customer|supplier|provider|contract "
                    r"(?:ref(?:erence)?|number))\s*:\s*(?P<value>\S.*?)\s*$", re.I)
_PARTIES = re.compile(r"^(?:[\w ]*\b(?:statement of work|agreement)|parties)\s*(?:[-–—:]\s*)"
                      r"(?P<first>[^:;]+?)\s+and\s+(?P<second>[^:;]+?)\s*$", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
_SEPARATE_BOUND = re.compile(r"\s+and\s+(?=[\w -]{1,80}\s+(?:at least|at most|no more than|"
                             r"no less than|exactly|greater than|less than|above|below|[<>≤≥=])\s*[+-]?\d)", re.I)


@dataclass(frozen=True, slots=True)
class SourceSpan:
    id: str
    page: int
    text: str
    start: int
    end: int
    separator: str


def build_source_spans(pages: tuple[PdfPage, ...]) -> dict[str, SourceSpan]:
    spans = {}
    for page in pages:
        start = 0
        index = 0
        for line in page.text.splitlines(keepends=True):
            # Keep the line break in the input layout while citing the exact line text.
            separator = "\n" if line.endswith("\n") and line[:-1].strip() else ""
            line_end = start + len(line) - len(separator)
            while start < line_end:
                end = min(start + MAX_QUOTE_LENGTH, line_end)
                if end < line_end:
                    boundary = max(page.text.rfind(" ", start, end), page.text.rfind("\t", start, end))
                    if boundary > start:
                        end = boundary + 1
                index += 1
                span_id = f"P{page.page_number}-S{index:03}"
                spans[span_id] = SourceSpan(span_id, page.page_number, page.text[start:end], start, end,
                                            separator if end == line_end else "")
                start = end
            start += len(separator)
    return spans


def build_source_selections(spans: dict[str, SourceSpan]) -> dict[str, SourceSpan]:
    """Offer exact subspans while leaving the canonical page layout intact."""
    selections = {}
    for span in spans.values():
        text = span.text
        if field := _FIELD.fullmatch(text.strip()):
            start = len(text) - len(text.lstrip())
            ranges = [(start + field.start("value"), start + field.end("value"))]
        elif (parties := _PARTIES.fullmatch(text)) and " and " not in parties["second"].casefold():
            ranges = [parties.span(name) for name in ("first", "second")]
        else:
            splits = sorted((*_SENTENCE.finditer(text), *_SEPARATE_BOUND.finditer(text)), key=lambda match: match.start())
            ranges = []
            start = 0
            for split in splits:
                if split.start() >= start:
                    ranges.append((start, split.start()))
                    start = split.end()
            if ranges:
                ranges.append((start, len(text)))
        for index, (start, end) in enumerate(ranges, 1):
            value = text[start:end].strip()
            if not value:
                continue
            start = text.index(value, start, end)
            identifier = f"{span.id}-C{index:03}"
            selections[identifier] = SourceSpan(identifier, span.page, value, span.start + start,
                                                 span.start + start + len(value), "")
    return selections
