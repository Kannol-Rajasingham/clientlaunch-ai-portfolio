"""Parse a bounded text PDF in one short-lived subprocess."""

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_PAGES = 30
MAX_PAGE_CHARACTERS = 20_000
MAX_TOTAL_CHARACTERS = 80_000
PARSE_TIMEOUT_SECONDS = 20
LINUX_MEMORY_BYTES = 256 * 1024 * 1024
# JSON can use two six-byte escapes for a supplementary Unicode character.
MAX_OUTPUT_BYTES = 1024 * 1024
PARSER_VERSION = "7.2.0"
_worker_slot = Lock()


class PdfErrorCode(StrEnum):
    EMPTY_INPUT = "empty_input"
    NOT_PDF = "not_pdf"
    UNREADABLE_PDF = "unreadable_pdf"
    ENCRYPTED_PDF = "encrypted_pdf"
    NO_USABLE_TEXT = "no_usable_text"
    INPUT_LIMIT = "input_limit"
    PAGE_LIMIT = "page_limit"
    PAGE_TEXT_LIMIT = "page_text_limit"
    TOTAL_TEXT_LIMIT = "total_text_limit"
    RESOURCE_LIMIT = "resource_limit"
    PARSER_BUSY = "parser_busy"
    PARSER_TIMEOUT = "parser_timeout"
    WORKER_FAILED = "worker_failed"


class PdfParseError(ValueError):
    def __init__(self, code: PdfErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True)
class PdfPage:
    page_number: int
    text: str


@dataclass(frozen=True)
class ParsedPdf:
    sha256: str
    byte_length: int
    page_count: int
    pages: tuple[PdfPage, ...]
    character_count: int
    parser: str
    parser_version: str


def _start_worker() -> subprocess.Popen[bytes]:
    # Windows requires SystemRoot for some process operations. Keep app settings out of the child.
    env = {name: value for name, value in os.environ.items() if name.upper() == "SYSTEMROOT"}
    return subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).resolve())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
    )


def _worker_output(data: bytes) -> bytes:
    deadline = monotonic() + PARSE_TIMEOUT_SECONDS
    process = _start_worker()
    output = bytearray()
    assert process.stdin is not None and process.stdout is not None
    worker_input, worker_output = process.stdin, process.stdout

    def exchange() -> None:
        try:
            with worker_output:
                # The worker reads its entire input before emitting a response.
                with worker_input:
                    worker_input.write(data)
                output.extend(worker_output.read(MAX_OUTPUT_BYTES + 1))
        except (OSError, ValueError):
            output.clear()

    pipe_thread = None
    try:
        pipe_thread = Thread(target=exchange, daemon=True)
        pipe_thread.start()
        pipe_thread.join(max(0, deadline - monotonic()))
        if pipe_thread.is_alive():
            raise PdfParseError(PdfErrorCode.PARSER_TIMEOUT)
        if len(output) > MAX_OUTPUT_BYTES:
            raise PdfParseError(PdfErrorCode.WORKER_FAILED)
        if process.wait(timeout=max(0, deadline - monotonic())) != 0:
            raise PdfParseError(PdfErrorCode.WORKER_FAILED)
        return bytes(output)
    except subprocess.TimeoutExpired:
        raise PdfParseError(PdfErrorCode.PARSER_TIMEOUT) from None
    finally:
        try:
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait(timeout=1)
        finally:
            if pipe_thread is not None and pipe_thread.ident is not None:
                pipe_thread.join(timeout=1)
            else:
                worker_input.close()
                worker_output.close()


def _validate_pages(pages: list[str]) -> int:
    if not pages:
        raise PdfParseError(PdfErrorCode.NO_USABLE_TEXT)
    if len(pages) > MAX_PAGES:
        raise PdfParseError(PdfErrorCode.PAGE_LIMIT)
    total = 0
    for page in pages:
        if len(page) > MAX_PAGE_CHARACTERS:
            raise PdfParseError(PdfErrorCode.PAGE_TEXT_LIMIT)
        total += len(page)
        if total > MAX_TOTAL_CHARACTERS:
            raise PdfParseError(PdfErrorCode.TOTAL_TEXT_LIMIT)
        if not any(character.isprintable() and not character.isspace() for character in page):
            raise PdfParseError(PdfErrorCode.NO_USABLE_TEXT)
    return total


