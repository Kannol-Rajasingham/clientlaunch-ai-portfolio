"""Install the pinned public BGE assets or qualify the exact synthetic corpus offline."""

import argparse
from math import fsum
from pathlib import Path
from shutil import copyfile
from statistics import median
from tempfile import NamedTemporaryFile
from time import perf_counter

import httpx

from app.integrations.local_embeddings import ASSETS, MODEL, REVISION, LocalEmbeddings, verify_asset
from app.core.config import Settings
from app.knowledge import chunk_pdf, embed_chunks, embed_search
from app.pdf_parser import parse_pdf
from backend.scripts.synthetic_knowledge import CORPUS, RETRIEVAL_CASES, knowledge_pdf


def download(directory: Path) -> None:
    from huggingface_hub import hf_hub_download

    directory.mkdir(parents=True, exist_ok=True)
    for name, (remote, _, _) in ASSETS.items():
        target = directory / name
        try:
            verify_asset(target, name)
        except FileNotFoundError:
            cached = hf_hub_download(MODEL, remote, revision=REVISION, token=False, endpoint="https://huggingface.co",
                                     cache_dir=directory.parent / ".download")
            with NamedTemporaryFile(dir=directory, delete=False) as output:
                temp = Path(output.name)
            try:
                copyfile(cached, temp)
                verify_asset(temp, name)
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
    print(f"Verified {sum(asset[1] for asset in ASSETS.values()):,} bytes of pinned BGE files.")


def windows_memory() -> tuple[float, float] | None:
    import sys

    if sys.platform != "win32":
        return None
    import ctypes as c
    from ctypes import wintypes as w

    class Counters(c.Structure):
        _fields_ = [("size", w.DWORD), ("faults", w.DWORD), ("peak", c.c_size_t), ("working", c.c_size_t),
                    ("remaining", c.c_size_t * 6)]

    counters = Counters()
    counters.size = c.sizeof(counters)
    current_process = c.windll.kernel32.GetCurrentProcess
    current_process.restype = w.HANDLE
    memory_info = c.windll.psapi.GetProcessMemoryInfo
    memory_info.argtypes = [w.HANDLE, c.POINTER(Counters), w.DWORD]
    if memory_info(current_process(), c.byref(counters), counters.size):
        return counters.working / 2**20, counters.peak / 2**20
    return None


def evaluate(directory: Path) -> int:
    before = windows_memory()
    start = perf_counter()
    model = LocalEmbeddings(directory)
    startup = perf_counter() - start
    after_load = windows_memory()
    start = perf_counter()
    first_query = embed_search(model, RETRIEVAL_CASES[0][0])
    first_ms = (perf_counter() - start) * 1000
    index = []
    start = perf_counter()
    for key, (title, _) in CORPUS.items():
        chunks = chunk_pdf(parse_pdf(knowledge_pdf(key)))
        index.extend(zip(chunks, embed_chunks(model, title, chunks), strict=True))
    index_time = perf_counter() - start
    assert len(index) == 16 and len(CORPUS) == 8
    timings = []
    hits = 0
    for case, (query, expected) in enumerate(RETRIEVAL_CASES, 1):
        start = perf_counter()
        vector = embed_search(model, query)
        timings.append((perf_counter() - start) * 1000)
        if case == 1:
            assert vector == first_query
        ranked = sorted(((fsum(a * b for a, b in zip(vector, passage, strict=True)), ordinal, chunk.section)
                         for ordinal, (chunk, passage) in enumerate(index)), key=lambda row: (-row[0], row[1]))[:4]
        matched = expected is not None and any(section == expected for _, _, section in ranked)
        hits += matched
        if expected is None:
            print(f"No-answer case {case}: " + ", ".join(f"{section} ({score:.3f})" for score, _, section in ranked))
        elif not matched:
            print(f"Miss {case}: {expected}")
    print(f"Top-four answerable hits: {hits}/16. Assets: {sum(asset[1] for asset in ASSETS.values()):,} bytes.")
    print(f"Startup {startup:.3f} s, first query {first_ms:.2f} ms, warm query median {median(timings):.2f} ms, "
          f"warm max {max(timings):.2f} ms, parse and embed eight PDFs {index_time:.3f} s.")
    final = windows_memory()
    if before and after_load and final:
        print(f"Working set (MiB): baseline {before[0]:.1f}, model loaded {after_load[0]:.1f}, "
              f"end {final[0]:.1f}, process peak {final[1]:.1f}.")
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    directory = Settings().bge_model_dir
    if args.download:
        try:
            download(directory)
        except (httpx.HTTPError, OSError, ValueError) as error:
            print(f"BGE installation stopped ({type(error).__name__}). Check the public download and pinned files.")
            return 1
        return 0
    return int(evaluate(directory) < 13)


if __name__ == "__main__":
    raise SystemExit(main())
