import subprocess
import sys
from hashlib import sha256
from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app import pdf_parser as parser


def synthetic_pdf(*pages: str | None, encrypted: bool = False) -> bytes:
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=300, height=300)
        if text is not None:
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
            })
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 30 240 Td ({text}) Tj ET".encode("ascii"))
            page.replace_contents(stream)
    if encrypted:
        writer.encrypt("synthetic")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def image_only_pdf() -> bytes:
    # An embedded one-pixel grayscale image, with no text layer.
    writer = PdfWriter(clone_from=BytesIO(synthetic_pdf(None)))
    page = writer.pages[0]
    stream = DecodedStreamObject()
    stream.set_data(b"q BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI Q")
    page.replace_contents(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("pages", [("Delivery scope.",), ("Delivery scope.", "Acceptance criteria.")])
def test_supported_pdf_preserves_physical_pages_and_checksum(pages):
    data = synthetic_pdf(*pages)
    result = parser.parse_pdf(data)
    assert result.sha256 == sha256(data).hexdigest() and result.byte_length == len(data)
    assert result.pages == tuple(parser.PdfPage(i, text) for i, text in enumerate(pages, 1))
    assert result.page_count == len(pages) and result.character_count == sum(map(len, pages))
    assert (result.parser, result.parser_version) == ("pypdf", "7.2.0")
    assert parser.parse_pdf(data) == result


@pytest.mark.parametrize("data,code", [
    (b"", "empty_input"), (b"arbitrary text", "not_pdf"), (b"%PDF-SecretCorruptContent", "unreadable_pdf"),
    (synthetic_pdf("Confidential placeholder", encrypted=True), "encrypted_pdf"),
    (image_only_pdf(), "no_usable_text"), (synthetic_pdf("Synthetic scope", None), "no_usable_text"),
    (synthetic_pdf("  "), "no_usable_text"), (synthetic_pdf(*(["Text"] * 31)), "page_limit"),
    (synthetic_pdf("x" * 20_001), "page_text_limit"),
    (synthetic_pdf(*(["x" * 20_000] * 4), "x"), "total_text_limit"),
])
def test_rejections_are_sanitized(data, code, capsys):
    with pytest.raises(parser.PdfParseError) as error:
        parser.parse_pdf(data)
    assert error.value.code == code and str(error.value) == code
    assert capsys.readouterr() == ("", "")


def test_exact_text_boundary_is_supported():
    result = parser.parse_pdf(synthetic_pdf(*(["x" * 20_000] * 4)))
    assert result.character_count == 80_000


def test_oversize_input_does_not_start_worker(monkeypatch):
    def unexpected():
        pytest.fail("Oversize input started a worker.")

    monkeypatch.setattr(parser, "_start_worker", unexpected)
    with pytest.raises(parser.PdfParseError, match="^input_limit$"):
        parser.parse_pdf(b"%PDF-" + b"x" * parser.MAX_INPUT_BYTES)


@pytest.mark.parametrize("program,code", [
    ("import time; time.sleep(30)", "parser_timeout"),
    ("raise RuntimeError('must not leak')", "worker_failed"),
    ("import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'x' * 2000000)", "worker_failed"),
])
def test_worker_failures_are_bounded_and_child_is_reaped(monkeypatch, program, code, capsys):
    start = parser._start_worker
    processes = []

    def controlled_worker():
        process = subprocess.Popen([sys.executable, "-I", "-c", program], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        processes.append(process)
        return process

    monkeypatch.setattr(parser, "_start_worker", controlled_worker)
    with monkeypatch.context() as timeout:
        timeout.setattr(parser, "PARSE_TIMEOUT_SECONDS", 0.2 if code == "parser_timeout" else 5)
        with pytest.raises(parser.PdfParseError, match=f"^{code}$"):
            parser.parse_pdf(b"%PDF-test")
    assert processes[0].poll() is not None
    assert processes[0].stdin.closed and processes[0].stdout.closed
    assert capsys.readouterr() == ("", "")
    monkeypatch.setattr(parser, "_start_worker", start)
    assert parser.parse_pdf(synthetic_pdf("Worker recovered")).page_count == 1


def test_only_one_worker_slot_is_available():
    with parser._worker_slot:
        with pytest.raises(parser.PdfParseError, match="^parser_busy$"):
            parser.parse_pdf(b"%PDF-test")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux RLIMIT_AS is a separate platform gate")
def test_linux_worker_cannot_map_address_space_above_ceiling():
    script = """
import errno
import mmap
import resource
import runpy
import sys

scope = runpy.run_path(sys.argv[1])
scope["_limit_linux_memory"]()
soft, hard = resource.getrlimit(resource.RLIMIT_AS)
assert 0 < soft == hard <= 256 * 1024 * 1024

with mmap.mmap(-1, mmap.PAGESIZE, prot=0):
    pass
try:
    # Reserve address space without touching pages or allocating physical memory.
    with mmap.mmap(-1, hard + mmap.PAGESIZE, prot=0):
        pass
except OSError as error:
    assert error.errno == errno.ENOMEM
else:
    raise AssertionError("Address-space allocation above RLIMIT_AS unexpectedly succeeded")
"""
    subprocess.run(
        [sys.executable, "-I", "-c", script, parser.__file__],
        check=True, capture_output=True, timeout=10,
    )


def test_child_is_reaped_if_pipe_thread_cannot_start(monkeypatch):
    process = parser._start_worker()
    monkeypatch.setattr(parser, "_start_worker", lambda: process)

    def fail_to_start(_thread):
        raise RuntimeError("synthetic thread start error")

    monkeypatch.setattr(parser.Thread, "start", fail_to_start)
    with pytest.raises(parser.PdfParseError, match="^worker_failed$"):
        parser.parse_pdf(b"%PDF-test")
    assert process.poll() is not None
    assert process.stdin.closed and process.stdout.closed