def parse_pdf(data: bytes) -> ParsedPdf:
    """Return canonical text, with physical page numbering starting at one."""
    if not data:
        raise PdfParseError(PdfErrorCode.EMPTY_INPUT)
    if len(data) > MAX_INPUT_BYTES:
        raise PdfParseError(PdfErrorCode.INPUT_LIMIT)
    if not data.startswith(b"%PDF-"):
        raise PdfParseError(PdfErrorCode.NOT_PDF)
    if not _worker_slot.acquire(blocking=False):
        raise PdfParseError(PdfErrorCode.PARSER_BUSY)
    try:
        result = json.loads(_worker_output(data))
        if not isinstance(result, dict):
            raise ValueError
        if set(result) == {"error"}:
            raise PdfParseError(PdfErrorCode(result["error"]))
        pages = result["pages"]
        if result["parser_version"] != PARSER_VERSION or not isinstance(pages, list) or not all(
            isinstance(page, str) for page in pages
        ):
            raise ValueError
        character_count = _validate_pages(pages)
        return ParsedPdf(
            sha256(data).hexdigest(), len(data), len(pages),
            tuple(PdfPage(number, page) for number, page in enumerate(pages, 1)),
            character_count, "pypdf", PARSER_VERSION,
        )
    except PdfParseError:
        raise
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError, TypeError):
        raise PdfParseError(PdfErrorCode.WORKER_FAILED) from None
    finally:
        _worker_slot.release()


def _limit_linux_memory() -> None:
    if sys.platform == "linux":
        import resource

        inherited = resource.getrlimit(resource.RLIMIT_AS)
        limit = min([LINUX_MEMORY_BYTES, *(value for value in inherited if value != resource.RLIM_INFINITY)])
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def _extract_pages(data: bytes) -> list[str]:
    from io import BytesIO

    from pypdf import PdfReader, __version__, apply_configuration

    if __version__ != PARSER_VERSION:
        raise PdfParseError(PdfErrorCode.WORKER_FAILED)
    stream_limit = 16 * 1024 * 1024
    with apply_configuration(
        maximum_declared_stream_length=MAX_INPUT_BYTES,
        array_based_stream_maximum_output_length=stream_limit,
        zlib_maximum_output_length=stream_limit, lzw_maximum_output_length=stream_limit,
        run_length_maximum_output_length=stream_limit, jbig2_maximum_output_length=stream_limit,
        brotli_maximum_output_length=stream_limit, stream_filters_maximum_length=8,
        stream_decoding_work_maximum_length=2 * stream_limit, stream_parsing_work_maximum_count=300_000,
        page_tree_maximum_entries=2_000, page_tree_maximum_page_entries=200_000, jbig2dec_binary=None,
    ):
        reader = PdfReader(BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise PdfParseError(PdfErrorCode.ENCRYPTED_PDF)
        if len(reader.pages) > MAX_PAGES:
            raise PdfParseError(PdfErrorCode.PAGE_LIMIT)
        pages = []
        total = 0
        for page in reader.pages:
            canonical = page.extract_text().replace("\r\n", "\n").replace("\r", "\n")
            total += _validate_pages([canonical])
            if total > MAX_TOTAL_CHARACTERS:
                raise PdfParseError(PdfErrorCode.TOTAL_TEXT_LIMIT)
            pages.append(canonical)
        _validate_pages(pages)
        return pages


def _run_worker() -> None:
    import logging
    import warnings
    from contextlib import redirect_stdout

    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    try:
        _limit_linux_memory()
    except (ValueError, OSError):
        result = {"error": PdfErrorCode.WORKER_FAILED}
    else:
        try:
            with redirect_stdout(sys.stderr):
                data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
                if len(data) > MAX_INPUT_BYTES:
                    raise PdfParseError(PdfErrorCode.INPUT_LIMIT)
                result = {"pages": _extract_pages(data), "parser_version": PARSER_VERSION}
        except PdfParseError as error:
            result = {"error": error.code}
        except (MemoryError, RecursionError):
            result = {"error": PdfErrorCode.RESOURCE_LIMIT}
        except ImportError:
            result = {"error": PdfErrorCode.WORKER_FAILED}
        except Exception:
            result = {"error": PdfErrorCode.UNREADABLE_PDF}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=True).encode("ascii"))


if __name__ == "__main__":
    _run_worker()
