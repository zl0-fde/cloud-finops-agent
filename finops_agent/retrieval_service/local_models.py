"""Real embedding and reranking models that run on a CPU, behind the existing interfaces.

The personal edition replaces the hosted models of the original design with
open models that need no account and no GPU:

- ``FastEmbedEmbedder``: ``BAAI/bge-small-en-v1.5`` (384 dimensions) through
  fastembed, which runs the ONNX export; no PyTorch. The documents are English.
- ``OnnxCrossEncoderReranker``: a cross-encoder exported to ONNX, by default
  ``Alibaba-NLP/gte-reranker-modernbert-base`` quantised to int8, as in the
  original design. It reads the question and each candidate passage together.

Both are optional (``pip install -e ".[models]"``) and are imported only when
chosen; the tests, the offline evaluation and the default runtime keep the local
stand-ins (``HashingEmbedder``, ``LexicalReranker``), so nothing is downloaded
unless asked for.

Switching models:

    FINOPS_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5      # rebuild the vectors first (below)
    FINOPS_RERANK_MODEL=gte-reranker-modernbert-base   # or a folder: *.onnx + tokenizer.json

A new embedding model has its own vector space and dimensions, so the shipped
index needs vectors for it before it can serve:

    python -m finops_agent.retrieval_service.prebuilt embed --model BAAI/bge-small-en-v1.5

What "nothing matches" means is still decided by the lexical match score that
``MIN_RERANK_SCORE`` was calibrated on: the cross-encoder orders the candidates,
and its own scores are not on that scale. Recalibrate before relying on them
for that decision too (``python -m finops_agent.evals.compare_retrieval``).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from finops_agent.retrieval_service.rerank import LexicalReranker

BGE_SMALL = "BAAI/bge-small-en-v1.5"
GTE_RERANKER = "gte-reranker-modernbert-base"
GTE_RERANKER_REPO = "Alibaba-NLP/gte-reranker-modernbert-base"
GTE_RERANKER_FILE = "onnx/model_int8.onnx"
RERANK_ENV = "FINOPS_RERANK_MODEL"
LEXICAL = LexicalReranker.model_id
_INSTALL_HINT = 'The local models are not installed. Run: pip install -e ".[models]"'


class ModelUnavailable(RuntimeError):
    pass


def _normalise(matrix: np.ndarray) -> np.ndarray:
    matrix = np.asarray(matrix, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=-1, keepdims=True)
    return matrix / np.where(norms == 0, 1, norms)


class FastEmbedEmbedder:
    """An ``Embedder`` over a fastembed ``TextEmbedding`` model.

    ``model`` replaces the fastembed model (for tests): anything with
    ``embed(texts)`` and ``query_embed(text)`` returning iterables of vectors.
    bge models expect a query instruction; fastembed's ``query_embed`` adds it.
    """

    def __init__(
        self,
        model_name: str = BGE_SMALL,
        *,
        dimensions: int = 384,
        model: Any = None,
        cache_dir: str | None = None,
        batch_size: int = 64,
    ) -> None:
        self.model_id = model_name
        self.dimensions = dimensions
        self._batch_size = batch_size
        if model is None:
            try:
                from fastembed import TextEmbedding
            except ImportError as exc:
                raise ModelUnavailable(_INSTALL_HINT) from exc
            model = TextEmbedding(
                model_name, cache_dir=cache_dir or os.environ.get("FINOPS_MODEL_CACHE")
            )
        self._model = model

    def _check(self, matrix: np.ndarray) -> np.ndarray:
        if matrix.ndim != 2 or matrix.shape[1] != self.dimensions:
            found = matrix.shape[-1]
            raise ModelUnavailable(
                f"{self.model_id} returned {found} dimensions, expected {self.dimensions}"
            )
        return _normalise(matrix)

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimensions), dtype=np.float32)
        vectors = list(self._model.embed(texts, batch_size=self._batch_size))
        return self._check(np.vstack(vectors))

    def embed_query(self, text: str) -> np.ndarray:
        (vector,) = list(self._model.query_embed(text))
        return self._check(np.asarray(vector)[None, :])[0]


Scorer = Callable[[str, Sequence[str]], Sequence[float]]


class OnnxCrossEncoderReranker:
    """A ``Reranker`` over a cross-encoder in ONNX format, on the CPU.

    ``scorer`` replaces the ONNX session (for tests): a function from a query
    and passages to one logit per passage. Ranking scores are the sigmoid of
    the logits; the "does anything match" score stays the calibrated lexical
    one (see the module notes).
    """

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        model_id: str = GTE_RERANKER,
        scorer: Scorer | None = None,
        max_length: int = 512,
        batch_size: int = 16,
    ) -> None:
        self.model_id = model_id
        self._lexical = LexicalReranker()
        self._max_length = max_length
        self._batch_size = batch_size
        self._scorer = scorer or self._load(model_dir)

    def _load(self, model_dir: str | Path | None) -> Scorer:
        try:
            import onnxruntime
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise ModelUnavailable(_INSTALL_HINT) from exc
        folder = Path(model_dir) if model_dir else _download_gte()
        onnx_files = sorted(folder.rglob("*.onnx"))
        preferred = [path for path in onnx_files if "int8" in path.name] or onnx_files
        if not preferred or not (folder / "tokenizer.json").exists():
            raise ModelUnavailable(f"{folder} needs a *.onnx model and tokenizer.json")
        tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=self._max_length)
        tokenizer.enable_padding()
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = int(os.environ.get("FINOPS_RERANK_THREADS") or 0)
        session = onnxruntime.InferenceSession(
            str(preferred[0]), options, providers=["CPUExecutionProvider"]
        )
        inputs = {item.name for item in session.get_inputs()}

        def score(query: str, passages: Sequence[str]) -> list[float]:
            logits: list[float] = []
            for start in range(0, len(passages), self._batch_size):
                batch = tokenizer.encode_batch(
                    [(query, passage) for passage in passages[start : start + self._batch_size]]
                )
                feed = {
                    "input_ids": np.array([item.ids for item in batch], dtype=np.int64),
                    "attention_mask": np.array(
                        [item.attention_mask for item in batch], dtype=np.int64
                    ),
                }
                if "token_type_ids" in inputs:
                    feed["token_type_ids"] = np.array(
                        [item.type_ids for item in batch], dtype=np.int64
                    )
                (output,) = session.run(None, {k: v for k, v in feed.items() if k in inputs})[:1]
                logits += np.asarray(output).reshape(len(batch), -1)[:, 0].tolist()
            return logits

        return score

    def score(self, query: str, passages: list[str]) -> list[float]:
        return self.score_with_match(query, passages)[0]

    def score_with_match(self, query: str, passages: list[str]) -> tuple[list[float], list[float]]:
        if not passages:
            return [], []
        logits = np.asarray(self._scorer(query, passages), dtype=np.float64)
        if logits.shape != (len(passages),):
            raise ModelUnavailable("The reranker returned a different number of scores")
        ranked = (1.0 / (1.0 + np.exp(-logits))).round(6).tolist()
        return ranked, self._lexical.match_scores(query, passages)


def _download_gte() -> Path:
    """Fetch the int8 ONNX export and tokenizer from the Hugging Face Hub once."""
    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise ModelUnavailable(_INSTALL_HINT) from exc
    path = snapshot_download(
        GTE_RERANKER_REPO,
        allow_patterns=[GTE_RERANKER_FILE, "tokenizer.json", "config.json"],
        cache_dir=os.environ.get("FINOPS_MODEL_CACHE"),
    )
    return Path(path)


def make_reranker(model_id: str | None = None) -> Any:
    """The reranker for a model id; the default comes from FINOPS_RERANK_MODEL.

    The lexical stand-in is the default. ``gte-reranker-modernbert-base`` downloads
    the ONNX export once; any other value is read as a local model folder.
    """
    model_id = model_id or os.environ.get(RERANK_ENV) or LEXICAL
    if model_id in (LEXICAL, "lexical"):
        return LexicalReranker()
    if model_id in (GTE_RERANKER, GTE_RERANKER_REPO):
        return OnnxCrossEncoderReranker()
    folder = Path(model_id)
    if folder.is_dir():
        return OnnxCrossEncoderReranker(folder, model_id=f"onnx:{folder.name}")
    raise ModelUnavailable(f"Unknown reranker {model_id!r}")
