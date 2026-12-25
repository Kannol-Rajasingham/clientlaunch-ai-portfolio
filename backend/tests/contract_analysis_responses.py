"""Encode the existing hand labels as mocked flat span selections."""

from app.contract_analysis.schemas import TrustedSourceV1
from app.contract_analysis.source_spans import build_source_selections, build_source_spans


def span_candidate(source: TrustedSourceV1, candidate: dict) -> dict:
    spans = build_source_spans(source.parsed.pages)
    selections = {**spans, **build_source_selections(spans)}
    records = []
    for kind, row in [
        *candidate["identity"].items(),
        *((row["kind"], row) for row in candidate["facts"]),
    ]:
        if row["state"] != "stated":
            continue
        page = candidate["quotations"][row["quotes"][0] - 1]["page"]
        primary = next(span for span in selections.values() if span.page == page and
                       span.text.rstrip(".") == row["value"].rstrip("."))
        refs = []
        for ref in row["quotes"]:
            quote = candidate["quotations"][ref - 1]
            if primary.page == quote["page"] and primary.text.rstrip(".") in quote["text"]:
                continue
            support = next(span for span in selections.values() if span.page == quote["page"] and
                           span.text == quote["text"])
            refs.append(support.id)
        record = {"kind": kind, "span": primary.id}
        if refs:
            record["support"] = refs
        records.append(record)
    return {"records": records}
