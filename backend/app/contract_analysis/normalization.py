"""Normalize only explicit patterns in source passages selected for the contract draft."""

import re
from decimal import Decimal

from .source_spans import _SEPARATE_BOUND
from .validation import AnalysisError, _COMPARATORS, _UNITS, _WORD_NUMBERS, explicit_dates

_QUALIFIER = re.compile(r"\b(?:except(?: for)?|unless|provided that|subject to|(?:only )?if|as agreed|"
                        r"(?:on|over|during|using) (?:the|a|an))\b[^.!?;]*", re.I)
_EVALUATION_WINDOW = re.compile(r"^(?:on|over|during|using) (?:the|a|an)\b", re.I)
_COMPARATOR_PATTERN = "|".join(f"(?P<{name}>{rule})" for name, rule in _COMPARATORS.items())
_COMPARISON = re.compile(rf"(?<![\w<>=≤≥])(?:{_COMPARATOR_PATTERN})(?![\w<>=≤≥])\s*"
                         r"(?P<number>[+-]?[0-9]{1,10}(?:\.[0-9]{1,12})?)\s*"
                         r"(?P<unit>percent|%|milliseconds?|seconds?|minutes?|hours?|bytes?|requests?|errors?|items?)"
                         r"(?!\w)", re.I)
_COMPARISON_CUE = re.compile(r"\b(?:below|above|exactly|under|over|between)\s*[+-]?[0-9]", re.I)
_LIMIT_CUE = re.compile(r"\b(?:at least|at most|no more than|no less than|less than|more than|"
                        r"greater than|equal to|minimum|maximum)\b|[<>≤≥=]", re.I)
_METRIC_PREFIX = re.compile(r"^(?:(?:acceptance\s+)?requires?\s+|(?:acceptance|criterion|metric)\s*:\s*)", re.I)
_METRIC_SUFFIX = re.compile(r"\s+(?:must be|shall be|is)$", re.I)
_DUE = re.compile(r"\b(?:due(?!\s+to\b)|deadline|deliver(?:ed)? by|delivery by|no later than|within)\b", re.I)
_START = re.compile(r"\b(?:start(?:s|ing)?|commenc(?:e|es|ement)|kickoff)\b", re.I)
_FINISH = re.compile(r"\b(?:finish(?:es)?|ends?|complet(?:e|es|ion))\b", re.I)
_PROJECT_TIME = re.compile(r"\b(?:(?:project|contract)\s+(?:start\w*|end\w*|commenc\w*|"
                           r"kickoff|finish\w*|complet\w*|deadline|duration|term)|kickoff\s*:)", re.I)
_DURATION = re.compile(r"\b(?:duration|term|lasts?)\b", re.I)
_AMOUNT = re.compile(r"(?<![\w.+-])(?P<amount>[0-9]{1,4}|" + "|".join(_WORD_NUMBERS) + r")\s+(?:" +
                     "|".join(f"(?P<{name}>{rule})" for name, rule in _UNITS.items()) + r")\b", re.I)
_AMOUNT_CUE = re.compile(r"\b(?:within|duration|term|lasts?|due|starts?|finishes?|completes?)"
                         r"(?:\s+(?:is|of|in|for))?\s*:?\s*$", re.I)
_DIRECTION = re.compile(r"\b(?P<direction>before|after)\s+(?:the\s+)?"
                        r"(?:commencement|kickoff|project start)\b", re.I)
_DATE_LITERAL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}|[A-Za-z]+\s+[0-9]{1,2},\s+[0-9]{4}")
_RESPONSIBILITY_BY = re.compile(r"\bby\s+(?=[0-9]{4}-|[A-Za-z]+\s+[0-9]{1,2},)", re.I)
_DATE_BOUND = re.compile(r"\b(?:before|after|from|(?:no|not) earlier than)\s+"
                         r"(?=[0-9]{4}-|[A-Za-z]+\s+[0-9]{1,2},)", re.I)
_UNCERTAIN_TIMING = re.compile(r"\b(?:around|about|approximately|tentative(?:ly)?|estimated|anticipated|"
                               r"proposed|TBD|to be (?:confirmed|agreed)|subject to|unless|if)\b", re.I)


