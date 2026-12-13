"""Text embeddings behind one interface.

``HashingEmbedder`` is the local stand-in for the hosted embedding model. It
maps words and character n-grams to a fixed-size vector with a stable hash, so
related word forms ("approve", "approval", "approver") land close together
while exact codes are left to the keyword index. It is deterministic and needs
no download. It does not understand meaning the way a trained model does:
retrieval scores measured with it say nothing about the hosted model.
"""

from __future__ import annotations

import hashlib
from typing import Protocol

import numpy as np

from finops_agent.retrieval_service.text import terms


class Embedder(Protocol):
    model_id: str
    dimensions: int

    def embed_documents(self, texts: list[str]) -> np.ndarray: ...

    def embed_query(self, text: str) -> np.ndarray: ...


def _bucket(feature: str, dimensions: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    return value % dimensions, 1.0 if (value >> 63) & 1 else -1.0


class HashingEmbedder:
    def __init__(self, dimensions: int = 1024, ngram: int = 4) -> None:
        self.dimensions = dimensions
        self.model_id = f"local-hashing-{dimensions}"
        self._ngram = ngram
        self.texts_embedded = 0  # lets tests see what was re-embedded

    def _vector(self, text: str) -> np.ndarray:
        vector = np.zeros(self.dimensions, dtype=np.float32)
        for term in terms(text):
            index, sign = _bucket(f"w:{term}", self.dimensions)
            vector[index] += sign
            padded = f"^{term}$"
            for start in range(max(1, len(padded) - self._ngram + 1)):
                index, sign = _bucket(f"g:{padded[start : start + self._ngram]}", self.dimensions)
                vector[index] += 0.5 * sign
        norm = float(np.linalg.norm(vector))
        return vector / norm if norm else vector

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        self.texts_embedded += len(texts)
        if not texts:
            return np.zeros((0, self.dimensions), dtype=np.float32)
        return np.vstack([self._vector(text) for text in texts])

    def embed_query(self, text: str) -> np.ndarray:
        return self._vector(text)
