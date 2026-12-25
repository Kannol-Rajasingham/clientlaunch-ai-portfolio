"""Pinned BGE encoder. Runtime inference opens only verified local files."""

from dataclasses import dataclass, field
from hashlib import file_digest
from pathlib import Path
from threading import Lock


MODEL = "BAAI/bge-small-en-v1.5"
REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
DIMENSIONS = 384
FORMAT = f"bge-cls-query-title-v1:{REVISION}"
DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[3] / ".cache/models/bge-small-en-v1.5" / REVISION
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
ASSETS = {
    "tokenizer.json": ("tokenizer.json", 711396, "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66"),
    "model.onnx": ("onnx/model.onnx", 133093490, "828e1496d7fabb79cfa4dcd84fa38625c0d3d21da474a00f08db0f559940cf35"),
}


@dataclass(frozen=True, slots=True)
class Passage:
    text: str = field(repr=False)
    title: str = field(repr=False)


def verify_asset(path: Path, name: str) -> None:
    _, size, digest = ASSETS[name]
    if path.stat().st_size != size:
        raise ValueError("Embedding artifact size mismatch")
    with path.open("rb") as source:
        if file_digest(source, "sha256").hexdigest() != digest:
            raise ValueError("Embedding artifact digest mismatch")


class LocalEmbeddings:
    def __init__(self, directory: Path) -> None:
        for name in ASSETS:
            verify_asset(directory / name, name)
        import onnxruntime
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding()
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        options.enable_mem_pattern = False
        self.session = onnxruntime.InferenceSession(str(directory / "model.onnx"), options,
                                                     providers=["CPUExecutionProvider"])
        self.lock = Lock()

    def embed_passages(self, passages: list[Passage]) -> list[list[float]]:
        return self._encode([f"{passage.title}\n{passage.text}" for passage in passages])

    def embed_query(self, query: str) -> list[float]:
        return self._encode([QUERY_PREFIX + query])[0]

    def _encode(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        with self.lock:
            tokens = self.tokenizer.encode_batch(texts)
            inputs = {
                "input_ids": np.asarray([item.ids for item in tokens], dtype=np.int64),
                "attention_mask": np.asarray([item.attention_mask for item in tokens], dtype=np.int64),
                "token_type_ids": np.asarray([item.type_ids for item in tokens], dtype=np.int64),
            }
            [hidden] = self.session.run(["last_hidden_state"], inputs)
        if hidden.shape != (len(texts), inputs["input_ids"].shape[1], DIMENSIONS):
            raise ValueError("Unexpected embedding output shape")
        return hidden[:, 0, :].tolist()


_load_lock = Lock()
_loaded: tuple[Path, LocalEmbeddings] | None = None


def load_local_embeddings(directory: Path) -> LocalEmbeddings:
    global _loaded
    directory = directory.resolve()
    with _load_lock:
        if _loaded is None or _loaded[0] != directory:
            _loaded = (directory, LocalEmbeddings(directory))
        return _loaded[1]