def qualifier(text: str) -> str | None:
    match = _QUALIFIER.search(text)
    return _SEPARATE_BOUND.split(match[0], maxsplit=1)[0].rstrip(" ,") if match else None


def numerical_bound(text: str, condition: str | None) -> tuple[dict | None, bool]:
    """Return a verified-shape bound, or flag a measurable clause needing review."""
    matches = list(_COMPARISON.finditer(text))
    if not matches:
        return None, bool(_LIMIT_CUE.search(text) or _COMPARISON_CUE.search(text))
    if len(matches) != 1:
        return None, True
    match = matches[0]
    metric = _METRIC_SUFFIX.sub("", _METRIC_PREFIX.sub("", text[:match.start()].strip())).strip()
    tail = text[match.end():].strip(" .,:;")
    value = Decimal(match["number"])
    threshold = float(value)
    if (not re.fullmatch(r"[\w][\w /()−–-]*", metric) or len(metric) > 120 or
            _LIMIT_CUE.search(metric) or _QUALIFIER.search(metric) or
            (tail and tail != condition) or abs(value) > 1_000_000_000 or Decimal(str(threshold)) != value):
        return None, True
    comparator = next(name for name in _COMPARATORS if match[name] is not None)
    return {"metric": metric, "comparator": comparator, "threshold": threshold, "unit": match["unit"],
            "condition": condition}, False


def continued_bound_start(text: str, previous: str) -> int | None:
    """Find a new bound after an evaluation window continuing the preceding line's bound."""
    if _EVALUATION_WINDOW.match(text) is None or previous.rstrip().endswith((".", "!", "?", ";")):
        return None
    separator = _SEPARATE_BOUND.search(text)
    if (separator is not None and qualifier(text) == text[:separator.start()].rstrip(" ,") and
            numerical_bound(previous, None)[0] is not None):
        return separator.end()
    return None


def timing_fields(text: str, *, standalone: bool) -> dict | None:
    """Use explicit event cues and retain unresolved wording when parsing would require inference."""
    matches = list(_AMOUNT.finditer(text))
    direction = _DIRECTION.search(text)
    # Cues in an anchor describe the dependency, not the selected event itself.
    event_text = re.split(r"\b(?:before|after)\b", text, maxsplit=1, flags=re.I)[0]
    date_bound = _DATE_BOUND.search(text)
    due = _DUE.search(event_text) or _RESPONSIBILITY_BY.search(event_text) or date_bound
    cues = [name for name, pattern in (("start", _START), ("finish", _FINISH)) if pattern.search(event_text)]
    if due and "start" not in cues:
        relation = "due"
    else:
        relation = cues[0] if len(cues) == 1 else "duration" if _DURATION.search(event_text) else None
    if relation is None and not standalone and len(cues) < 2:
        return None
    unresolved = {"kind": "unresolved", "relation": relation or "other"}
    if ((standalone and not _PROJECT_TIME.search(event_text)) or len(cues) > 1 or
            (relation == "start" and due and not direction) or date_bound or _UNCERTAIN_TIMING.search(text)):
        return unresolved
    try:
        dates = explicit_dates(text, (), [])
    except AnalysisError:
        return unresolved
    if len(dates) == 1 and relation in {"start", "finish", "due"} and not matches and not direction:
        if len(_DATE_LITERAL.findall(text)) == 1:
            return {"kind": "absolute", "relation": relation, "absolute_date": next(iter(dates)).isoformat()}
    if not dates and len(matches) == 1 and _AMOUNT_CUE.search(text[:matches[0].start()]):
        match = matches[0]
        literal = match["amount"].lower()
        amount = int(literal) if literal.isdigit() else _WORD_NUMBERS.index(literal) + 1
        unit = next(name for name in _UNITS if match[name] is not None)
        if 1 <= amount <= 3660:
            if direction and relation in {"start", "finish", "due"} and match.end() <= direction.start():
                return {"kind": "relative", "relation": relation, "amount": amount, "unit": unit,
                        "anchor": "commencement", "direction": direction["direction"].casefold()}
            if relation == "duration" and not re.search(r"\b(?:before|after|from)\b", text, re.I):
                return {"kind": "duration", "relation": relation, "amount": amount, "unit": unit}
    return unresolved
