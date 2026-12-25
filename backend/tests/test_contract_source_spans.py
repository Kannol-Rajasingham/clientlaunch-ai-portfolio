from app.contract_analysis.schemas import MAX_QUOTE_LENGTH
from app.contract_analysis.source_spans import build_source_selections, build_source_spans
from app.pdf_parser import PdfPage


def test_source_spans_preserve_exact_unicode_slices_and_all_layout_across_pages():
    pages = (PdfPage(1, "\n🚚 café\n\nForecast with conditions\n"), PdfPage(2, "Δ milestone\u2028Acceptance"))
    by_id = build_source_spans(pages)
    assert by_id == build_source_spans(pages)
    assert by_id["P1-S002"].text == "🚚 café"
    assert (by_id["P1-S002"].start, by_id["P1-S002"].end) == (1, 7)
    assert by_id["P2-S001"].start == 0
    for page in pages:
        offset = 0
        spans = [span for span in by_id.values() if span.page == page.page_number]
        for span in spans:
            assert span.start == offset
            assert span.text == page.text[span.start:span.end]
            offset = span.end + len(span.separator)
        assert offset == len(page.text)
        assert "".join(span.text + span.separator for span in spans) == page.text


def test_long_paragraphs_and_unbroken_lines_are_bounded_and_fully_reconstructable():
    paragraph = "Nexora must deliver with the agreed exception. " * 35
    long_line = "🔧" * (MAX_QUOTE_LENGTH * 2 + 1)
    page = PdfPage(1, f"{paragraph}\n\n{long_line}\n")
    spans = list(build_source_spans((page,)).values())
    assert "".join(span.text + span.separator for span in spans) == page.text
    assert all(0 < len(span.text) <= MAX_QUOTE_LENGTH for span in spans)
    assert spans[0].text.endswith(" ")
    assert [len(span.text) for span in spans if span.text.startswith("🔧")] == [MAX_QUOTE_LENGTH, MAX_QUOTE_LENGTH, 1]


def test_identity_and_clauses_are_selectable_without_changing_canonical_layout():
    page = PdfPage(2, "Client: Café Logistics\n🚚 Deliver a dashboard. Include testing if approved.\n")
    spans = build_source_spans((page,))
    selections = build_source_selections(spans)
    assert [span.text for span in selections.values()] == [
        "Café Logistics", "🚚 Deliver a dashboard.", "Include testing if approved.",
    ]
    assert all(span.page == 2 and page.text[span.start:span.end] == span.text for span in selections.values())
    assert "".join(span.text + span.separator for span in spans.values()) == page.text
